"""Runtime database of hl-api (SQLite, WAL)."""

from datetime import UTC, date, datetime
from enum import StrEnum
from importlib.resources import files
from pathlib import Path
from typing import Any

from alembic import command
from alembic.config import Config
from sqlalchemy import (
    JSON,
    BigInteger,
    Boolean,
    CheckConstraint,
    DateTime,
    Dialect,
    Engine,
    ForeignKey,
    Index,
    String,
    Text,
    TypeDecorator,
    UniqueConstraint,
    create_engine,
    event,
    false,
    text,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship


def now() -> datetime:
    return datetime.now(UTC)


class PersonStatus(StrEnum):
    PENDING = "pending"
    ACTIVE = "active"
    DISABLED = "disabled"


class Source(StrEnum):
    SELF = "self"
    CONFIG = "config"
    LEGACY = "legacy"
    ADMIN = "admin"


class ClientKind(StrEnum):
    CURRENT = "current"
    LEGACY = "legacy"


class UtcDateTime(TypeDecorator[datetime]):
    """Stored as naive UTC, always handed out timezone-aware."""

    impl = DateTime
    cache_ok = True

    def process_bind_param(self, value: datetime | None, dialect: Dialect) -> datetime | None:
        if value is None:
            return None
        if value.tzinfo is None:
            raise TypeError("timezone is required")
        return value.astimezone(UTC).replace(tzinfo=None)

    def process_result_value(self, value: Any | None, dialect: Dialect) -> datetime | None:
        return None if value is None else value.replace(tzinfo=UTC)


class Base(DeclarativeBase):
    pass


class Person(Base):
    __tablename__ = "person"

    id: Mapped[int] = mapped_column(primary_key=True)
    telegram_id: Mapped[int | None] = mapped_column(BigInteger, unique=True)
    username: Mapped[str | None] = mapped_column(String(64), index=True)
    display_name: Mapped[str] = mapped_column(String(200), default="")
    source: Mapped[str] = mapped_column(String(16))
    status: Mapped[str] = mapped_column(String(16))
    # Who granted access and until when. Unused limits today; a payment source can
    # fill them later without a schema change.
    access_source: Mapped[str | None] = mapped_column(String(16))
    access_until: Mapped[datetime | None] = mapped_column(UtcDateTime)
    created_at: Mapped[datetime] = mapped_column(UtcDateTime, default=now)
    # Set when Telegram says the person blocked the public bot.
    bot_blocked_at: Mapped[datetime | None] = mapped_column(UtcDateTime)
    ad_block: Mapped[bool] = mapped_column(Boolean, default=False, server_default=false())
    ad_block_changed_at: Mapped[datetime | None] = mapped_column(UtcDateTime)

    clients: Mapped[list["Client"]] = relationship(back_populates="person")
    subscription: Mapped["Subscription | None"] = relationship(back_populates="person")


class Client(Base):
    """One entry in the VPN server's client list."""

    __tablename__ = "client"
    __table_args__ = (
        Index(
            "uq_client_current_person",
            "person_id",
            unique=True,
            sqlite_where=text("kind = 'current'"),
        ),
        CheckConstraint("kind IN ('current', 'legacy')", name="ck_client_kind"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    person_id: Mapped[int | None] = mapped_column(ForeignKey("person.id"), index=True)
    uuid: Mapped[str] = mapped_column(String(128))
    email: Mapped[str] = mapped_column(String(128), unique=True)
    kind: Mapped[str] = mapped_column(String(16))
    enabled: Mapped[bool] = mapped_column(default=True)
    created_at: Mapped[datetime] = mapped_column(UtcDateTime, default=now)
    # Last counters seen on the server, to turn totals into daily differences.
    seen_up: Mapped[int] = mapped_column(BigInteger, default=0)
    seen_down: Mapped[int] = mapped_column(BigInteger, default=0)

    person: Mapped[Person | None] = relationship(back_populates="clients")


class Subscription(Base):
    __tablename__ = "subscription"

    person_id: Mapped[int] = mapped_column(ForeignKey("person.id"), primary_key=True)
    token: Mapped[str] = mapped_column(String(64), unique=True)
    created_at: Mapped[datetime] = mapped_column(UtcDateTime, default=now)
    rotated_at: Mapped[datetime | None] = mapped_column(UtcDateTime)
    last_fetch_at: Mapped[datetime | None] = mapped_column(UtcDateTime)
    last_client_app: Mapped[str | None] = mapped_column(String(200))

    person: Mapped[Person] = relationship(back_populates="subscription")


class Device(Base):
    __tablename__ = "device"
    __table_args__ = (UniqueConstraint("person_id", "hwid_hash"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    person_id: Mapped[int] = mapped_column(ForeignKey("subscription.person_id"))
    hwid_hash: Mapped[str] = mapped_column(String(64))
    first_seen: Mapped[datetime] = mapped_column(UtcDateTime, default=now)
    last_seen: Mapped[datetime] = mapped_column(UtcDateTime, default=now)


class Traffic(Base):
    """Bytes per client and UTC day."""

    __tablename__ = "traffic"

    client_id: Mapped[int] = mapped_column(ForeignKey("client.id"), primary_key=True)
    day: Mapped[date] = mapped_column(primary_key=True, index=True)
    up_bytes: Mapped[int] = mapped_column(BigInteger, default=0)
    down_bytes: Mapped[int] = mapped_column(BigInteger, default=0)


class Event(Base):
    """Audit log. Never holds links, tokens or UUIDs."""

    __tablename__ = "event"

    id: Mapped[int] = mapped_column(primary_key=True)
    ts: Mapped[datetime] = mapped_column(UtcDateTime, default=now, index=True)
    actor: Mapped[str] = mapped_column(String(64))
    action: Mapped[str] = mapped_column(String(64))
    subject: Mapped[str] = mapped_column(String(64))
    detail: Mapped[str] = mapped_column(String(400), default="")


class OutboxState(StrEnum):
    PENDING = "pending"
    SENT = "sent"
    FAILED = "failed"


class OutboxMessage(Base):
    """One message for one chat, waiting for a bot to deliver it."""

    __tablename__ = "outbox"

    id: Mapped[int] = mapped_column(primary_key=True)
    bot: Mapped[str] = mapped_column(String(16))
    recipient: Mapped[int] = mapped_column(BigInteger)
    kind: Mapped[str] = mapped_column(String(32))
    data: Mapped[dict[str, Any]] = mapped_column(JSON)
    state: Mapped[str] = mapped_column(String(16), default=OutboxState.PENDING, index=True)
    attempts: Mapped[int] = mapped_column(default=0)
    created_at: Mapped[datetime] = mapped_column(UtcDateTime, default=now)
    not_before: Mapped[datetime] = mapped_column(UtcDateTime, default=now)
    # After this moment the message is pointless and counts as failed.
    expires_at: Mapped[datetime | None] = mapped_column(UtcDateTime)
    finished_at: Mapped[datetime | None] = mapped_column(UtcDateTime)
    error: Mapped[str] = mapped_column(String(200), default="")
    broadcast_id: Mapped[int | None] = mapped_column(ForeignKey("broadcast.id"), index=True)


class ScheduleRun(Base):
    """The unique key makes a scheduled message go out once per due time."""

    __tablename__ = "schedule_run"
    __table_args__ = (UniqueConstraint("schedule", "due_at"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    schedule: Mapped[str] = mapped_column(String(63))
    due_at: Mapped[datetime] = mapped_column(UtcDateTime)
    message_id: Mapped[int] = mapped_column(ForeignKey("outbox.id"))


class Broadcast(Base):
    __tablename__ = "broadcast"

    id: Mapped[int] = mapped_column(primary_key=True)
    text: Mapped[str] = mapped_column(Text)
    actor: Mapped[str] = mapped_column(String(64))
    audience: Mapped[str | None] = mapped_column(String(16))  # None: still a draft
    created_at: Mapped[datetime] = mapped_column(UtcDateTime, default=now)


class AgentReport(Base):
    """A single row: when the agent was last here."""

    __tablename__ = "agent_report"

    id: Mapped[int] = mapped_column(primary_key=True)
    seen_at: Mapped[datetime] = mapped_column(UtcDateTime)
    applied: Mapped[str | None] = mapped_column(String(64))
    version: Mapped[str] = mapped_column(String(32))


class Alert(Base):
    """A problem that lasts. The row goes away with the problem."""

    __tablename__ = "alert"
    # IDs are never used twice, so an old button can't mute a new alert.
    __table_args__ = {"sqlite_autoincrement": True}  # noqa: RUF012

    id: Mapped[int] = mapped_column(primary_key=True)
    key: Mapped[str] = mapped_column(String(100), unique=True)
    text: Mapped[str] = mapped_column(Text)
    since: Mapped[datetime] = mapped_column(UtcDateTime)
    told_at: Mapped[datetime] = mapped_column(UtcDateTime)
    muted: Mapped[bool] = mapped_column(default=False)
    muted_until: Mapped[datetime | None] = mapped_column(UtcDateTime)


class Approval(Base):
    """A merged change that waits for an admin. Closed when it is applied or replaced."""

    __tablename__ = "approval"

    id: Mapped[int] = mapped_column(primary_key=True)
    commit: Mapped[str] = mapped_column(String(64))
    plan: Mapped[str] = mapped_column(String(64))
    names: Mapped[str] = mapped_column(String(200))
    text: Mapped[str] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(UtcDateTime)
    approved_at: Mapped[datetime | None] = mapped_column(UtcDateTime)
    closed_at: Mapped[datetime | None] = mapped_column(UtcDateTime)


class Meta(Base):
    __tablename__ = "meta"

    key: Mapped[str] = mapped_column(String(64), primary_key=True)
    value: Mapped[str] = mapped_column(String(400))


def _pragmas(connection: Any, _record: object) -> None:
    cursor = connection.cursor()
    for pragma in ("journal_mode=WAL", "foreign_keys=ON", "busy_timeout=5000"):
        cursor.execute(f"PRAGMA {pragma}")
    cursor.close()


def make_engine(path: Path) -> Engine:
    engine = create_engine(f"sqlite:///{path}")
    event.listen(engine, "connect", _pragmas)
    return engine


def migrate(engine: Engine) -> None:
    config = Config()
    config.set_main_option("script_location", str(files("hlctl.api") / "migrations"))
    with engine.begin() as connection:
        config.attributes["connection"] = connection
        command.upgrade(config, "head")
