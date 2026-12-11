"""Static-binding device unlink is idempotent and reconciles an uncertain delete (ported from shipap tests/contract/test_v9_panel_unlink.py at cbcea3b).

All HTTP goes through a synthetic httpx.MockTransport. Adapted: shipap imported `BINDING`, `panel`
and `user` from its tests/contract/test_test_integrations.py, which is not ported; a private copy of
those three helpers (static allow-lists, contract 2.8_uuid) lives in this file.
"""

import json

import httpx
import pytest

from vless_shopbot_infrastructure.panel import PanelUnavailable, RemnawaveTest

UUID = "10000000-0000-4000-8000-000000000001"
SYNTHETIC = "synthetic-credential-placeholder"
SQUAD = "20000000-0000-4000-8000-000000000002"
BINDING = {"uuid": UUID, "short_uuid": "synthetic_short", "username": "sunrise_test_user"}
TARGET = {
    "expires_at": "2027-01-01T00:00:00+00:00",
    "devices_limit": 6,
    "internal_squad_uuid": SQUAD,
}


def panel(handler, **overrides):
    args = dict(
        base_url="https://panel.example.test",
        token=SYNTHETIC,
        contract="2.8_uuid",
        authorized=True,
        allowed_hosts={"panel.example.test"},
        allowed_uuids={UUID},
        allowed_short_uuids={"synthetic_short"},
        allowed_usernames={"sunrise_test_user"},
        allowed_squads={SQUAD},
        allowed_hwids={"synthetic_hwid"},
        bindings={"synthetic_subscription": BINDING},
        transport=httpx.MockTransport(handler),
        allowed_subscription_hosts={"connect.example.test"},
    )
    return RemnawaveTest(**(args | overrides))


def user(**values):
    return {
        "uuid": UUID,
        "shortUuid": BINDING["short_uuid"],
        "username": BINDING["username"],
        "expireAt": TARGET["expires_at"],
        "hwidDeviceLimit": 6,
        "activeInternalSquads": [{"uuid": SQUAD}],
        "status": "ACTIVE",
        "subscriptionUrl": "https://connect.example.test/subscription/synthetic_short",
    } | values


def test_already_absent_device_is_not_deleted_or_counted_as_new_unlink():
    calls = []

    def handler(request):
        calls.append(request.method)
        return httpx.Response(
            200, json={"response": {"devices": []} if "hwid" in request.url.path else user()}
        )

    assert panel(handler).revoke(BINDING, "synthetic_hwid") is False
    assert "POST" not in calls


def test_uncertain_success_reconciles_without_repeating_delete():
    state = {"present": True, "fail_read": False, "deletes": 0}

    def handler(request):
        if request.method == "POST":
            assert json.loads(request.content)["hwid"] == "synthetic_hwid"
            state.update(present=False, fail_read=True, deletes=state["deletes"] + 1)
            return httpx.Response(200, json={"response": {}})
        if "hwid" in request.url.path:
            if state["fail_read"]:
                state["fail_read"] = False
                raise httpx.ReadTimeout("synthetic transport")
            return httpx.Response(
                200,
                json={
                    "response": {
                        "devices": [{"hwid": "synthetic_hwid"}] if state["present"] else []
                    }
                },
            )
        return httpx.Response(200, json={"response": user()})

    provider = panel(handler)
    with pytest.raises(PanelUnavailable):
        provider.revoke(BINDING, "synthetic_hwid")
    assert provider.revoke(BINDING, "synthetic_hwid", uncertain=True) is True
    assert state["deletes"] == 1
