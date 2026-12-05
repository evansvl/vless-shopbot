"""Events the money rules do not process automatically (spec 4.13, 4.14)."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal


@dataclass(frozen=True)
class ManualReview:
    """A provider event the rules do not process automatically; nothing is written.

    The caller puts it into the operations queue for the owner (plan 3.5). A dispute event whose
    id already has a recorded `<id>:won` may be a late replay of the first webhook or a genuine
    reopen; nothing tells them apart, so neither the balance nor the referral journals change.
    """

    payment_id: str
    ref: str
    reason: Literal["dispute_after_win"]
