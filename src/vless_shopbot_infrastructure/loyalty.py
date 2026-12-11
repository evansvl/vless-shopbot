"""Local loyalty calculation from historical paid service, without recurring gateway calls."""

from datetime import datetime, timedelta
from decimal import Decimal as D

from sqlalchemy import select

from .commerce import iso
from .db import Agreement, Segment, now


def subscription_loyalty(commerce, sid):
    with commerce.db.transaction() as s:
        ag = s.scalar(
            select(Agreement)
            .where(Agreement.subscription_id == sid)
            .order_by((Agreement.state == "stopped").asc(), Agreement.created_at.desc())
            .limit(1)
        )
        start = ag.consent.get("continuous_paid_since") if ag else None
        if not start:
            return {"percent": "0", "next_milestone_at": None, "applied_to_external_amount": False}
        first = datetime.fromisoformat(start)
        cursor = first
        moment = now()
        segments = list(
            s.scalars(
                select(Segment)
                .where(Segment.subscription_id == sid, Segment.kind == "paid", Segment.ends_at > first)
                .order_by(Segment.starts_at)
            )
        )
        for segment in segments:
            if segment.starts_at > moment:
                break
            if segment.starts_at > cursor:
                first = segment.starts_at
            cursor = max(cursor, segment.ends_at)
        if cursor < moment:
            return {"percent": "0", "next_milestone_at": None, "applied_to_external_amount": False}
        elapsed = max(0, (moment - first).total_seconds())
        policy = commerce._setting(s, "discounts", {})
        period_days = policy.get("loyalty_period_days")
        configured = policy.get("loyalty_milestones")
        if not period_days or configured is None:
            return {
                "percent": "0",
                "next_milestone_at": None,
                "applied_to_external_amount": False,
                "policy_configured": False,
            }
        milestones = sorted((x["elapsed_periods"] * period_days, x["percent"]) for x in configured)
        percent = "0"
        next_date = None
        for days, value in milestones:
            if elapsed >= days * 86400:
                percent = value
            elif next_date is None:
                next_date = iso(first + timedelta(days=days))
        return {
            "percent": percent,
            "policy_configured": True,
            "period_days": period_days,
            "period_definition": "fixed_elapsed_paid_days",
            "elapsed_paid_days": str(D(str(elapsed)) / D(86400)),
            "next_milestone_at": next_date,
            "applied_to_external_amount": False,
            "supported_path": "manual_renewal_after_verified_stop",
        }
