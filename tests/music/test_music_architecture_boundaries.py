"""Static dependency-direction checks for the modular music subsystem."""

import ast
from pathlib import Path

import pytest


ROOT = Path(__file__).resolve().parents[2]

# Each layer may depend on the layers to its right, never on outer layers.
FORBIDDEN_BY_LAYER = {
    "domain": {
        "music.application",
        "music.ports",
        "music.infrastructure",
        "music.presentation",
        "handlers",
        "services",
        "storage",
        "security",
        "core",
        "config",
        "telebot",
        "aiogram",
        "pyrogram",
        "sqlite3",
        "requests",
        "httpx",
        "aiohttp",
        "urllib",
        "urllib3",
        "yt_dlp",
        "lyricsgenius",
        "shazamio",
    },
    "ports": {
        "music.application",
        "music.infrastructure",
        "music.presentation",
        "handlers",
        "services",
        "storage",
        "security",
        "core",
        "config",
        "telebot",
        "aiogram",
        "pyrogram",
        "sqlite3",
        "requests",
        "httpx",
        "aiohttp",
        "urllib",
        "urllib3",
        "yt_dlp",
    },
    "application": {
        "music.infrastructure",
        "music.presentation",
        "handlers",
        "services",
        "storage",
        "security",
        "core",
        "config",
        "telebot",
        "aiogram",
        "pyrogram",
        "sqlite3",
        "requests",
        "httpx",
        "aiohttp",
        "urllib",
        "urllib3",
        "yt_dlp",
        "lyricsgenius",
    },
    "infrastructure": {
        "music.application",
        "music.presentation",
        "handlers",
        "services",
        "storage",
        "security",
        "core",
        "telebot",
        "aiogram",
        "pyrogram",
    },
    "presentation": {
        "music.infrastructure",
        "handlers",
        "services",
        "storage",
        "security",
        "core",
        "config",
        "sqlite3",
        "requests",
        "httpx",
        "aiohttp",
        "urllib",
        "urllib3",
        "yt_dlp",
    },
}


def _module_name(path: Path) -> str:
    """Return the dotted module name for a project Python file."""
    parts = list(path.relative_to(ROOT).with_suffix("").parts)
    if parts[-1] == "__init__":
        parts.pop()
    return ".".join(parts)


def _imported_modules(path: Path) -> set[str]:
    """Resolve absolute and relative imports to dotted module names."""
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    module_name = _module_name(path)
    package_parts = module_name.split(".")
    if path.name != "__init__.py":
        package_parts.pop()
    imported: set[str] = set()

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported.update(alias.name for alias in node.names)
            continue
        if not isinstance(node, ast.ImportFrom):
            continue

        if node.level:
            base_parts = package_parts[: len(package_parts) - node.level + 1]
            if node.module:
                base_parts.extend(node.module.split("."))
            base = ".".join(base_parts)
            imported.add(base)
            if node.module is None:
                imported.update(f"{base}.{alias.name}" for alias in node.names)
        elif node.module:
            imported.add(node.module)

    return imported


def _matches_prefix(module: str, prefix: str) -> bool:
    return module == prefix or module.startswith(f"{prefix}.")


# These are outer Telegram integration/composition modules. Their small,
# explicit dependencies on shared application adapters are intentional;
# workflow, state, and policy modules must remain inside the music package.
PRESENTATION_INTEGRATION_IMPORTS = {
    "music.presentation.telegram.music_handlers": {
        "config",
        "core.request_context",
        "handlers.common",
        "handlers.keyboards",
    },
    "music.presentation.telegram.popular_handlers": {
        "core.request_context",
        "handlers.common",
        "handlers.keyboards",
    },
    "music.presentation.telegram.music_telemetry_callbacks": {
        "services.runtime_metrics",
    },
}

# Shared log sanitization is intentionally reused by the provider adapter.
# Keep this exception scoped to one infrastructure module and one helper.
SHARED_INFRASTRUCTURE_IMPORTS = {
    "music.infrastructure.provider_runtime": {
        "core.privacy",
    },
}


@pytest.mark.parametrize(
    ("layer", "forbidden_prefixes"),
    sorted((layer, prefixes) for layer, prefixes in FORBIDDEN_BY_LAYER.items()),
)
def test_music_layer_respects_dependency_direction(
    layer: str,
    forbidden_prefixes: set[str],
):
    """Reject imports that cross the declared music layer boundaries."""
    package_dir = ROOT / "music" / layer
    violations = []

    for source_file in sorted(package_dir.rglob("*.py")):
        module_name = _module_name(source_file)
        allowed_imports = PRESENTATION_INTEGRATION_IMPORTS.get(
            module_name, set()
        ) | SHARED_INFRASTRUCTURE_IMPORTS.get(module_name, set())
        for imported in _imported_modules(source_file):
            is_explicitly_allowed = any(
                _matches_prefix(imported, allowed) for allowed in allowed_imports
            )
            if is_explicitly_allowed:
                continue
            if any(_matches_prefix(imported, prefix) for prefix in forbidden_prefixes):
                violations.append(f"{source_file.relative_to(ROOT)} imports {imported}")

    assert not violations, "\n".join(violations)


def _music_import_graph() -> dict[str, set[str]]:
    """Build a static graph of imports between modules in the music package."""
    package_dir = ROOT / "music"
    module_paths = {_module_name(path): path for path in package_dir.rglob("*.py")}
    graph: dict[str, set[str]] = {}
    for module_name, source_file in module_paths.items():
        dependencies = set()
        for imported in _imported_modules(source_file):
            if imported in module_paths:
                dependencies.add(imported)
                continue
            matches = [
                candidate
                for candidate in module_paths
                if imported.startswith(f"{candidate}.")
            ]
            if matches:
                dependencies.add(max(matches, key=len))
        graph[module_name] = dependencies
    return graph


def _find_import_cycle(graph: dict[str, set[str]]) -> list[str] | None:
    """Return one concrete cycle path, if the static import graph contains one."""
    visited: set[str] = set()
    active: list[str] = []
    active_set: set[str] = set()

    def visit(module: str) -> list[str] | None:
        if module in active_set:
            cycle_start = active.index(module)
            return [*active[cycle_start:], module]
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


def test_music_package_has_no_static_import_cycles():
    """Report a concrete module path when a static import cycle is found."""
    cycle = _find_import_cycle(_music_import_graph())
    assert cycle is None, "Music import cycle detected: " + " -> ".join(cycle or [])
