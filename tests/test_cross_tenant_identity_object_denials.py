"""Adversarial object-ID tenant boundary regressions."""
import uuid

import pytest

from db import init_db
from services import core, identity


def test_institution_admin_cannot_revoke_foreign_tenant_teacher_identity(tmp_path):
    """A valid Tenant A actor must not resolve or mutate a Tenant B teacher ID."""
    conn = init_db(str(tmp_path / "cross-tenant-revocation.sqlite"))
    try:
        core.seed_default_roles(conn)
        suffix = uuid.uuid4().hex[:12]
        tenant_a = core.create_institution(
            conn, "Tenant A", "A-" + suffix
        )
        tenant_b = core.create_institution(
            conn, "Tenant B", "B-" + suffix
        )
        admin = identity.create_school_user(
            conn,
            email=f"admin-{suffix}@tenant-a.example",
            password="correct horse battery staple",
            institution_id=tenant_a,
            role_name="Institution Admin",
            granted_by="platform-admin",
        )
        foreign_teacher_id = core.create_teacher(
            conn, None, tenant_b, "TB-" + suffix
        )
        foreign_identity = identity.create_school_user(
            conn,
            email=f"teacher-{suffix}@tenant-b.example",
            password="correct horse battery staple",
            institution_id=tenant_b,
            role_name="Teacher Portal",
            teacher_id=foreign_teacher_id,
            granted_by="platform-admin",
        )

        with pytest.raises(identity.TeacherIdentityNotFound):
            identity.revoke_teacher_identity_link(
                conn,
                institution_id=tenant_a,
                actor_id=admin["id"],
                teacher_id=foreign_teacher_id,
                reason_code="identity_correction",
                idempotency_key="cross-tenant-" + suffix,
            )

        link = conn.execute(
            """SELECT l.user_id, l.institution_id, t.user_id AS teacher_user_id,
                      u.status AS user_status
               FROM teacher_identity_links l
               JOIN teachers t ON t.id = l.teacher_id
               JOIN users u ON u.id = l.user_id
               WHERE l.teacher_id = ?""",
            (foreign_teacher_id,),
        ).fetchone()
        assert link is not None
        assert link["user_id"] == foreign_identity["id"]
        assert link["teacher_user_id"] == foreign_identity["id"]
        assert link["institution_id"] == tenant_b
        assert link["user_status"] == "active"
    finally:
        conn.close()
