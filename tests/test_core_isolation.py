"""AST isolation tests verifying zero GTK/Adw UI toolkit imports in cadence/core/."""

from __future__ import annotations

import ast
from pathlib import Path

FORBIDDEN_TOOLKITS = frozenset(
    {
        "Gtk",
        "Adw",
        "Gdk",
        "GdkPixbuf",
        "Gsk",
        "Pango",
        "Graphene",
    }
)


def _find_forbidden_imports(py_file: Path) -> list[str]:
    source = py_file.read_text(encoding="utf-8")
    tree = ast.parse(source, filename=str(py_file))
    violations: list[str] = []

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                parts = alias.name.split(".")
                if any(part in FORBIDDEN_TOOLKITS for part in parts):
                    violations.append(f"{py_file.name}:{node.lineno}: import {alias.name}")
        elif isinstance(node, ast.ImportFrom):
            module_parts = (node.module or "").split(".")
            if any(part in FORBIDDEN_TOOLKITS for part in module_parts):
                violations.append(
                    f"{py_file.name}:{node.lineno}: from {node.module} import ..."
                )
            for alias in node.names:
                if alias.name in FORBIDDEN_TOOLKITS:
                    violations.append(
                        f"{py_file.name}:{node.lineno}: from {node.module} import {alias.name}"
                    )
        elif isinstance(node, ast.Call):
            if (
                isinstance(node.func, ast.Attribute)
                and node.func.attr == "require_version"
                and node.args
                and isinstance(node.args[0], ast.Constant)
                and node.args[0].value in FORBIDDEN_TOOLKITS
            ):
                violations.append(
                    f"{py_file.name}:{node.lineno}: gi.require_version({node.args[0].value!r})"
                )

    return violations


def test_core_modules_have_zero_gtk_or_adw_imports() -> None:
    core_dir = Path(__file__).resolve().parent.parent / "cadence" / "core"
    core_files = sorted(core_dir.rglob("*.py"))
    assert core_files, "Expected Python modules under cadence/core/"

    all_violations: list[str] = []
    for py_file in core_files:
        all_violations.extend(_find_forbidden_imports(py_file))

    assert all_violations == [], f"Forbidden UI imports in cadence/core/: {all_violations}"
