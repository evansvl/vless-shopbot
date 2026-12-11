"""Verify durable owner-approved free entitlements before creating a remote identity."""

from datetime import datetime, timedelta

from .db import Segment, Setting


def same_instant(stored, moment):
    """True when the stored ISO string names the same instant as the aware `moment`.

    Comparing strings fails on a session time zone other than UTC: the database returns the
    same instant as `+04:00`. A missing, unparsable or naive value is False (fail closed)."""
    if not isinstance(stored, str) or not isinstance(moment, datetime) or moment.tzinfo is None:
        return False
    try:
        parsed = datetime.fromisoformat(stored.replace("Z", "+00:00"))
    except ValueError:
        return False
    return parsed.tzinfo is not None and parsed == moment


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
        and same_instant(result.get("expires_at"), segment.ends_at)
        and type(request.get("days")) is int
        and segment.ends_at - segment.starts_at == timedelta(days=request["days"])
    )
