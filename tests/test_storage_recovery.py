"""Production readiness regressions: storage."""

import asyncio
import subprocess
import sys
import threading

import pytest
from aiogram.fsm.storage.base import StorageKey

from shop_bot.bot.storage import SQLiteStorage
from shop_bot.core.asyncio import run_sync
from shop_bot.core.exceptions import ServiceError
from shop_bot.core.instance import single_instance
from shop_bot.db.session import connect
from shop_bot.services.subscriptions import runtime


async def test_cancelled_db_thread_keeps_ownership_until_commit():
    started, release = threading.Event(), threading.Event()

    def write():
        started.set()
        assert release.wait(3)

    async def worker():
        async with runtime.operation_lock():
            await run_sync(write)

    task = asyncio.create_task(worker())
    await asyncio.to_thread(started.wait, 2)
    task.cancel()
    await asyncio.sleep(0)
    with pytest.raises(ServiceError):
        async with runtime.operation_lock():
            pass
    release.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    async with runtime.operation_lock():
        pass


@pytest.mark.slow
def test_instance_lock_is_released_on_process_death(tmp_path):
    database = tmp_path / "singleton.db"
    code = "from pathlib import Path; from shop_bot.core.instance import single_instance; lock=single_instance(Path(__import__('sys').argv[1])); lock.__enter__()"
    with single_instance(database):
        child = subprocess.run([sys.executable, "-c", code, str(database)], capture_output=True)
        assert child.returncode != 0
        assert b"Another shopbot instance" in child.stderr
    child = subprocess.run(
        [sys.executable, "-c", code + "; __import__('os')._exit(77)", str(database)]
    )
    assert child.returncode == 77
    with single_instance(database):
        pass


async def test_fsm_survives_recreation_and_isolates_all_key_dimensions():
    key = StorageKey(bot_id=1, chat_id=100, user_id=100)
    first = SQLiteStorage()
    await first.transition(key, "Payment:waiting", {"checkout_key": "durable"})
    await first.close()
    second = SQLiteStorage()
    assert await second.get_state(key) == "Payment:waiting"
    assert await second.get_data(key) == {"checkout_key": "durable"}
    await asyncio.gather(*(second.update_data(key, {str(i): i}) for i in range(10)))
    assert len(await second.get_data(key)) == 11
    for other in (
        StorageKey(bot_id=2, chat_id=100, user_id=100),
        StorageKey(bot_id=1, chat_id=100, user_id=100, thread_id=1),
        StorageKey(bot_id=1, chat_id=100, user_id=100, destiny="other"),
    ):
        assert await second.get_data(other) == {}
    await second.transition(key, None, {})
    assert await second.get_state(key) is None


async def test_fsm_can_clear_corrupt_data():
    storage = SQLiteStorage()
    key = StorageKey(bot_id=1, chat_id=100, user_id=100)
    await storage.transition(key, "Payment:waiting", {})
    with connect() as conn:
        conn.execute("UPDATE fsm_storage SET data='broken'")
    assert await storage.get_state(key) == "Payment:waiting"
    await storage.transition(key, None, {})
    assert await storage.get_data(key) == {}
