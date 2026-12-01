"""Packaging guards: the custom component must be importable inside Home Assistant.

Home Assistant only ships ``custom_components/threadsense``. Any import of the
repository-root ``collectors``/``processing``/``models`` packages from inside
the component breaks the config flow with ``Invalid handler specified``.
"""
from __future__ import annotations

import ast
import json
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
COMPONENT = REPO_ROOT / "custom_components" / "threadsense"

FORBIDDEN_IMPORT_ROOTS = {"collectors", "processing", "models"}


def _component_python_files():
    return sorted(COMPONENT.rglob("*.py"))


def test_component_directory_exists_and_is_not_empty():
    files = _component_python_files()
    assert files, "custom_components/threadsense is missing"
    assert (COMPONENT / "manifest.json").exists()
    assert (COMPONENT / "config_flow.py").exists()


def test_component_never_imports_repository_root_packages():
    offenders = []
    for path in _component_python_files():
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                roots = {alias.name.split(".")[0] for alias in node.names}
            elif isinstance(node, ast.ImportFrom) and node.module and node.level == 0:
                roots = {node.module.split(".")[0]}
            else:
                continue
            bad = roots & FORBIDDEN_IMPORT_ROOTS
            if bad:
                offenders.append(f"{path.relative_to(REPO_ROOT)}:{node.lineno} imports {sorted(bad)}")
    assert not offenders, "component imports repo-root packages:\n" + "\n".join(offenders)


def test_sidebar_panel_assets_exist_and_match_registration():
    js = COMPONENT / "www" / "panel.js"
    assert js.is_file(), "sidebar panel module missing"
    source = js.read_text(encoding="utf-8")
    assert 'customElements.define("threadsense-panel"' in source
    manifest = json.loads((COMPONENT / "manifest.json").read_text(encoding="utf-8"))
    assert "http" in manifest.get("dependencies", [])
    assert "panel_custom" in manifest.get("after_dependencies", [])


def test_core_modules_are_self_contained_and_parse():
    core = COMPONENT / "core"
    for name in ("samples.py", "algorithm.py", "thread_diagnostics.py", "rooms.py"):
        path = core / name
        assert path.exists(), f"missing core module {name}"
        ast.parse(path.read_text(encoding="utf-8"), filename=str(path))


def test_integration_init_does_not_import_homeassistant_at_runtime():
    """__init__ must stay importable without HA so tests can use the core."""
    tree = ast.parse((COMPONENT / "__init__.py").read_text(encoding="utf-8"))
    # Runtime homeassistant imports must only appear inside functions.
    top_level_runtime = [
        node for node in tree.body
        if (isinstance(node, ast.Import) and any("homeassistant" in a.name for a in node.names))
        or (isinstance(node, ast.ImportFrom) and node.module and "homeassistant" in node.module)
    ]
    assert not top_level_runtime, "__init__.py imports homeassistant at module level"
