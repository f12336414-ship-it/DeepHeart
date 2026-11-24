from __future__ import annotations

import ast
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SRC_ROOT = ROOT / "src" / "deepheart"

LAYER_ORDER: dict[str, int] = {
    "runtime": 0,
    "scheduling": 1,
    "memory": 1,
    "bots": 2,
    "capabilities": 3,
    "workflows": 4,
    "entrypoints": 5,
}
COMPAT_SHIMS = frozenset({"deepheart.cli", "deepheart.channels", "deepheart.memory_mcp"})
TOP_ENTRYPOINTS = frozenset({"deepheart", "deepheart.__main__"}) | COMPAT_SHIMS
EXPECTED_TOP_MODULES = frozenset({"__init__.py", "__main__.py", "cli.py", "channels.py", "memory_mcp.py"})


def _discover_modules() -> dict[str, tuple[Path, bool]]:
    modules: dict[str, tuple[Path, bool]] = {}
    for path in sorted(SRC_ROOT.rglob("*.py")):
        if "__pycache__" in path.parts:
            continue
        rel = path.relative_to(SRC_ROOT)
        parts = list(rel.parts)
        is_pkg = parts[-1] == "__init__.py"
        if is_pkg:
            parts = parts[:-1]
        else:
            parts[-1] = path.stem
        mod_name = ".".join(["deepheart", *parts])
        modules[mod_name] = (path, is_pkg)
    return modules


def _resolve_import_from(src_mod: str, is_pkg: bool, node: ast.ImportFrom, known: set[str]) -> list[str]:
    if node.level == 0:
        base = node.module or ""
    else:
        parts = src_mod.split(".")
        pkg_parts = parts if is_pkg else parts[:-1]
        up = node.level - 1
        if up > len(pkg_parts):
            return []
        anchor = pkg_parts[: len(pkg_parts) - up]
        base = ".".join([*anchor, node.module] if node.module else anchor)

    if not base or (base != "deepheart" and not base.startswith("deepheart.")):
        return []

    targets: list[str] = []
    for alias in node.names:
        if alias.name == "*":
            targets.append(base)
            continue
        candidate = f"{base}.{alias.name}"
        if candidate in known:
            targets.append(candidate)
        else:
            targets.append(base)
    return targets


def _module_imports(modules: dict[str, tuple[Path, bool]]) -> dict[str, set[str]]:
    known = set(modules)
    edges: dict[str, set[str]] = {}
    for mod_name, (path, is_pkg) in modules.items():
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        deps: set[str] = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    if alias.name == "deepheart" or alias.name.startswith("deepheart."):
                        deps.add(alias.name)
            elif isinstance(node, ast.ImportFrom):
                deps.update(_resolve_import_from(mod_name, is_pkg, node, known))
        edges[mod_name] = deps
    return edges


def _tarjan_sccs(nodes: set[str], adj: dict[str, set[str]]) -> list[list[str]]:
    index = 0
    indices: dict[str, int] = {}
    lowlink: dict[str, int] = {}
    stack: list[str] = []
    on_stack: set[str] = set()
    sccs: list[list[str]] = []

    def strongconnect(node: str) -> None:
        nonlocal index
        indices[node] = index
        lowlink[node] = index
        index += 1
        stack.append(node)
        on_stack.add(node)

        for nxt in sorted(adj.get(node, ())):
            if nxt not in nodes:
                continue
            if nxt not in indices:
                strongconnect(nxt)
                lowlink[node] = min(lowlink[node], lowlink[nxt])
            elif nxt in on_stack:
                lowlink[node] = min(lowlink[node], indices[nxt])

        if lowlink[node] == indices[node]:
            component: list[str] = []
            while True:
                member = stack.pop()
                on_stack.remove(member)
                component.append(member)
                if member == node:
                    break
            sccs.append(sorted(component))

    for node in sorted(nodes):
        if node not in indices:
            strongconnect(node)
    return [comp for comp in sccs if len(comp) > 1]


def test_every_top_level_package_is_assigned_a_layer():
    packages = {
        entry.name
        for entry in SRC_ROOT.iterdir()
        if entry.is_dir() and entry.name != "__pycache__"
    }
    top_modules = {
        entry.name
        for entry in SRC_ROOT.iterdir()
        if entry.is_file() and entry.suffix == ".py"
    }
    assert packages == set(LAYER_ORDER)
    assert top_modules == EXPECTED_TOP_MODULES


