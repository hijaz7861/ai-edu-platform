"""Prevent application code from invoking Pillow's vulnerable ImageMath API.

CVE-2026-137940 affects Pillow <=13.0.0. Until a patched PyPI release is
available and verified, production code must not import or dynamically load
PIL.ImageMath. This guard is defense-in-depth only; it does not remediate the
vulnerable installed Pillow dependency or replace pip-audit.
"""
import ast
from pathlib import Path

import pytest


ROOT = Path(__file__).resolve().parents[1]
PRODUCTION_PATHS = (
    ROOT / "app.py",
    ROOT / "db.py",
    ROOT / "services",
    ROOT / "providers",
    ROOT / "tools",
)


def _attribute_name(node):
    parts = []
    while isinstance(node, ast.Attribute):
        parts.append(node.attr)
        node = node.value
    if isinstance(node, ast.Name):
        parts.append(node.id)
        return ".".join(reversed(parts))
    return None


def _image_math_violations(source_path, tree):
    violations = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name == "PIL.ImageMath" or alias.name.startswith("PIL.ImageMath."):
                    violations.append((node.lineno, f"import {alias.name}"))
        elif isinstance(node, ast.ImportFrom):
            module = node.module or ""
            if module.startswith("PIL.ImageMath") or (
                module == "PIL" and any(alias.name == "ImageMath" for alias in node.names)
            ):
                violations.append((node.lineno, f"from {module} import ImageMath"))
        elif isinstance(node, ast.Call):
            function_name = _attribute_name(node.func)
            if function_name in {"importlib.import_module", "__import__"}:
                if node.args and isinstance(node.args[0], ast.Constant):
                    if node.args[0].value == "PIL.ImageMath":
                        violations.append((node.lineno, f"dynamic import {node.args[0].value}"))
    return [(str(source_path.relative_to(ROOT)), line, detail) for line, detail in violations]


def test_production_code_does_not_import_pillow_imagemath():
    violations = []
    for target in PRODUCTION_PATHS:
        files = [target] if target.is_file() else sorted(target.rglob("*.py"))
        for source_path in files:
            if not source_path.is_file():
                continue
            tree = ast.parse(source_path.read_text(encoding="utf-8"), filename=str(source_path))
            violations.extend(_image_math_violations(source_path, tree))

    assert not violations, (
        "Production code must not use PIL.ImageMath while the Pillow dependency "
        "is affected by CVE-2026-137940: "
        + "; ".join(f"{path}:{line} ({detail})" for path, line, detail in violations)
    )


@pytest.mark.parametrize(
    "source",
    [
        "import PIL.ImageMath",
        "from PIL import ImageMath",
        "from PIL.ImageMath import eval",
        "import importlib\\nimportlib.import_module('PIL.ImageMath')",
        "__import__('PIL.ImageMath')",
    ],
)
def test_guard_detects_direct_and_dynamic_imagemath_imports(source):
    violations = _image_math_violations(Path(__file__), ast.parse(source))
    assert violations


def test_guard_allows_supported_pillow_image_apis():
    source = "from PIL import Image, ImageOps"
    assert not _image_math_violations(Path(__file__), ast.parse(source))
