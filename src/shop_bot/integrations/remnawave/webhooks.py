"""Official raw-payload HMAC and v3 device-event projection. See docs/ai/NOTIFICATIONS.md."""

import hashlib
import hmac
import json
from datetime import datetime
from typing import Literal

from pydantic import BaseModel, Field, StrictInt


class WebhookRejected(ValueError):
    pass


class UserIdentity(BaseModel):
    id: StrictInt = Field(gt=0)


class Device(BaseModel):
    hwid: str = Field(min_length=1, max_length=512)
    userId: StrictInt = Field(gt=0)


class DeviceData(BaseModel):
    user: UserIdentity
    hwidUserDevice: Device


class DeviceEvent(BaseModel):
    scope: Literal["user_hwid_devices"]
    event: Literal["user_hwid_devices.added", "user_hwid_devices.deleted"]
    timestamp: str = Field(max_length=64)
    data: DeviceData


def verify(raw, signature, secret):
    if not secret or not isinstance(signature, str) or len(signature) != 64:
        raise WebhookRejected("Webhook authentication failed")
    expected = hmac.new(secret.encode(), raw, hashlib.sha256).hexdigest()
    if not hmac.compare_digest(expected.encode(), signature.encode()):
        raise WebhookRejected("Webhook authentication failed")
    payload = json.loads(raw)
    if not isinstance(payload, dict):
        raise ValueError("Invalid payload")
    if payload.get("scope") != "user_hwid_devices":
        return None
    event = DeviceEvent.model_validate(payload)
    timestamp = datetime.fromisoformat(event.timestamp.replace("Z", "+00:00"))
    if timestamp.tzinfo is None or event.data.user.id != event.data.hwidUserDevice.userId:
        raise ValueError("Invalid event identity or timestamp")
    return event
