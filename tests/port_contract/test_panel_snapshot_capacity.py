"""Panel snapshots of both contracts keep squad and device-capacity facts without guesses (ported from shipap tests/contract/test_panel_snapshot_capacity.py at cbcea3b).

All HTTP goes through a synthetic httpx.MockTransport. Adapted: `from test_panel_28_compatibility`
and `from test_panel_v3` became relative imports.
"""

import httpx
import pytest

from vless_shopbot_infrastructure.panel import PanelReview

from .test_panel_28_compatibility import fixture_panel
from .test_panel_v3 import BINDING, TG, provider, user


def _v3_panel(**user_overrides):
    return provider(
        lambda request: httpx.Response(
            200,
            json={
                "response": {"devices": [], "total": 0}
                if "/hwid/" in request.url.path
                else user(**user_overrides)
            },
        ),
        BINDING | {"user_id": "123"},
    )


@pytest.mark.parametrize("contract", ["2.8_uuid", "3.4_id"])
@pytest.mark.parametrize("squads", [[], [{"uuid": "20000000-0000-4000-8000-000000000001"}]])
def test_snapshot_exposes_validated_squad_uuids(contract, squads):
    if contract == "2.8_uuid":
        panel, binding, state = fixture_panel()
        state["user"]["activeInternalSquads"] = squads
    else:
        panel, binding = _v3_panel(activeInternalSquads=squads)
    try:
        assert panel.snapshot(binding)["internal_squad_uuids"] == sorted(
            item["uuid"] for item in squads
        )
    finally:
        panel.client.close()


@pytest.mark.parametrize("contract", ["2.8_uuid", "3.4_id"])
@pytest.mark.parametrize("squads", [None, [123], [{"uuid": 123}], [{"uuid": "not-a-uuid"}]])
def test_snapshot_rejects_invalid_squad_types(contract, squads):
    if contract == "2.8_uuid":
        panel, binding, state = fixture_panel()
        state["user"]["activeInternalSquads"] = squads
    else:
        panel, binding = _v3_panel(activeInternalSquads=squads)
    try:
        with pytest.raises(PanelReview):
            panel.snapshot(binding)
    finally:
        panel.client.close()


@pytest.mark.parametrize("contract", ["2.8_uuid", "3.4_id"])
@pytest.mark.parametrize("limit", [12, 0, None])
def test_snapshot_exposes_exact_capacity_including_unlimited_and_unresolved_fallback(
    contract, limit
):
    if contract == "2.8_uuid":
        panel, binding, state = fixture_panel()
        state["user"]["hwidDeviceLimit"] = limit
    else:
        panel, binding = _v3_panel(hwidDeviceLimit=limit)
        panel.register_test_binding(
            binding, telegram_id=TG, connection_url=user()["subscriptionUrl"]
        )
    try:
        assert panel.snapshot(binding)["devices_limit"] == limit
    finally:
        panel.client.close()


@pytest.mark.parametrize("contract", ["2.8_uuid", "3.4_id"])
@pytest.mark.parametrize("limit", [True, -1, "12", 1.5])
def test_snapshot_rejects_unverified_capacity_before_it_can_determine_a_price(contract, limit):
    if contract == "2.8_uuid":
        panel, binding, state = fixture_panel()
        state["user"]["hwidDeviceLimit"] = limit
    else:
        panel, binding = _v3_panel(hwidDeviceLimit=limit)
    try:
        with pytest.raises(PanelReview):
            panel.snapshot(binding)
    finally:
        panel.client.close()
