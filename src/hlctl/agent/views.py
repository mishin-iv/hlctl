"""What the agent and hl-api tell each other. No database imports."""

from datetime import datetime
from typing import Literal

from pydantic import BaseModel, Field


class Problem(BaseModel):
    """Something is wrong right now. The key stays the same while it lasts."""

    key: str = Field(min_length=1, max_length=100)
    text: str = Field(min_length=1, max_length=1000)


class Waiting(BaseModel):
    """A merged change that needs a yes, and what exactly the yes is for."""

    commit: str = Field(max_length=64)
    plan: str = Field(max_length=64)
    names: str = Field(max_length=200)
    text: str


class ServiceView(BaseModel):
    """A container or a systemd service."""

    id: str
    name: str
    up: bool
    state: str
    since: datetime | None = None
    memory: int | None = None
    cpu: float | None = None  # seconds of processor time since it started
    restarts: int = 0
    note: str = ""


class DiskView(BaseModel):
    mount: str
    used: int
    total: int


class HostView(BaseModel):
    name: str
    memory_total: int
    memory_free: int
    temperature: float | None = None
    booted: datetime | None = None
    disks: list[DiskView] = []


class Report(BaseModel):
    """Everything at once, so a lost report is repaired by the next one."""

    applied: str | None = None
    version: str
    waiting: Waiting | None = None
    problems: list[Problem] = Field(max_length=200)
    services: list[ServiceView] = Field(default=[], max_length=200)
    host: HostView | None = None


class ReportAnswer(BaseModel):
    approved: bool = False


class ApplyResult(BaseModel):
    """The outcome of one commit, or a new home address. Sent again until hl-api has it."""

    topic: Literal["commit", "address"] = "commit"
    commit: str = Field(max_length=64)  # or the address
    ok: bool
    text: str = Field(max_length=2000)


class ApprovalView(BaseModel):
    id: int
    commit: str
    names: str
    text: str
    state: Literal["waiting", "approved", "gone"]


class AlertView(BaseModel):
    id: int
    text: str
    since: datetime
    muted: bool


class Mute(BaseModel):
    # None: until the problem is gone.
    hours: int | None = Field(default=None, ge=1, le=168)


class ServerStatus(BaseModel):
    seen_at: datetime | None = None
    applied: str | None = None
    version: str | None = None
    approval: ApprovalView | None = None
    alerts: list[AlertView] = []
