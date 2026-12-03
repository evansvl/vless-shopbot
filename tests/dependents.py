"""Which test files depend on a change: the selection of `--level=commit` (tests/levels.py).

A static import graph instead of pytest-testmon: testmon needs a coverage-instrumented run to
seed its database and keep it fresh, slows every run it watches, and cannot see what a test
reaches through a subprocess, a migration file read by Alembic or a template on disk. The graph
is computed from the sources each time, so it has no state to go stale.

A test file depends on every repository module it imports, directly or through other modules,
and on the conftest.py files above it. A changed file outside Python (a template, a snapshot, an
SQL fixture) counts as a change of the modules next to it and of the tests that name it.
A change of the build or test configuration selects everything (`None`).
"""

from __future__ import annotations

import ast
import re
import subprocess
from functools import cache
from pathlib import Path

EVERYTHING = ("pyproject.toml", "uv.lock", "Makefile", "tests/levels.py", "tests/dependents.py")
SKIP_DIRS = {"__pycache__", ".ruff_cache", ".venv", "fixtures"}


def changed_files(root: Path, since: str) -> set[str]:
    """Paths changed against `since` in the working tree, staged or not, and untracked files."""

    def git(*args: str) -> list[str]:
        out = subprocess.run(
            ["git", "-C", str(root), *args], capture_output=True, text=True, check=True
        ).stdout
        return [line for line in out.splitlines() if line]

    return set(git("diff", "--name-only", since)) | set(
        git("ls-files", "--others", "--exclude-standard")
    )


def _modules(root: Path) -> dict[str, str]:
    """Module name -> repository path, for src packages and for tests (tests/ is on sys.path)."""
    names: dict[str, str] = {}
    for base in (root / "src", root / "tests"):
        for path in base.rglob("*.py"):
            if SKIP_DIRS.intersection(path.relative_to(base).parts[:-1]):
                continue
            parts = list(path.relative_to(base).with_suffix("").parts)
            if parts[-1] == "__init__":
                parts.pop()
            if parts:
                names[".".join(parts)] = path.relative_to(root).as_posix()
    return names


def _package(name: str, path: str) -> str:
    return name if path.endswith("__init__.py") else name.rpartition(".")[0]


def _imports(root: Path, name: str, path: str, names: dict[str, str]) -> set[str]:
    """Repository files a module imports, with the packages on the way."""
    try:
        tree = ast.parse((root / path).read_bytes())
    except SyntaxError:
        return set()
    wanted: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            wanted.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            base = node.module or ""
            if node.level:
                package = _package(name, path).split(".")
                package = package[: len(package) - node.level + 1]
                base = ".".join([*package, base] if base else package)
            wanted.add(base)
            wanted.update(f"{base}.{alias.name}" for alias in node.names)
    found = set()
    for module in wanted:
        parts = module.split(".")
        for end in range(1, len(parts) + 1):
            file = names.get(".".join(parts[:end]))
            if file:
                found.add(file)
    return found


@cache
def _graph(root: Path) -> dict[str, set[str]]:
    names = _modules(root)
    return {path: _imports(root, name, path, names) for name, path in names.items()}


def _closure(graph: dict[str, set[str]], start: str) -> set[str]:
    seen, todo = set(), [start]
    while todo:
        path = todo.pop()
        if path not in seen:
            seen.add(path)
            todo.extend(graph.get(path, ()))
    return seen


def _as_python(root: Path, path: str, graph: dict[str, set[str]]) -> set[str]:
    """Python files a changed non-Python file stands for."""
    if path.startswith("src/"):
        directory = (root / path).parent
        while directory != root:
            here = {p for p in graph if Path(p).parent == directory.relative_to(root)}
            if here:
                return here
            directory = directory.parent
        return set()
    if path.startswith("tests/"):
        needles = {Path(path).name, Path(path).stem, Path(path).parent.name}
        pattern = re.compile("|".join(re.escape(n) for n in needles if len(n) > 3) or "$^")
        return {
            p
            for p in graph
            if p.startswith("tests/") and pattern.search((root / p).read_text(encoding="utf-8"))
        }
    return set()


def dependent_tests(root: Path, changed: set[str]) -> set[str] | None:
    """Test files (repository paths) that depend on a changed file; None means all of them."""
    if any(path in EVERYTHING for path in changed):
        return None
    graph = _graph(root)
    targets = set()
    for path in changed:
        if path.endswith(".py"):
            targets.add(path)
        else:
            targets |= _as_python(root, path, graph)
    selected = set()
    for test in graph:
        name = Path(test).name
        if not (test.startswith("tests/") and name.startswith("test_")):
            continue
        conftests = {
            parent.joinpath("conftest.py").as_posix()
            for parent in Path(test).parents
            if parent.as_posix().startswith("tests")
        }
        depends = _closure(graph, test)
        for conftest in conftests & graph.keys():
            depends |= _closure(graph, conftest)
        if depends & targets:
            selected.add(test)
    return selected


def contract_areas(changed: set[str]) -> set[str] | None:
    """Contract areas (`Balance`, `Payments`, ...) a change is about; None means all of them.

    A changed Python file is about the areas whose words are words of its name or its folder:
    `src/shop_bot/standalone/store/payments.py` is about `Payments`. When one changed file is
    about no area (a shared model, a fake, the contracts' base), every area is kept.
    """
    found: set[str] = set()
    for path in changed:
        if not path.endswith(".py"):
            continue
        parts = Path(path).with_suffix("").parts[-2:]
        words = {word for part in parts for word in part.lower().split("_")}
        areas = {area for area, keys in AREAS.items() if keys & words}
        if not areas:
            return None
        found |= areas
    return found or None


AREAS = {
    "Balance": {"balance"},
    "BotDirectory": {"directory"},
    "Catalog": {"catalog"},
    "Clock": {"clock"},
    "Customers": {"customer", "customers"},
    "Jobs": {"jobs"},
    "Legal": {"legal"},
    "MerchantGateway": {"merchant", "gateway"},
    "OperationsQueue": {"operations"},
    "Outbox": {"outbox"},
    "PanelBackend": {"panel"},
    "Payments": {"payment", "payments"},
    "Promos": {"promo", "promos"},
    "Referrals": {"referral", "referrals"},
    "SettingsEditor": {"settings"},
    "SettingsSource": {"settings"},
    "Storefront": {"storefront"},
    "SubscriptionExtrasSource": {"extras"},
    "Subscriptions": {"subscription", "subscriptions"},
    "SupportDesk": {"support"},
}
"""Words that name each contract area in a path."""