def test_cross_package_imports_strictly_follow_layer_order():
    modules = _discover_modules()
    edges = _module_imports(modules)
    violations: list[str] = []

    for src_mod, deps in sorted(edges.items()):
        if src_mod in TOP_ENTRYPOINTS:
            continue
        src_parts = src_mod.split(".")
        assert len(src_parts) >= 2 and src_parts[1] in LAYER_ORDER, f"Unclassified module: {src_mod}"
        src_pkg = src_parts[1]
        for dst_mod in sorted(deps):
            if dst_mod in TOP_ENTRYPOINTS:
                continue
            dst_parts = dst_mod.split(".")
            if len(dst_parts) < 2 or dst_parts[1] not in LAYER_ORDER:
                violations.append(f"{src_mod} -> {dst_mod} (unknown target package)")
                continue
            dst_pkg = dst_parts[1]
            if src_pkg != dst_pkg and not (LAYER_ORDER[src_pkg] > LAYER_ORDER[dst_pkg]):
                violations.append(
                    f"{src_mod} [L{LAYER_ORDER[src_pkg]}:{src_pkg}] -> "
                    f"{dst_mod} [L{LAYER_ORDER[dst_pkg]}:{dst_pkg}]"
                )

    assert violations == [], "Forbidden cross-layer imports:\n" + "\n".join(violations)


def test_no_package_or_module_import_cycles():
    modules = _discover_modules()
    edges = _module_imports(modules)
    impl_mods = set(modules) - TOP_ENTRYPOINTS

    pkg_adj: dict[str, set[str]] = {pkg: set() for pkg in LAYER_ORDER}
    mod_adj: dict[str, set[str]] = {mod: set() for mod in impl_mods}

    for src_mod in impl_mods:
        src_pkg = src_mod.split(".")[1]
        for dst_mod in edges[src_mod]:
            if dst_mod not in impl_mods or dst_mod == src_mod:
                continue
            mod_adj[src_mod].add(dst_mod)
            dst_pkg = dst_mod.split(".")[1]
            if dst_pkg != src_pkg:
                pkg_adj[src_pkg].add(dst_pkg)

    pkg_sccs = _tarjan_sccs(set(LAYER_ORDER), pkg_adj)
    mod_sccs = _tarjan_sccs(impl_mods, mod_adj)
    assert pkg_sccs == [], f"Package import cycles detected: {pkg_sccs}"
    assert mod_sccs == [], f"Module import cycles detected: {mod_sccs}"


def test_implementation_modules_do_not_import_compatibility_shims():
    modules = _discover_modules()
    edges = _module_imports(modules)
    shim_imports: list[str] = []
    forbidden = COMPAT_SHIMS | {"deepheart.__main__"}

    for src_mod, deps in sorted(edges.items()):
        if src_mod in TOP_ENTRYPOINTS:
            continue
        for dst_mod in sorted(deps):
            if any(dst_mod == shim or dst_mod.startswith(f"{shim}.") for shim in forbidden):
                shim_imports.append(f"{src_mod} -> {dst_mod}")

    assert shim_imports == [], "Implementation modules must not depend on legacy shims:\n" + "\n".join(shim_imports)


def test_runtime_mount_and_browser_assets_invariants():
    assistant_runtime = (SRC_ROOT / "capabilities" / "assistant" / "assistant_runtime.py").read_text(encoding="utf-8")
    assert "deepheart.__file__" in assistant_runtime

    browser_root = SRC_ROOT / "capabilities" / "browser"
    for rel in ("browser_worker.cjs", "attended_chat.cjs", "csdn_search.cjs", "attended_extension/manifest.json"):
        assert (browser_root / rel).is_file(), f"Missing browser asset: {browser_root / rel}"

    pyproject = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    assert pyproject["project"]["scripts"]["deepheart"] == "deepheart.entrypoints.cli:main"
    assert "deepheart.capabilities.browser" in pyproject["tool"]["setuptools"]["package-data"]


def test_acp_sdk_is_isolated_to_runtime_acp_sdk_client():
    modules = _discover_modules()
    offenders: list[str] = []
    for mod_name, (path, _is_pkg) in sorted(modules.items()):
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        imports_acp = False
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                if any(alias.name == "acp" or alias.name.startswith("acp.") for alias in node.names):
                    imports_acp = True
            elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
                if node.module == "acp" or node.module.startswith("acp."):
                    imports_acp = True
        if imports_acp and mod_name != "deepheart.runtime.acp.sdk_client":
            offenders.append(mod_name)
    assert offenders == []
