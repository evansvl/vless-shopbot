"""Verify durable owner-approved free entitlements before creating a remote identity."""

from datetime import timedelta

from .db import Segment, Setting


def verified_owner_gift_in(session, job, sub, scope_id):
    payload = job.payload
    marker = session.get(Setting, payload.get("owner_grant_marker"))
    segment = session.get(Segment, payload.get("owner_segment_id"))
    request = marker.value.get("request", {}) if marker else {}
    result = marker.value.get("result", {}) if marker else {}
    return bool(
        marker
        and segment
        and job.kind == "provision"
        and job.key == "owner-grant:" + marker.key
        and payload.get("scope_id") == scope_id
        and payload.get("environment") == "live"
        and sub.environment == "live"
        and job.account_id == sub.account_id
        and request.get("kind") == "grant"
        and request.get("target") == str(sub.account_id)
        and segment.subscription_id == sub.id
        and segment.product_id == request.get("product_id")
        and segment.kind == "owner_gift"
        and segment.order_id is None
        and segment.paid_value == 0
        and result.get("subscription_id") == sub.id
        and result.get("expires_at") == segment.ends_at.isoformat()
        and type(request.get("days")) is int
        and segment.ends_at - segment.starts_at == timedelta(days=request["days"])
    )
