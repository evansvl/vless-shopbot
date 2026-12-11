from typing import Literal

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, HttpUrl


class RemoteUser(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    id: int = Field(gt=0)
    username: str
    telegram_id: int | None = Field(default=None, alias="telegramId")
    short_uuid: str = Field(alias="shortUuid")
    status: Literal["ACTIVE", "DISABLED", "LIMITED", "EXPIRED"]
    expire_at: AwareDatetime = Field(alias="expireAt")
    subscription_url: HttpUrl = Field(alias="subscriptionUrl")


class UserAccess(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    expire_at: AwareDatetime = Field(alias="expireAt")
    traffic_limit_bytes: int = Field(default=0, alias="trafficLimitBytes", ge=0)
    hwid_device_limit: int = Field(default=0, alias="hwidDeviceLimit", ge=0)
    active_internal_squads: list[str] = Field(alias="activeInternalSquads")
    status: Literal["ACTIVE", "DISABLED"] = "ACTIVE"
