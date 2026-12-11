"""Граница ядра: `vless_shopbot_core` импортируется без веба, БД, Redis, HTTP и standalone (план 3.1, 5.3)."""

import os
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

SRC = Path(__file__).resolve().parents[2] / "src"

# Ядро никогда не импортирует эти пакеты.
FORBIDDEN = (
    "flask",
    "sqlalchemy",
    "redis",
    "httpx",
    "aiohttp",
    "vless_shopbot_infrastructure",
    "shop_bot",
)
# The bot layer (row 3.1) runs on aiogram, and aiogram brings its own HTTP client, aiohttp:
# these modules may import it through aiogram, everything else of the core may not.
AIOGRAM_LAYER = (
    "vless_shopbot_core.app",
    "vless_shopbot_core.bot",
    "vless_shopbot_core.conversations",
    "vless_shopbot_core.middleware",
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
    names = sys.argv[2].split(",") if len(sys.argv) > 2 and sys.argv[2] else None
    skip = tuple(sys.argv[3].split(",")) if len(sys.argv) > 3 else ()


    def skipped(name):
        return any(name == prefix or name.startswith(prefix + ".") for prefix in skip)


    def walk(package):
        # pkgutil.walk_packages imports every package it enters; a skipped one is not entered.
        found = []
        for info in pkgutil.iter_modules(package.__path__, package.__name__ + "."):
            if skipped(info.name):
                continue
            found.append(info.name)
            if info.ispkg:
                found.extend(walk(importlib.import_module(info.name)))
        return found


    if names is None:
        import vless_shopbot_core

        names = ["vless_shopbot_core"] + walk(vless_shopbot_core)
    for name in names:
        importlib.import_module(name)
    leaked = sorted(name for name in sys.modules if name.split(".")[0] in blocked)
    assert not leaked, leaked
    print(len(names))
    """
)


def probe(blocked, modules=(), skip=()):
    args = [sys.executable, "-c", PROBE, ",".join(blocked), ",".join(modules)]
    if skip:
        args.append(",".join(skip))
    # Only PYTHONPATH from the parent, plus what Windows needs: without SYSTEMROOT asyncio cannot
    # load its socket provider (WinError 10106), and pipes would use the ANSI code page.
    env = {"PYTHONPATH": str(SRC), "PYTHONIOENCODING": "utf-8"}
    env.update({name: os.environ[name] for name in ("SYSTEMROOT",) if name in os.environ})
    return subprocess.run(
        args, capture_output=True, encoding="utf-8", env=env, timeout=60, check=False
    )


@pytest.mark.slow
def test_every_core_module_imports_without_forbidden_packages():
    result = probe(FORBIDDEN, skip=AIOGRAM_LAYER)
    assert result.returncode == 0, result.stderr
    assert int(result.stdout) >= 5


@pytest.mark.slow
def test_bot_layer_imports_only_aiogram_beyond_the_core():
    result = probe(tuple(name for name in FORBIDDEN if name != "aiohttp"))
    assert result.returncode == 0, result.stderr
    assert int(result.stdout) > len(AIOGRAM_LAYER)


@pytest.mark.slow
def test_models_and_ports_do_not_need_aiogram():
    result = probe((*FORBIDDEN, "aiogram"), WITHOUT_AIOGRAM)
    assert result.returncode == 0, result.stderr


@pytest.mark.slow
def test_probe_catches_a_forbidden_import():
    result = probe(("vless_shopbot_core",), ("vless_shopbot_core.models",))
    assert result.returncode != 0
    assert "запрещённый модуль vless_shopbot_core" in result.stderr


def test_the_old_engine_core_package_moved_into_the_core():
    """Row 3.9: `sunrise_core` is gone; its pure modules live in the core under the same names and
    its `errors` alias with `missing()` is `vless_shopbot_core.errors`."""
    import importlib.util

    from vless_shopbot_core.errors import DomainError, missing

    assert importlib.util.find_spec("sunrise_core") is None
    for name in ("content", "devices", "notice_callbacks", "plural", "pricing", "refunds"):
        assert importlib.util.find_spec(f"vless_shopbot_core.{name}") is not None
    assert importlib.util.find_spec("vless_shopbot_core.telegram_content") is not None
    error = missing()
    assert type(error) is DomainError
    assert (error.code, error.message, error.status, error.next_action) == (
        "not_found",
        "Страница не найдена.",
        404,
        "back",
    )
