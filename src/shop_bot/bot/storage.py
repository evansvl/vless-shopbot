"""Persistent FSM for the single-process SQLite deployment."""

import json
from dataclasses import asdict

from aiogram.fsm.storage.base import BaseStorage, StorageKey

from shop_bot.core.asyncio import run_sync
from shop_bot.db.session import connect


class SQLiteStorage(BaseStorage):
    @staticmethod
    def _key(key: StorageKey):
        return json.dumps(asdict(key), sort_keys=True, separators=(",", ":"))

    def _read(self, key):
        with connect() as conn:
            row = conn.execute(
                "SELECT state,data FROM fsm_storage WHERE storage_key=?", (self._key(key),)
            ).fetchone()
            return (row[0], row[1]) if row else (None, "{}")

    def _write(self, key, *, state=..., data=..., update=False):
        with connect(immediate=True) as conn:
            identity = self._key(key)
            row = conn.execute(
                "SELECT state,data FROM fsm_storage WHERE storage_key=?", (identity,)
            ).fetchone()
            old_state = row[0] if row else None
            old_data = json.loads(row[1]) if row and update else {}
            new_state = old_state if state is ... else getattr(state, "state", state)
            new_data = old_data | data if update else data
            encoded = (row[1] if row else "{}") if data is ... else json.dumps(new_data)
            if new_state is None and not new_data:
                conn.execute("DELETE FROM fsm_storage WHERE storage_key=?", (identity,))
            else:
                conn.execute(
                    "INSERT INTO fsm_storage(storage_key,state,data) VALUES (?,?,?) "
                    "ON CONFLICT(storage_key) DO UPDATE SET state=excluded.state,"
                    "data=excluded.data,updated_at=CURRENT_TIMESTAMP",
                    (identity, new_state, encoded),
                )
            return new_data

    async def transition(self, key, state, data):
        await run_sync(self._write, key, state=state, data=data)

    async def set_state(self, key, state=None):
        await run_sync(self._write, key, state=state)

    async def get_state(self, key):
        return (await run_sync(self._read, key))[0]

    async def set_data(self, key, data):
        await run_sync(self._write, key, data=dict(data))

    async def get_data(self, key):
        return json.loads((await run_sync(self._read, key))[1])

    async def update_data(self, key, data):
        return await run_sync(self._write, key, data=dict(data), update=True)

    async def close(self):
        pass


async def transition(context, state, data):
    if isinstance(context.storage, SQLiteStorage):
        await context.storage.transition(context.key, state, data)
    else:
        await context.set_data(data)
        await context.set_state(state)
