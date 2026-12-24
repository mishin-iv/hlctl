"""Everything that must reach Telegram waits here until a bot confirms it was sent.

Texts are not stored: a message is a kind plus data, and the bot renders it. That also
keeps subscription links out of this table."""

import logging
from collections.abc import Sequence
from datetime import datetime, timedelta
from typing import Any

from cronsim import CronSim
from pydantic import BaseModel, ConfigDict
from sqlalchemy import Engine, delete, func, select, update
from sqlalchemy.orm import Session

from hlctl.api.db import (
    Broadcast,
    OutboxMessage,
    OutboxState,
    Person,
    ScheduleRun,
    now,
)
from hlctl.errors import ConflictError, NotFoundError
from hlctl.telegram.views import (
    Audience,
    BotName,
    BroadcastView,
    Delivery,
    Message,
    ScheduleView,
    TelegramStatus,
)
from hlctl.vpn.groups import migration_groups

RETRY_FOR = timedelta(days=1)
KEEP = timedelta(days=30)
# A scheduled message that is late by more than this is not sent any more.
SCHEDULE_GRACE = timedelta(hours=1)
log = logging.getLogger("hlctl.telegram")


class ScheduleSettings(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    name: str
    cron: str
    bot: BotName
    recipient: int
    text: str


def put(
    db: Session,
    bot: BotName,
    recipient: int,
    kind: str,
    data: dict[str, Any] | None = None,
    *,
    expires_at: datetime | None = None,
    broadcast_id: int | None = None,
) -> OutboxMessage:
    """Queue a message inside the caller's transaction."""
    moment = now()
    message = OutboxMessage(
        created_at=moment,
        not_before=moment,
        bot=bot,
        recipient=recipient,
        kind=kind,
        data=data or {},
        expires_at=expires_at,
        broadcast_id=broadcast_id,
    )
    db.add(message)
    return message


def last_due(cron: str, at: datetime) -> datetime | None:
    """The latest time at or before `at` that matches the expression."""
    return next(CronSim(cron, at + timedelta(seconds=1), reverse=True), None)


class Outbox:
    def __init__(
        self,
        engine: Engine,
        admins: Sequence[int] = (),
        schedules: Sequence[ScheduleSettings] = (),
    ) -> None:
        self._engine = engine
        self._admins = admins
        self._schedules = schedules

    # Delivery

    def pending(self, bot: BotName, limit: int) -> list[Message]:
        with Session(self._engine) as db:
            rows = db.scalars(
                select(OutboxMessage)
                .where(
                    OutboxMessage.bot == bot,
                    OutboxMessage.state == OutboxState.PENDING,
                    OutboxMessage.not_before <= now(),
                    (OutboxMessage.expires_at.is_(None)) | (OutboxMessage.expires_at > now()),
                )
                .order_by(OutboxMessage.id)
                .limit(limit)
            )
            return [Message(id=m.id, recipient=m.recipient, kind=m.kind, data=m.data) for m in rows]

    def report(self, bot: BotName, message_id: int, delivery: Delivery) -> None:
        with Session(self._engine) as db, db.begin():
            message = db.get(OutboxMessage, message_id)
            if message is None or message.bot != bot:
                raise NotFoundError(f"no message {message_id}")
            if message.state != OutboxState.PENDING:
                return  # the bot repeats a report whose answer got lost
            message.attempts += 1
            message.error = delivery.error
            if delivery.result == "sent":
                self._finish(message, OutboxState.SENT)
            elif delivery.result == "retry" and now() - message.created_at < RETRY_FOR:
                backoff = min(5 * 2 ** min(message.attempts, 10), 600)
                message.not_before = now() + timedelta(seconds=max(backoff, delivery.retry_after))
            else:
                if delivery.result == "blocked" and bot == "public":
                    db.execute(
                        update(Person)
                        .where(Person.telegram_id == message.recipient)
                        .values(bot_blocked_at=now())
                    )
                self._fail(db, message)

    def tick(self) -> None:
        """Queue scheduled messages that are due, give up on expired ones and forget
        old ones. Runs a few times a minute; repeating it changes nothing."""
        with Session(self._engine) as db, db.begin():
            for schedule in self._schedules:
                self._queue_due(db, schedule)
            for message in db.scalars(
                select(OutboxMessage).where(
                    OutboxMessage.state == OutboxState.PENDING, OutboxMessage.expires_at <= now()
                )
            ):
                message.error = message.error or "not delivered in time"
                self._fail(db, message)
            old = select(OutboxMessage.id).where(OutboxMessage.finished_at < now() - KEEP)
            db.execute(delete(ScheduleRun).where(ScheduleRun.message_id.in_(old)))
            db.execute(delete(OutboxMessage).where(OutboxMessage.finished_at < now() - KEEP))

    def _queue_due(self, db: Session, schedule: ScheduleSettings) -> None:
        due = last_due(schedule.cron, now())
        if due is None or now() - due > SCHEDULE_GRACE:
            return
        if db.scalar(
            select(ScheduleRun.id).where(
                ScheduleRun.schedule == schedule.name, ScheduleRun.due_at == due
            )
        ):
            return
        message = put(
            db,
            schedule.bot,
            schedule.recipient,
            "text",
            {"key": schedule.text, "schedule": schedule.name},
            expires_at=due + SCHEDULE_GRACE,
        )
        db.flush()
        db.add(ScheduleRun(schedule=schedule.name, due_at=due, message_id=message.id))

    @staticmethod
    def _finish(message: OutboxMessage, state: OutboxState) -> None:
        message.state = state
        message.finished_at = now()

    def _fail(self, db: Session, message: OutboxMessage) -> None:
        self._finish(message, OutboxState.FAILED)
        log.warning("message %s (%s) failed: %s", message.id, message.kind, message.error)
        if "schedule" in message.data:
            for admin in self._admins:
                put(
                    db,
                    "admin",
                    admin,
                    "schedule-failed",
                    {"schedule": message.data["schedule"], "error": message.error},
                )

    # Status and broadcasts

    def status(self) -> TelegramStatus:
        with Session(self._engine) as db:
            schedules: list[ScheduleView] = []
            for schedule in self._schedules:
                last = db.execute(
                    select(ScheduleRun.due_at, OutboxMessage.state)
                    .join(OutboxMessage, OutboxMessage.id == ScheduleRun.message_id)
                    .where(ScheduleRun.schedule == schedule.name)
                    .order_by(ScheduleRun.due_at.desc())
                    .limit(1)
                ).first()
                view = ScheduleView(name=schedule.name, cron=schedule.cron)
                if last is not None:
                    view.last_due, view.last_state = last
                schedules.append(view)
            return TelegramStatus(
                schedules=schedules,
                waiting=self._count(db, OutboxMessage.state == OutboxState.PENDING),
                failed_last_day=self._count(
                    db,
                    OutboxMessage.state == OutboxState.FAILED,
                    OutboxMessage.finished_at > now() - timedelta(days=1),
                ),
            )

    def draft(self, text: str, actor: str) -> BroadcastView:
        with Session(self._engine) as db, db.begin():
            broadcast = Broadcast(text=text, actor=actor)
            db.add(broadcast)
            db.flush()
            return self._broadcast(db, broadcast)

    def broadcast(self, broadcast_id: int) -> BroadcastView:
        with Session(self._engine) as db:
            return self._broadcast(db, self._get(db, broadcast_id))

    def send(self, broadcast_id: int, audience: Audience) -> BroadcastView:
        with Session(self._engine) as db, db.begin():
            broadcast = self._get(db, broadcast_id)
            # The condition makes a double tap on Send harmless.
            claimed = db.scalar(
                update(Broadcast)
                .where(Broadcast.id == broadcast_id, Broadcast.audience.is_(None))
                .values(audience=audience)
                .returning(Broadcast.id)
            )
            if claimed is None:
                raise ConflictError("this broadcast was sent already")
            for recipient in self._reachable(db)[audience]:
                put(
                    db,
                    "public",
                    recipient,
                    "broadcast",
                    {"text": broadcast.text},
                    broadcast_id=broadcast_id,
                )
            db.flush()
            db.refresh(broadcast)
            return self._broadcast(db, broadcast)

    @staticmethod
    def _get(db: Session, broadcast_id: int) -> Broadcast:
        broadcast = db.get(Broadcast, broadcast_id)
        if broadcast is None:
            raise NotFoundError(f"no broadcast {broadcast_id}")
        return broadcast

    @staticmethod
    def _reachable(db: Session) -> dict[Audience, list[int]]:
        found: dict[Audience, list[int]] = {"all": [], "legacy_active": [], "migrated": []}
        for person, group in migration_groups(db):
            if person.telegram_id is None or person.bot_blocked_at is not None:
                continue
            found["all"].append(person.telegram_id)
            if group != "idle":
                found[group].append(person.telegram_id)
        return found

    def _broadcast(self, db: Session, broadcast: Broadcast) -> BroadcastView:
        def count(state: OutboxState) -> int:
            return self._count(
                db, OutboxMessage.broadcast_id == broadcast.id, OutboxMessage.state == state
            )

        return BroadcastView.model_validate(
            {
                "id": broadcast.id,
                "text": broadcast.text,
                "audience": broadcast.audience,
                "reachable": {k: len(v) for k, v in self._reachable(db).items()},
                "queued": count(OutboxState.PENDING),
                "sent": count(OutboxState.SENT),
                "failed": count(OutboxState.FAILED),
            }
        )

    @staticmethod
    def _count(db: Session, *where: Any) -> int:
        return db.scalar(select(func.count()).select_from(OutboxMessage).where(*where)) or 0
