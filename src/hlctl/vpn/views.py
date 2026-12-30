"""Answers of the VPN part of hl-api. No database imports, so bots can use them too."""

from datetime import datetime

from pydantic import BaseModel


class Usage(BaseModel):
    up: int = 0
    down: int = 0


class PersonView(BaseModel):
    id: int
    telegram_id: int | None
    username: str | None
    display_name: str
    source: str
    status: str
    access_source: str | None
    created_at: datetime
    has_subscription: bool
    has_legacy_key: bool
    month: Usage
    last_fetch_at: datetime | None
    last_client_app: str | None
    devices: int
    # None: this server doesn't offer it.
    ad_block: bool | None = None
    # There was traffic in the last minutes.
    online: bool = False


class AccessView(BaseModel):
    """Answer to a person asking for their own access."""

    status: str
    url: str | None = None
    migrating: bool = False
    created: bool = False


class MigrationView(BaseModel):
    migrated: list[str]
    legacy_active: list[str]
    idle: list[str]
    unowned_legacy: dict[str, Usage]


class ImportView(BaseModel):
    imported: int
    known: int
    unowned: list[str]


class DayUsage(BaseModel):
    day: str
    up: int
    down: int


class EventView(BaseModel):
    ts: datetime
    action: str
    # A name, or the commit of a change.
    subject: str
