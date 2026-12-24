"""Static import-cycle guard for core, music, and services packages."""

import ast
from pathlib import Path


ROOT = Path(__file__).resolve().parents[2]
PROJECT_PACKAGES = ("core", "music", "services")


def _module_name(path: Path) -> str:
    parts = list(path.relative_to(ROOT).with_suffix("").parts)
    if parts[-1] == "__init__":
        parts.pop()
    return ".".join(parts)


def _project_modules() -> dict[str, Path]:
    modules = {}
    for package in PROJECT_PACKAGES:
        for path in sorted((ROOT / package).rglob("*.py")):
            modules[_module_name(path)] = path
    return modules


def _resolve_imports(path: Path, known_modules: set[str]) -> set[str]:
    """Resolve project-local absolute and relative imports to module names."""
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    module_name = _module_name(path)
    package_parts = module_name.split(".")
    if path.name != "__init__.py":
        package_parts.pop()

    resolved = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name in known_modules:
                    resolved.add(alias.name)
            continue
        if not isinstance(node, ast.ImportFrom):
            continue

        if node.level:
            keep = len(package_parts) - node.level + 1
            if keep < 0:
                continue
            base_parts = package_parts[:keep]
            if node.module:
                base_parts.extend(node.module.split("."))
            base = ".".join(base_parts)
        else:
            base = node.module or ""

        if base in known_modules:
            resolved.add(base)
        for alias in node.names:
            child = f"{base}.{alias.name}" if base else alias.name
            if child in known_modules:
                resolved.add(child)

    return resolved


def _build_import_graph(modules: dict[str, Path]) -> dict[str, set[str]]:
    known_modules = set(modules)
    return {
        module_name: _resolve_imports(path, known_modules)
        for module_name, path in modules.items()
    }


def _find_import_cycle(graph: dict[str, set[str]]) -> list[str] | None:
    """Return one concrete import cycle for an actionable assertion message."""
    visited = set()
    active = []
    active_set = set()

    def visit(module: str) -> list[str] | None:
        if module in active_set:
            start = active.index(module)
            return [*active[start:], module]
        if module in visited:
            return None

        active.append(module)
        active_set.add(module)
        for dependency in sorted(graph.get(module, set())):
            cycle = visit(dependency)
            if cycle:
                return cycle
        active.pop()
        active_set.remove(module)
        visited.add(module)
        return None

    for module in sorted(graph):
        cycle = visit(module)
        if cycle:
            return cycle
    return None


def test_core_music_and_services_have_no_static_import_cycles():
    modules = _project_modules()
    graph = _build_import_graph(modules)
    cycle = _find_import_cycle(graph)

    assert cycle is None, (
        "Static import cycle detected across core/, music/, services/: "
        + " -> ".join(cycle or [])
    )
