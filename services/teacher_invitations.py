"""Secure, tenant-bound Teacher Portal invitation lifecycle."""
import hashlib
import json
import re
import secrets
import sqlite3
import uuid
from datetime import datetime, timedelta, timezone

from werkzeug.security import generate_password_hash
from services import identity

_EMAIL_RE = re.compile(r"^[^\s@]+@[^\s@]+\.[^\s@]+$")
_KEY_RE = re.compile(r"^[A-Za-z0-9._:-]{8,128}$")
_TOKEN_RE = re.compile(r"^[A-Za-z0-9_-]{32,128}$")


class InvitationAuthorizationError(PermissionError):
    pass


class InvitationNotFound(LookupError):
    pass


class InvitationConflict(RuntimeError):
    pass


class InvitationIdempotencyConflict(RuntimeError):
    pass


class InvitationAuditError(RuntimeError):
    pass


def _now():
    return datetime.now(timezone.utc).replace(microsecond=0)


def _stamp(value):
    return value.isoformat().replace("+00:00", "Z")


def _hash(value):
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _event(conn, *, invitation_id, institution_id, actor_id, event_type, details=None):
    conn.execute(
        """INSERT INTO teacher_invitation_events
           (id, invitation_id, institution_id, actor_id, event_type, details, created_at)
           VALUES (?, ?, ?, ?, ?, ?, ?)""",
        (
            uuid.uuid4().hex, invitation_id, institution_id, actor_id, event_type,
            json.dumps(details or {}, sort_keys=True, separators=(",", ":")),
            _stamp(_now()),
        ),
    )


def _audit(conn, *, institution_id, actor_id, action_type, invitation_id, details):
    conn.execute(
        """INSERT INTO audit_log
           (id, institution_id, actor_id, action_type, entity_type, entity_id, after_state)
           VALUES (?, ?, ?, ?, 'teacher_invitations', ?, ?)""",
        (
            uuid.uuid4().hex, institution_id, actor_id, action_type, invitation_id,
            json.dumps(details, sort_keys=True, separators=(",", ":")),
        ),
    )


