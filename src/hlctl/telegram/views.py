"""Requests and answers of the Telegram part of hl-api. No database imports."""

from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, Field

BotName = Literal["public", "admin"]
Audience = Literal["all", "legacy_active", "migrated"]
# blocked: the person can't be reached at all. failed: Telegram refuses this message.
Result = Literal["sent", "retry", "blocked", "failed"]

# Telegram allows 4096 characters after parsing; formatting tags come on top.
MAX_BROADCAST = 8000


class Message(BaseModel):
    id: int
    recipient: int
    kind: str
    data: dict[str, Any]


class Delivery(BaseModel):
    result: Result
    error: str = Field(default="", max_length=200)
    retry_after: int = Field(default=0, ge=0, le=86400)


class NewBroadcast(BaseModel):
    text: str = Field(min_length=1, max_length=MAX_BROADCAST)


class SendBroadcast(BaseModel):
    audience: Audience


class BroadcastView(BaseModel):
    id: int
    text: str
    audience: Audience | None
    reachable: dict[Audience, int]
    queued: int
    sent: int
    failed: int


class ScheduleView(BaseModel):
    name: str
    cron: str
    last_due: datetime | None = None
    last_state: str | None = None


class TelegramStatus(BaseModel):
    schedules: list[ScheduleView]
    waiting: int
    failed_last_day: int
