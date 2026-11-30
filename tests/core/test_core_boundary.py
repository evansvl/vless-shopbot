"""Граница ядра: `vless_shopbot_core` импортируется без веба, БД, Redis, HTTP и standalone (план 3.1, 5.3)."""

import subprocess
import sys
import textwrap
from pathlib import Path

SRC = Path(__file__).resolve().parents[2] / "src"

# Ядро никогда не импортирует эти пакеты.
FORBIDDEN = (
    "flask",
    "sqlalchemy",
    "redis",
    "httpx",
    "aiohttp",
    "sunrise_infrastructure",
    "sunrise_bot",
    "sunrise_worker",
    "shop_bot",
)
# Модели, порты и ошибки обходятся ещё и без aiogram: его типы нужны только экранам и запуску.
WITHOUT_AIOGRAM = (
    "vless_shopbot_core.models",
    "vless_shopbot_core.ports",
    "vless_shopbot_core.errors",
    "vless_shopbot_core.operations",
)

PROBE = textwrap.dedent(
    """
    import importlib
    import importlib.abc
    import pkgutil
    import sys

    blocked = set(sys.argv[1].split(","))


    class Block(importlib.abc.MetaPathFinder):
        def find_spec(self, name, path=None, target=None):
            if name.split(".")[0] in blocked:
                raise ImportError(f"ядро импортирует запрещённый модуль {name}")
            return None


    sys.meta_path.insert(0, Block())
    names = sys.argv[2].split(",") if len(sys.argv) > 2 else None
    if names is None:
        import vless_shopbot_core

        names = ["vless_shopbot_core"] + [
            info.name for info in pkgutil.walk_packages(vless_shopbot_core.__path__, "vless_shopbot_core.")
        ]
    for name in names:
        importlib.import_module(name)
    leaked = sorted(name for name in sys.modules if name.split(".")[0] in blocked)
    assert not leaked, leaked
    print(len(names))
    """
)


def probe(blocked, modules=()):
    args = [sys.executable, "-c", PROBE, ",".join(blocked)]
    if modules:
        args.append(",".join(modules))
    return subprocess.run(
        args, capture_output=True, text=True, env={"PYTHONPATH": str(SRC)}, timeout=60, check=False
    )


def test_every_core_module_imports_without_forbidden_packages():
    result = probe(FORBIDDEN)
    assert result.returncode == 0, result.stderr
    assert int(result.stdout) >= 5


def test_models_and_ports_do_not_need_aiogram():
    result = probe((*FORBIDDEN, "aiogram"), WITHOUT_AIOGRAM)
    assert result.returncode == 0, result.stderr


def test_probe_catches_a_forbidden_import():
    result = probe(("vless_shopbot_core",), ("vless_shopbot_core.models",))
    assert result.returncode != 0
    assert "запрещённый модуль vless_shopbot_core" in result.stderr


def test_old_names_point_to_the_core():
    import sunrise_core.errors
    import sunrise_core.operations
    import vless_shopbot_core.errors
    import vless_shopbot_core.operations

    assert sunrise_core.operations is vless_shopbot_core.operations
    assert sunrise_core.errors.DomainError is vless_shopbot_core.errors.DomainError
    assert isinstance(sunrise_core.errors.missing(), vless_shopbot_core.errors.DomainError)