def create_teacher_invitation(
    conn, *, email, teacher_id, institution_id, actor_id, idempotency_key,
    ttl_hours=48,
):
    """Create or safely replay an invitation; persist only a hash of its bearer token."""
    email = email.strip().lower() if isinstance(email, str) else ""
    teacher_id = teacher_id.strip() if isinstance(teacher_id, str) else ""
    if len(email) > 254 or not _EMAIL_RE.fullmatch(email):
        raise ValueError("invalid_email")
    if not teacher_id or len(teacher_id) > 128:
        raise ValueError("teacher_id_required")
    if not isinstance(institution_id, str) or not institution_id.strip():
        raise InvitationAuthorizationError("active_tenant_identity_required")
    if not isinstance(actor_id, str) or not actor_id.strip():
        raise InvitationAuthorizationError("active_tenant_identity_required")
    if not isinstance(idempotency_key, str) or not _KEY_RE.fullmatch(idempotency_key):
        raise ValueError("valid_idempotency_key_required")
    if isinstance(ttl_hours, bool) or not isinstance(ttl_hours, int) or not 1 <= ttl_hours <= 168:
        raise ValueError("invitation_ttl_must_be_1_to_168_hours")
    if conn.in_transaction:
        raise ValueError("teacher_invitation_requires_clean_connection")

    now = _now()
    now_text = _stamp(now)
    expires_text = _stamp(now + timedelta(hours=ttl_hours))
    key_expires_text = _stamp(now + timedelta(hours=24))
    key_hash = _hash(idempotency_key)
    request_hash = _hash(json.dumps(
        {"email": email, "teacher_id": teacher_id, "institution_id": institution_id},
        sort_keys=True, separators=(",", ":"),
    ))

    conn.execute("BEGIN IMMEDIATE")
    try:
        if not identity.active_tenant_identity(
            conn, user_id=actor_id, institution_id=institution_id
        ):
            raise InvitationAuthorizationError("active_tenant_identity_required")
        permissions = identity.institution_permissions(
            conn, user_id=actor_id, institution_id=institution_id
        )
        if "*" not in permissions and "manage_users" not in permissions:
            raise InvitationAuthorizationError("permission_denied")
        institution = conn.execute(
            "SELECT id FROM institutions WHERE id = ? AND status = 'active'",
            (institution_id,),
        ).fetchone()
        if institution is None:
            raise InvitationAuthorizationError("active_tenant_identity_required")
        teacher = conn.execute(
            """SELECT id FROM teachers
               WHERE id = ? AND institution_id = ? AND status = 'active'
                 AND user_id IS NULL""",
            (teacher_id, institution_id),
        ).fetchone()
        if teacher is None:
            raise InvitationNotFound("teacher_identity_not_found")
        if conn.execute(
            "SELECT 1 FROM teacher_identity_links WHERE teacher_id = ?",
            (teacher_id,),
        ).fetchone() is not None:
            raise InvitationNotFound("teacher_identity_not_found")
        if conn.execute(
            "SELECT 1 FROM users WHERE lower(email) = ? LIMIT 1", (email,)
        ).fetchone() is not None:
            raise InvitationConflict("teacher_invitation_conflict")
        role = conn.execute(
            "SELECT id, scope_level FROM roles WHERE name = 'Teacher Portal'"
        ).fetchone()
        if role is None or role["scope_level"] != "institution":
            raise RuntimeError("teacher_portal_role_not_configured")

        conn.execute(
            """DELETE FROM teacher_invitation_keys
               WHERE institution_id = ? AND expires_at <= ?""",
            (institution_id, now_text),
        )
        prior = conn.execute(
            """SELECT invitation_id, request_hash
               FROM teacher_invitation_keys
               WHERE institution_id = ? AND actor_id = ? AND idempotency_key_hash = ?""",
            (institution_id, actor_id, key_hash),
        ).fetchone()
        if prior is not None:
            if prior["request_hash"] != request_hash:
                raise InvitationIdempotencyConflict("idempotency_key_conflict")
            invitation = conn.execute(
                """SELECT id, email, expires_at, sent_at, accepted_at, revoked_at
                   FROM teacher_invitations WHERE id = ?""",
                (prior["invitation_id"],),
            ).fetchone()
            if (
                invitation is None or invitation["accepted_at"] is not None
                or invitation["revoked_at"] is not None
                or invitation["expires_at"] <= now_text
            ):
                raise InvitationConflict("teacher_invitation_conflict")
            token = None
            send_required = invitation["sent_at"] is None
            if send_required:
                # If a process stopped after commit but before SMTP acknowledgement,
                # rotate the still-unsent token and resend on the idempotent retry.
                token = secrets.token_urlsafe(32)
                conn.execute(
                    "UPDATE teacher_invitations SET token_hash = ? WHERE id = ?",
                    (_hash(token), invitation["id"]),
                )
                _event(
                    conn, invitation_id=invitation["id"],
                    institution_id=institution_id, actor_id=actor_id,
                    event_type="resent",
                )
                _audit(
                    conn, institution_id=institution_id, actor_id=actor_id,
                    action_type="teacher_invitation_resent",
                    invitation_id=invitation["id"],
                    details={"role": "Teacher Portal"},
                )
            conn.commit()
            return {
                "invitation_id": invitation["id"], "email": invitation["email"],
                "expires_at": invitation["expires_at"], "token": token,
                "created": False, "send_required": send_required,
            }

        expired = conn.execute(
            """SELECT id FROM teacher_invitations
               WHERE teacher_id = ? AND accepted_at IS NULL AND revoked_at IS NULL
                 AND expires_at <= ?""",
            (teacher_id, now_text),
        ).fetchall()
        for old in expired:
            conn.execute(
                "UPDATE teacher_invitations SET revoked_at = ? WHERE id = ?",
                (now_text, old["id"]),
            )
            _event(
                conn, invitation_id=old["id"], institution_id=institution_id,
                actor_id=actor_id, event_type="expired",
            )
        active = conn.execute(
            """SELECT id FROM teacher_invitations
               WHERE teacher_id = ? AND accepted_at IS NULL AND revoked_at IS NULL""",
            (teacher_id,),
        ).fetchone()
        if active is not None:
            conn.execute(
                "UPDATE teacher_invitations SET revoked_at = ? WHERE id = ?",
                (now_text, active["id"]),
            )
            _event(
                conn, invitation_id=active["id"], institution_id=institution_id,
                actor_id=actor_id, event_type="superseded",
            )

        token = secrets.token_urlsafe(32)
        invitation_id = uuid.uuid4().hex
        conn.execute(
            """INSERT INTO teacher_invitations
               (id, token_hash, email, institution_id, teacher_id, created_by, created_at, expires_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                invitation_id, _hash(token), email, institution_id, teacher_id,
                actor_id, now_text, expires_text,
            ),
        )
        conn.execute(
            """INSERT INTO teacher_invitation_keys
               (institution_id, actor_id, idempotency_key_hash, request_hash,
                invitation_id, expires_at, created_at)
               VALUES (?, ?, ?, ?, ?, ?, ?)""",
            (
                institution_id, actor_id, key_hash, request_hash,
                invitation_id, key_expires_text, now_text,
            ),
        )
        _event(
            conn, invitation_id=invitation_id, institution_id=institution_id,
            actor_id=actor_id, event_type="created",
            details={"expires_at": expires_text, "role": "Teacher Portal"},
        )
        _audit(
            conn, institution_id=institution_id, actor_id=actor_id,
            action_type="teacher_invitation_created", invitation_id=invitation_id,
            details={"expires_at": expires_text, "role": "Teacher Portal"},
        )
        conn.commit()
        return {
            "invitation_id": invitation_id, "email": email,
            "expires_at": expires_text, "token": token,
            "created": True, "send_required": True,
        }
    except sqlite3.IntegrityError as exc:
        conn.rollback()
        message = str(exc)
        if "teacher_invitation_audit_unavailable" in message:
            raise InvitationAuditError("teacher_invitation_audit_failed") from None
        if "teacher_invitation" in message or "UNIQUE constraint failed" in message:
            raise InvitationConflict("teacher_invitation_conflict") from None
        raise
    except Exception:
        conn.rollback()
        raise


def mark_invitation_sent(conn, *, invitation_id):
    """Record successful SMTP handoff without storing the message or bearer token."""
    if conn.in_transaction:
        raise ValueError("teacher_invitation_requires_clean_connection")
    conn.execute("BEGIN IMMEDIATE")
    try:
        row = conn.execute(
            """SELECT institution_id, created_by FROM teacher_invitations
               WHERE id = ? AND accepted_at IS NULL AND revoked_at IS NULL""",
            (invitation_id,),
        ).fetchone()
        if row is None:
            conn.commit()
            return False
        changed = conn.execute(
            """UPDATE teacher_invitations SET sent_at = ?
               WHERE id = ? AND sent_at IS NULL
                 AND accepted_at IS NULL AND revoked_at IS NULL""",
            (_stamp(_now()), invitation_id),
        )
        if changed.rowcount:
            _event(
                conn, invitation_id=invitation_id,
                institution_id=row["institution_id"], actor_id=row["created_by"],
                event_type="sent",
            )
        conn.commit()
        return bool(changed.rowcount)
    except Exception:
        conn.rollback()
        raise


def mark_invitation_delivery_failed(conn, *, invitation_id, institution_id, actor_id):
    """Revoke an undelivered link and free its idempotency key for a safe retry."""
    if conn.in_transaction:
        raise ValueError("teacher_invitation_requires_clean_connection")
    now_text = _stamp(_now())
    conn.execute("BEGIN IMMEDIATE")
    try:
        row = conn.execute(
            """SELECT id FROM teacher_invitations
               WHERE id = ? AND institution_id = ? AND created_by = ?
                 AND accepted_at IS NULL AND revoked_at IS NULL""",
            (invitation_id, institution_id, actor_id),
        ).fetchone()
        if row is None:
            conn.commit()
            return False
        conn.execute(
            "UPDATE teacher_invitations SET revoked_at = ? WHERE id = ?",
            (now_text, invitation_id),
        )
        _event(
            conn, invitation_id=invitation_id, institution_id=institution_id,
            actor_id=actor_id, event_type="delivery_failed",
        )
        conn.execute(
            "DELETE FROM teacher_invitation_keys WHERE invitation_id = ?",
            (invitation_id,),
        )
        _audit(
            conn, institution_id=institution_id, actor_id=actor_id,
            action_type="teacher_invitation_delivery_failed",
            invitation_id=invitation_id, details={"reason": "delivery_failed"},
        )
        conn.commit()
        return True
    except sqlite3.IntegrityError as exc:
        conn.rollback()
        if "teacher_invitation_audit_unavailable" in str(exc):
            raise InvitationAuditError("teacher_invitation_audit_failed") from None
        raise
    except Exception:
        conn.rollback()
        raise


def accept_teacher_invitation(conn, *, token, password):
    """Consume a valid invitation exactly once and create the linked Teacher Portal identity."""
    if not isinstance(token, str) or not _TOKEN_RE.fullmatch(token):
        raise InvitationNotFound("teacher_invitation_not_found")
    if not isinstance(password, str) or not 12 <= len(password) <= 1024:
        raise ValueError("password_must_be_12_to_1024_characters")
    if conn.in_transaction:
        raise ValueError("teacher_invitation_requires_clean_connection")

    now_text = _stamp(_now())
    conn.execute("BEGIN IMMEDIATE")
    try:
        invitation = conn.execute(
            """SELECT invitation.id, invitation.email, invitation.institution_id,
                      invitation.teacher_id, invitation.created_by
               FROM teacher_invitations invitation
               JOIN institutions institution
                 ON institution.id = invitation.institution_id
                AND institution.status = 'active'
               JOIN teachers teacher
                 ON teacher.id = invitation.teacher_id
                AND teacher.institution_id = invitation.institution_id
                AND teacher.status = 'active' AND teacher.user_id IS NULL
               WHERE invitation.token_hash = ?
                 AND invitation.accepted_at IS NULL
                 AND invitation.revoked_at IS NULL
                 AND invitation.expires_at > ?
                 AND NOT EXISTS (
                     SELECT 1 FROM teacher_identity_links link
                     WHERE link.teacher_id = invitation.teacher_id
                 )
               LIMIT 1""",
            (_hash(token), now_text),
        ).fetchone()
        if invitation is None:
            raise InvitationNotFound("teacher_invitation_not_found")
        if conn.execute(
            "SELECT 1 FROM users WHERE lower(email) = ? LIMIT 1",
            (invitation["email"],),
        ).fetchone() is not None:
            raise InvitationConflict("teacher_invitation_conflict")
        role = conn.execute(
            "SELECT id, scope_level FROM roles WHERE name = 'Teacher Portal'"
        ).fetchone()
        if role is None or role["scope_level"] != "institution":
            raise RuntimeError("teacher_portal_role_not_configured")

        user_id = uuid.uuid4().hex
        password_hash = generate_password_hash(password, method="scrypt")
        conn.execute(
            """INSERT INTO users (id, institution_id, email, status, password_hash)
               VALUES (?, ?, ?, 'active', ?)""",
            (user_id, invitation["institution_id"], invitation["email"], password_hash),
        )
        conn.execute(
            """INSERT INTO role_assignments
               (id, user_id, role_id, scope_type, scope_id, granted_by)
               VALUES (?, ?, ?, 'institution', ?, ?)""",
            (
                uuid.uuid4().hex, user_id, role["id"],
                invitation["institution_id"], invitation["created_by"],
            ),
        )
        linked = conn.execute(
            """UPDATE teachers SET user_id = ?
               WHERE id = ? AND institution_id = ? AND status = 'active'
                 AND user_id IS NULL""",
            (user_id, invitation["teacher_id"], invitation["institution_id"]),
        )
        if linked.rowcount != 1:
            raise InvitationNotFound("teacher_invitation_not_found")
        conn.execute(
            """INSERT INTO teacher_identity_links
               (link_id, user_id, teacher_id, institution_id)
               VALUES (?, ?, ?, ?)""",
            (
                uuid.uuid4().hex, user_id, invitation["teacher_id"],
                invitation["institution_id"],
            ),
        )
        accepted = conn.execute(
            """UPDATE teacher_invitations SET accepted_at = ?
               WHERE id = ? AND accepted_at IS NULL AND revoked_at IS NULL
                 AND expires_at > ?""",
            (now_text, invitation["id"], now_text),
        )
        if accepted.rowcount != 1:
            raise InvitationNotFound("teacher_invitation_not_found")
        _event(
            conn, invitation_id=invitation["id"],
            institution_id=invitation["institution_id"], actor_id=user_id,
            event_type="accepted",
        )
        _audit(
            conn, institution_id=invitation["institution_id"], actor_id=user_id,
            action_type="teacher_invitation_accepted",
            invitation_id=invitation["id"], details={"role": "Teacher Portal"},
        )
        conn.commit()
        return {
            "id": user_id, "email": invitation["email"],
            "institution_id": invitation["institution_id"],
            "role": "Teacher Portal", "teacher_id": invitation["teacher_id"],
        }
    except sqlite3.IntegrityError as exc:
        conn.rollback()
        message = str(exc)
        if "teacher_invitation_audit_unavailable" in message:
            raise InvitationAuditError("teacher_invitation_audit_failed") from None
        if "UNIQUE constraint failed: users" in message or "teacher_identity_links" in message:
            raise InvitationConflict("teacher_invitation_conflict") from None
        raise
    except Exception:
        conn.rollback()
        raise
