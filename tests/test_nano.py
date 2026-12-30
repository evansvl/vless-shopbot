"""Nano (XNO) payments: run with `python -m unittest discover -s tests` from the repository root."""

import asyncio
import sys
import tempfile
import unittest
from decimal import Decimal
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from shop_bot.modules import nano  # noqa: E402
from shop_bot.data_manager import database  # noqa: E402

SHOP = "nano_3t6k35gi95xu6tergt6p69ck76ogmitsa8mnijtpxm9fkcm736xtoncuohr3"
OTHER = "nano_11131a3ia3a81w61k4id3i8iw5ri46b3871o4rdji8at5eg3t9izij86w3hz"
NOW = 1_800_000_000


class FakeResponse:
    def __init__(self, body):
        self.body = body

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    def raise_for_status(self):
        pass

    async def json(self, content_type=None):
        return self.body


class FakeNode:
    """Answers receivable, account_history and blocks_info from fixed data."""

    def __init__(self, receivable=None, history=None, blocks=None):
        self.receivable = receivable or {}
        self.history = history
        self.blocks = blocks or {}

    def post(self, url, json=None, timeout=None):
        action = json["action"]
        if action == "receivable":
            body = {"blocks": self.receivable or ""}
        elif action == "account_history":
            body = {"error": "Account not found"} if self.history is None else {"history": self.history}
        else:
            body = {"blocks": {h: self.blocks[h] for h in json["hashes"] if h in self.blocks}}
        return FakeResponse(body)


def send(amount, to=SHOP, confirmed="true", at=NOW + 30):
    return {"amount": str(amount), "confirmed": confirmed, "subtype": "send",
            "local_timestamp": str(at), "contents": {"link_as_account": to}}


def invoice(payment_id, raw, created=NOW):
    return {"payment_id": payment_id, "raw": raw, "created": created,
            "expires": created + nano.INVOICE_LIFETIME_SECONDS}


def find(invoices, node):
    return asyncio.run(nano.find_payments(invoices, SHOP, "http://node", session=node))


class AddressTest(unittest.TestCase):
    def test_valid_addresses(self):
        self.assertTrue(nano.is_valid_address(SHOP))
        self.assertTrue(nano.is_valid_address(OTHER))
        self.assertTrue(nano.is_valid_address(SHOP.replace("nano_", "xrb_")))

    def test_bad_checksum_and_shape(self):
        self.assertFalse(nano.is_valid_address(SHOP[:-1] + "4"))
        self.assertFalse(nano.is_valid_address(SHOP[:-1]))
        self.assertFalse(nano.is_valid_address(SHOP.upper()))
        self.assertFalse(nano.is_valid_address(""))
        self.assertFalse(nano.is_valid_address(None))


class AmountTest(unittest.TestCase):
    def test_raw_to_xno(self):
        self.assertEqual(nano.raw_to_xno(10**30), "1")
        self.assertEqual(nano.raw_to_xno(1_234_567 * 10**24), "1.234567")
        self.assertEqual(nano.raw_to_xno(1), "0.000000000000000000000000000001")

    def test_quote_rounds_up_and_adds_a_tag_with_six_decimals(self):
        raw = nano.quote_raw(Decimal("1.2341"), set())
        self.assertGreater(raw, 1_235 * 10**27)
        self.assertLessEqual(raw, 1_235 * 10**27 + 999 * 10**24)
        self.assertEqual(raw % 10**24, 0)

    def test_quote_skips_taken_amounts_and_gives_up_when_full(self):
        base = 1_000 * 10**27
        taken = {base + t * 10**24 for t in range(1, 1000)}
        self.assertIsNone(nano.quote_raw(Decimal("1"), taken))
        taken.discard(base + 500 * 10**24)
        self.assertEqual(nano.quote_raw(Decimal("1"), taken), base + 500 * 10**24)
        self.assertIsNone(nano.quote_raw(Decimal("0"), set()))

    def test_payment_uri(self):
        self.assertEqual(nano.payment_uri(SHOP, 5), f"nano:{SHOP}?amount=5")


class FindPaymentsTest(unittest.TestCase):
    RAW = 1_235_042 * 10**24

    def test_receivable_send_of_the_exact_amount_pays(self):
        node = FakeNode(receivable={"A" * 64: {"amount": str(self.RAW)}}, blocks={"A" * 64: send(self.RAW)})
        self.assertEqual(find([invoice("p1", self.RAW)], node), {"p1": "A" * 64})

    def test_already_received_send_pays_on_an_opened_account(self):
        history = [{"subtype": "receive", "link": "B" * 64, "amount": str(self.RAW)}]
        node = FakeNode(history=history, blocks={"B" * 64: send(self.RAW)})
        self.assertEqual(find([invoice("p1", self.RAW)], node), {"p1": "B" * 64})

    def test_wrong_amount_unconfirmed_other_address_and_late_sends_do_not_pay(self):
        blocks = {
            "1" * 64: send(self.RAW + 1),
            "2" * 64: send(self.RAW, confirmed="false"),
            "3" * 64: send(self.RAW, to=OTHER),
            "4" * 64: send(self.RAW, at=NOW + nano.INVOICE_LIFETIME_SECONDS + nano.LATE_GRACE_SECONDS + 5),
            "5" * 64: send(self.RAW, at=NOW - 3600),
        }
        node = FakeNode(receivable={h: {} for h in blocks}, blocks=blocks)
        self.assertEqual(find([invoice("p1", self.RAW)], node), {})

    def test_each_invoice_matches_its_own_amount(self):
        other_raw = self.RAW + 10**24
        node = FakeNode(receivable={"C" * 64: {}, "D" * 64: {}},
                        blocks={"C" * 64: send(other_raw), "D" * 64: send(self.RAW)})
        found = find([invoice("p1", self.RAW), invoice("p2", other_raw)], node)
        self.assertEqual(found, {"p1": "D" * 64, "p2": "C" * 64})


class DatabaseTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.saved = database.DB_FILE
        database.DB_FILE = Path(self.tmp.name) / "users.db"
        database.initialize_db()

    def tearDown(self):
        database.DB_FILE = self.saved
        self.tmp.cleanup()

    def _pending(self, payment_id, raw):
        metadata = {"user_id": 1, "months": 1, "payment_method": "Nano", **nano.new_invoice_fields(raw, now=NOW)}
        database.create_pending_transaction(payment_id, 1, 100.0, metadata)

    def test_pending_invoices_are_listed_and_one_block_pays_one_invoice(self):
        self._pending("p1", 10**27)
        self._pending("p2", 2 * 10**27)
        database.create_pending_transaction("ton", 1, 100.0, {"payment_method": "TON Connect"})
        listed = {i["payment_id"]: i["raw"] for i in database.get_pending_nano_transactions()}
        self.assertEqual(listed, {"p1": 10**27, "p2": 2 * 10**27})

        metadata = database.complete_nano_transaction("p1", "e" * 64, 0.001)
        self.assertEqual(metadata["nano_block"], "E" * 64)
        self.assertIsNone(database.complete_nano_transaction("p1", "f" * 64, 0.001))
        self.assertIsNone(database.complete_nano_transaction("p2", "E" * 64, 0.002))
        self.assertEqual([i["payment_id"] for i in database.get_pending_nano_transactions()], ["p2"])

    def test_expired_invoice_is_no_longer_pending(self):
        self._pending("p1", 10**27)
        database.expire_nano_transaction("p1")
        self.assertEqual(database.get_pending_nano_transactions(), [])
        self.assertIsNone(database.complete_nano_transaction("p1", "A" * 64, 0.001))


if __name__ == "__main__":
    unittest.main()
