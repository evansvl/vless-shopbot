"""Kill subprocesses at actual durable boundaries; replay against a fake HTTP panel."""

import asyncio
import os
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import httpx
import pytest
from test_subscriptions import paid_order

from shop_bot.core.time import parse_date
from shop_bot.db import commerce, provisioning
from shop_bot.db.session import connect
from shop_bot.db.subscriptions import get_user_keys
from shop_bot.services import subscriptions

pytestmark = pytest.mark.slow  # every test starts a real Python process

SCRIPT = r"""
import asyncio, os, sys
from contextlib import contextmanager
from shop_bot.db import commerce, provisioning
from shop_bot.services import subscriptions
from shop_bot.integrations.remnawave.client import RemnawaveClient

phase = sys.argv[2]
def wrap(name):
    target = provisioning if name in ('insert_operation', 'complete_fulfillment') else commerce
    original = getattr(target, name)
    def call(*args, **kwargs):
        result = original(*args, **kwargs)
        os._exit(77)
    setattr(target, name, call)

if phase == 'prepared': wrap('insert_operation')
if phase == 'provisioning': wrap('set_payment_state')
if phase == 'remote':
    for method in ('create_user', 'update_user'):
        original = getattr(RemnawaveClient, method)
        def factory(original):
            async def call(*args, **kwargs):
                await original(*args, **kwargs)
                os._exit(77)
            return call
        setattr(RemnawaveClient, method, factory(original))
if phase == 'before_commit':
    def crash(*args): os._exit(77)
    provisioning.complete_fulfillment = crash
if phase == 'during_commit':
    original_finish = provisioning.complete_fulfillment
    original_connect = provisioning.connect
    class Proxy:
        def __init__(self, conn): self.conn=conn
        def execute(self, sql, *args):
            result=self.conn.execute(sql, *args)
            if "UPDATE payments SET status='fulfilled'" in sql: os._exit(77)
            return result
    @contextmanager
    def interrupted_connect(**kwargs):
        with original_connect(**kwargs) as conn: yield Proxy(conn)
    def finish(*args):
        provisioning.connect = interrupted_connect
        return original_finish(*args)
    provisioning.complete_fulfillment=finish
if phase == 'committed': wrap('complete_fulfillment')
asyncio.run(subscriptions.fulfill(sys.argv[1]))
raise AssertionError('crash boundary not reached')
"""


@pytest.mark.parametrize("action", ["new", "extend"])
@pytest.mark.parametrize(
    "phase", ["prepared", "provisioning", "remote", "before_commit", "during_commit", "committed"]
)
async def test_process_death_at_provisioning_boundaries(
    customer, remote, phase, action, payment_provider
):
    if action == "extend":
        await subscriptions.fulfill(paid_order(customer, provider=payment_provider))
    order = paid_order(customer, action, 1 if action == "extend" else 0, provider=payment_provider)

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def respond(self):
            content = self.rfile.read(int(self.headers.get("Content-Length", "0")))
            response = remote.handle(
                httpx.Request(self.command, "http://panel" + self.path, content=content)
            )
            self.send_response(response.status_code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(response.content)))
            self.end_headers()
            self.wfile.write(response.content)

        do_GET = respond
        do_POST = respond
        do_PATCH = respond

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        environment = os.environ | {
            "REMNAWAVE_BASE_URL": f"http://127.0.0.1:{server.server_port}",
            "REMNAWAVE_API_TOKEN": "fake",
        }
        child = await asyncio.to_thread(
            subprocess.run,
            [sys.executable, "-c", SCRIPT, order, phase],
            env=environment,
            capture_output=True,
            timeout=30,
        )
        assert child.returncode == 77, child.stderr.decode(errors="replace")
    finally:
        server.shutdown()
        server.server_close()
        thread.join()
    target = provisioning.get_operation(order)["target_expiry"]
    await subscriptions.fulfill(order)
    await subscriptions.fulfill(order)
    assert len(remote.users) == 1
    assert parse_date(get_user_keys(customer)[0]["expiry_date"]) == parse_date(target)
    assert commerce.get_order(order)["status"] == "fulfilled"
    expected = 2 if action == "extend" else 1
    with connect() as conn:
        assert conn.execute("SELECT count(*) FROM transactions").fetchone()[0] == expected
        assert conn.execute("SELECT total_spent FROM users").fetchone()[0] == expected * 100
        assert conn.execute("SELECT count(*) FROM notifications").fetchone()[0] == expected
        assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"


@pytest.mark.parametrize("phase", ["claimed", "accepted"])
async def test_real_process_death_does_not_repeat_outbox(
    customer, remote, tmp_path, phase, payment_provider
):
    from helpers import FakeBot

    from shop_bot.bot.notifications import deliver_pending
    from shop_bot.db import notifications

    await subscriptions.fulfill(paid_order(customer, provider=payment_provider))
    external = tmp_path / "telegram-accepted.txt"
    script = r"""
import asyncio,os,sys
from pathlib import Path
from shop_bot.bot.notifications import deliver_pending
from shop_bot.db import notifications
class Bot:
    id=123456
    async def send_message(self,*args,**kwargs):
        with open(sys.argv[2],'a') as output:
            output.write('accepted\n'); output.flush(); os.fsync(output.fileno())
        return type('Message',(),{'message_id':42})()
if sys.argv[1]=='claimed':
    original=notifications.claim
    def claim(*args):
        original(*args); os._exit(77)
    notifications.claim=claim
else:
    def finish(*args,**kwargs): os._exit(77)
    notifications.finish=finish
asyncio.run(deliver_pending(Bot()))
"""
    child = await asyncio.to_thread(
        subprocess.run,
        [sys.executable, "-c", script, phase, str(external)],
        capture_output=True,
        timeout=20,
    )
    assert child.returncode == 77, child.stderr
    notifications.recover_interrupted()
    bot = FakeBot()
    await deliver_pending(bot)
    assert bot.calls == 0
    assert external.exists() == (phase == "accepted")
    with connect() as conn:
        assert conn.execute("SELECT status FROM notifications").fetchone()[0] == "uncertain"
