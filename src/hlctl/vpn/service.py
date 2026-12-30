"""People, their VPN clients and their subscriptions."""

import logging
import secrets
import string
from collections.abc import Generator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from threading import RLock
from uuid import uuid4

from sqlalchemy import Engine, delete, func, or_, select
from sqlalchemy.dialects.sqlite import insert
from sqlalchemy.orm import Session

from hlctl.api.db import (
    Client,
    ClientKind,
    Device,
    Event,
    Person,
    PersonStatus,
    Source,
    Subscription,
    Traffic,
    now,
)
from hlctl.errors import BackendError, ConflictError, NotFoundError
from hlctl.telegram import outbox
from hlctl.vpn import xray_api
from hlctl.vpn.backend import BackendClient, VpnBackend
from hlctl.vpn.groups import ACTIVE_WINDOW, migration_groups
from hlctl.vpn.views import (
    AccessView,
    DayUsage,
    EventView,
    ImportView,
    MigrationView,
    PersonView,
    Usage,
)
from hlctl.vpn.xray import LEGACY

_TAG_ALPHABET = string.ascii_lowercase + string.digits
# The old bot stored every user without a Telegram username under this name.
SHARED_LEGACY_NAME = "none"
# Names of clients made by hlctl. Telegram usernames can't contain a hyphen.
OWN_PREFIX = "p-"
PANEL = "3x-ui"  # the server behind the panel, under the name of its container
log = logging.getLogger("hlctl.vpn")


# A phone that lies idle still sends something every minute or two.
ONLINE = timedelta(minutes=3)


@dataclass(frozen=True)
class Feed:
    """What the public endpoint needs to answer one fetch."""

    uuid: str | None
    month: Usage
    ad_block: bool = False
    ad_block_changed_at: datetime | None = None


def _clean_username(value: str | None) -> str | None:
    value = (value or "").strip().lstrip("@")
    return value or None


def label(person: Person) -> str:
    if person.username:
        return "@" + person.username
    return person.display_name or f"person {person.id}"


def _unique_label(person: Person) -> str:
    """Two people may have the same name, but never the same user name."""
    return label(person) if person.username else f"{label(person)} ({person.id})"


class VpnService:
    """All changes run under one lock: hl-api is a single process, and a change
    touches both the VPN server and the database."""

    def __init__(
        self,
        engine: Engine,
        backend: VpnBackend | None,
        subscription_base: str,
        admins: Sequence[int] = (),
        servers: Mapping[str, xray_api.SyncedServer] | None = None,
        ad_blocking: bool = False,
        ad_blocking_default: bool = False,
        legacy: xray_api.SyncedServer | None = None,
    ) -> None:
        self._engine = engine
        self._admins = admins
        self._backend = backend
        # Everybody is on the legacy server: old keys, and new ones for apps that have not
        # refreshed their link. The others don't know the old keys.
        self._legacy = legacy
        self._servers = {**({LEGACY.name: legacy} if legacy else {}), **(servers or {})}
        self._ad_blocking = ad_blocking
        self._ad_blocking_default = ad_blocking_default
        # Last traffic by person. Xray can't say who is connected: it leaves out connections
        # from 127.0.0.1, and here all of them come from there.
        self._used: dict[int, datetime] = {}
        self._down: set[str] = set()
        # Traffic by client name that is not in the database yet.
        self._pending: dict[str, tuple[int, int]] = {}
        self._fresh: set[str] = set()  # names among them that were used since the last look
        # Since the start of this process, for the metrics.
        self._moved: dict[str, tuple[int, int]] = {}
        self._base = subscription_base.rstrip("/")
        self._lock = RLock()

    @contextmanager
    def _change(self) -> Generator[Session]:
        with self._lock:
            with Session(self._engine) as db, db.begin():
                yield db
            self.sync_servers()

    def sync_servers(self) -> None:
        """Bring the servers of hlctl in line with the database. A failure there
        must not fail the change itself: this runs again every few seconds."""
        if not self._servers:
            return
        with self._lock, Session(self._engine) as db:
            rows = db.execute(
                select(Client.email, Client.uuid, Client.kind)
                .outerjoin(Person)
                .where(
                    Client.enabled,
                    # A key without an owner is shared by people we don't know.
                    or_(Client.person_id.is_(None), Person.status == PersonStatus.ACTIVE),
                )
            ).all()
            everybody = {email: uuid for email, uuid, _ in rows}
            current = {email: uuid for email, uuid, kind in rows if kind == ClientKind.CURRENT}
            for name, server in self._servers.items():
                old = server is self._legacy
                try:
                    changes = xray_api.sync(
                        server, everybody if old else current, "" if old else OWN_PREFIX
                    )
                except BackendError as exc:
                    self._note(name, exc)
                    continue
                self._note(name, None)
                if changes:
                    log.info("%s: %d client changes", name, changes)

    def _note(self, name: str, error: BackendError | None) -> None:
        if error and name not in self._down:
            log.warning("%s: %s", name, error)
            self._down.add(name)
        elif not error and name in self._down:
            log.info("%s works again", name)
            self._down.remove(name)

    # People asking for themselves

    def request_access(self, telegram_id: int, username: str | None, name: str) -> AccessView:
        username = _clean_username(username)
        with self._change() as db:
            person = db.scalar(select(Person).where(Person.telegram_id == telegram_id))
            legacy = self._unclaimed_legacy(db, username)
            if person is None and legacy is not None:
                person = legacy
                person.telegram_id = telegram_id
                self._log(db, f"tg:{telegram_id}", "claim-legacy", person)
            elif person is None:
                person = Person(
                    telegram_id=telegram_id, source=Source.SELF, status=PersonStatus.PENDING
                )
                db.add(person)
                db.flush()
                self._log(db, f"tg:{telegram_id}", "request-access", person)
                for admin in self._admins:
                    outbox.put(db, "admin", admin, "access-request", {"person_id": person.id})
            elif legacy is not None and person.status != PersonStatus.DISABLED:
                self._merge(db, legacy, person)
            person.username = username
            person.display_name = name[:200]
            person.bot_blocked_at = None
            if person.status != PersonStatus.ACTIVE:
                return AccessView(status=person.status)
            created = self._ensure_access(db, person, f"tg:{telegram_id}")
            return self._access(person, created)

    def own_access(self, telegram_id: int) -> AccessView:
        """The current link, without asking for access or changing anything."""
        with Session(self._engine) as db:
            return self._access(self._by_telegram(db, telegram_id), created=False)

    def own_status(self, telegram_id: int) -> PersonView:
        with Session(self._engine) as db:
            return self._view(db, self._by_telegram(db, telegram_id))

    def reset_own(self, telegram_id: int) -> AccessView:
        with self._change() as db:
            person = self._by_telegram(db, telegram_id)
            return self._reset(db, person, f"tg:{telegram_id}")

    # Admin actions

    def people(self, query: str = "", status: str | None = None) -> list[PersonView]:
        statement = select(Person).order_by(func.lower(Person.username), Person.id)
        if status:
            statement = statement.where(Person.status == status)
        needle = query.strip().lstrip("@").lower()
        with Session(self._engine) as db:
            return [
                self._view(db, p)
                for p in db.scalars(statement)
                if not needle
                or needle in (p.username or "").lower()
                or needle in p.display_name.lower()
                or needle == str(p.telegram_id)
            ]

    def person(self, person_id: int) -> PersonView:
        with Session(self._engine) as db:
            return self._view(db, self._get(db, person_id))

    def access(self, person_id: int) -> AccessView:
        with Session(self._engine) as db:
            return self._access(self._get(db, person_id), created=False)

    def add_person(
        self, name: str, telegram_id: int | None, username: str | None, actor: str
    ) -> PersonView:
        username = _clean_username(username)
        with self._change() as db:
            if telegram_id is not None and db.scalar(
                select(Person.id).where(Person.telegram_id == telegram_id)
            ):
                raise ConflictError("someone with this Telegram ID exists already")
            if username and db.scalar(
                select(Person.id).where(func.lower(Person.username) == username.lower())
            ):
                raise ConflictError("someone with this username exists already")
            person = Person(
                telegram_id=telegram_id,
                username=username,
                display_name=name,
                source=Source.ADMIN,
                access_source=Source.ADMIN,
                status=PersonStatus.ACTIVE,
            )
            db.add(person)
            db.flush()
            self._ensure_access(db, person, actor)
            return self._view(db, person)

    def activate(self, person_id: int, actor: str) -> AccessView:
        """Approve a new person, enable a disabled one, or give an old-key owner
        a subscription."""
        with self._change() as db:
            person = self._get(db, person_id)
            if person.status == PersonStatus.PENDING:
                person.access_source = Source.ADMIN
                self._log(db, actor, "approve", person)
                self._tell(db, person, "access-approved")
            elif person.status == PersonStatus.DISABLED:
                self._log(db, actor, "enable", person)
            person.status = PersonStatus.ACTIVE
            for client in person.clients:
                self._switch(client, True)
            created = self._ensure_access(db, person, actor)
            return self._access(person, created)

    def disable(self, person_id: int, actor: str) -> None:
        """Switch someone off, or decline a person who is waiting for approval."""
        with self._change() as db:
            person = self._get(db, person_id)
            for client in person.clients:
                self._switch(client, False)
            if person.status == PersonStatus.PENDING:
                self._log(db, actor, "decline", person)
                self._tell(db, person, "access-declined")
            else:
                self._log(db, actor, "disable", person)
            person.status = PersonStatus.DISABLED

    def reset(self, person_id: int, actor: str) -> AccessView:
        with self._change() as db:
            return self._reset(db, self._get(db, person_id), actor)

    def set_ad_block(self, person_id: int, on: bool, actor: str) -> PersonView:
        """Their app follows at its next update of the subscription."""
        if not self._ad_blocking:
            raise ConflictError("ad blocking is not set up: vpn/xray.yaml has no ad_blocking")
        with self._change() as db:
            person = self._get(db, person_id)
            if self._blocks_ads(person) != on:
                person.ad_block = on
                person.ad_block_changed_at = now()
                self._log(db, actor, "ads-off" if on else "ads-on", person)
            return self._view(db, person)

    def sync_config_people(self, people: list[tuple[int, str]]) -> None:
        """People listed in the config repo have access without asking."""
        with self._change() as db:
            for telegram_id, name in people:
                person = db.scalar(select(Person).where(Person.telegram_id == telegram_id))
                if person is None:
                    person = Person(
                        telegram_id=telegram_id, display_name=name, source=Source.CONFIG
                    )
                    db.add(person)
                elif person.status != PersonStatus.PENDING:
                    continue
                person.status = PersonStatus.ACTIVE
                person.access_source = Source.CONFIG

    def import_legacy(self, actor: str) -> ImportView:
        """Record the clients that exist on the server. Changes nothing there."""
        if self._backend is None:
            raise ConflictError("there is no 3x-ui panel to import from")
        imported = known = 0
        unowned: list[str] = []
        fresh: set[int] = set()
        with self._change() as db:
            emails = set(db.scalars(select(Client.email)))
            for remote in self._backend.list_clients():
                if remote.email in emails or remote.email.startswith(OWN_PREFIX):
                    known += 1
                    continue
                username = _clean_username(remote.email)
                person = None
                if username is None or username.lower() == SHARED_LEGACY_NAME:
                    # Many people use this key, so it belongs to nobody. The one who
                    # created it is still a known person and needs no approval.
                    unowned.append(remote.email)
                    if remote.telegram_id is not None:
                        self._legacy_owner(db, remote.telegram_id, None, remote.enabled, fresh)
                else:
                    person = self._legacy_owner(
                        db, remote.telegram_id, username, remote.enabled, fresh
                    )
                db.add(
                    Client(
                        person=person,
                        uuid=remote.uuid,
                        email=remote.email,
                        kind=ClientKind.LEGACY,
                        enabled=remote.enabled,
                        seen_up=remote.up,
                        seen_down=remote.down,
                    )
                )
                imported += 1
            db.add(
                Event(actor=actor, action="import-legacy", subject="vpn", detail=f"{imported} new")
            )
        return ImportView(imported=imported, known=known, unowned=unowned)

    def migration(self) -> MigrationView:
        since = (now() - ACTIVE_WINDOW).date()
        view = MigrationView(migrated=[], legacy_active=[], idle=[], unowned_legacy={})
        with Session(self._engine) as db:
            for person, group in migration_groups(db):
                getattr(view, group).append(label(person))
            for client in db.scalars(select(Client).where(Client.person_id.is_(None))):
                view.unowned_legacy[client.email] = self._usage(db, [client.id], since=since)
        return view

    def daily(self, person_id: int, days: int) -> list[DayUsage]:
        since = (now() - timedelta(days=days - 1)).date()
        with Session(self._engine) as db:
            ids = [c.id for c in self._get(db, person_id).clients]
            rows = db.execute(
                select(Traffic.day, func.sum(Traffic.up_bytes), func.sum(Traffic.down_bytes))
                .where(Traffic.client_id.in_(ids), Traffic.day >= since)
                .group_by(Traffic.day)
                .order_by(Traffic.day)
            )
            return [DayUsage(day=d.isoformat(), up=up, down=down) for d, up, down in rows]

    def totals(self, days: int) -> list[DayUsage]:
        """Everybody's traffic per day. Days before the first record are left out."""
        since = (now() - timedelta(days=days - 1)).date()
        with Session(self._engine) as db:
            rows = db.execute(
                select(Traffic.day, func.sum(Traffic.up_bytes), func.sum(Traffic.down_bytes))
                .where(Traffic.day >= since)
                .group_by(Traffic.day)
                .order_by(Traffic.day)
            )
            return [DayUsage(day=d.isoformat(), up=up, down=down) for d, up, down in rows]

    def person_bytes(self) -> dict[str, tuple[int, int]]:
        """Everything each person has used since the first record."""
        # Under the lock, or traffic on its way to the database counts twice or not at all.
        with self._lock, Session(self._engine) as db:
            rows = db.execute(
                select(Person, func.sum(Traffic.up_bytes), func.sum(Traffic.down_bytes))
                .join(Client, Client.person_id == Person.id)
                .join(Traffic, Traffic.client_id == Client.id)
                .group_by(Person.id)
            )
            result = {_unique_label(p): (int(up), int(down)) for p, up, down in rows}
            for client in self._pending_clients(db):
                if client.person is not None:
                    name, (up, down) = _unique_label(client.person), self._pending[client.email]
                    before = result.get(name, (0, 0))
                    result[name] = (before[0] + up, before[1] + down)
            return result

    def person_online(self) -> dict[str, bool]:
        """Everybody who can use the VPN, and whether they do right now."""
        with Session(self._engine) as db:
            people = db.scalars(select(Person).where(Person.status == PersonStatus.ACTIVE))
            return {_unique_label(p): self._online(p) for p in people}

    def server_bytes(self) -> dict[str, tuple[int, int]]:
        """What each VPN server has moved since this process started."""
        with self._lock:
            return dict(self._moved)

    def _move(self, server: str, up: int, down: int) -> None:
        before = self._moved.get(server, (0, 0))
        self._moved[server] = (before[0] + up, before[1] + down)

    def events(self, limit: int) -> list[EventView]:
        """The latest news, without the steps that only matter in the log."""
        with Session(self._engine) as db:
            rows = db.scalars(
                select(Event)
                .where(Event.action.not_in(["create-client"]))
                .order_by(Event.id.desc())
                .limit(limit)
            )
            return [
                EventView(ts=e.ts, action=e.action, subject=self._subject(db, e.subject))
                for e in rows
            ]

    @staticmethod
    def _subject(db: Session, subject: str) -> str:
        kind, _, number = subject.partition(":")
        if kind != "person":
            return subject
        person = db.get(Person, int(number))
        return label(person) if person else "someone"

    # Background and public endpoint

    def read_traffic(self) -> None:
        """Ask the servers what each client used since the last time. Cheap, for live figures."""
        with self._lock:
            for name, server in self._servers.items():
                self._read_server(name, server)
            if self._pending:
                with Session(self._engine) as db:
                    self._note_use(db)

    def record_traffic(self) -> int:
        """Add what each client used since the last time to today's totals."""
        with self._lock:
            changed = self._record()
            # Only now it is surely in the database.
            self._pending.clear()
        return changed

    def _record(self) -> int:
        # The lock is taken before listing, so a client created meanwhile can't be missed
        # or counted from a stale list.
        with self._change() as db:
            remotes = {c.email: c for c in self._backend.list_clients()} if self._backend else {}
            today = now().date()
            changed = 0
            for client in db.scalars(select(Client)):
                remote = remotes.get(client.email)
                if remote is None:
                    continue
                changed += self._add_usage(db, client, remote, today)
            for name, server in self._servers.items():
                self._read_server(name, server)
            for client in self._pending_clients(db):
                changed += self._count(db, client, *self._pending[client.email], today)
            self._note_use(db)
        return changed

    def _read_server(self, name: str, server: xray_api.SyncedServer) -> None:
        try:
            used = server.take_traffic()
        except BackendError as exc:
            self._note(name, exc)
            return
        self._move(name, sum(up for up, _ in used.values()), sum(down for _, down in used.values()))
        for email, (up, down) in used.items():
            before = self._pending.get(email, (0, 0))
            self._pending[email] = (before[0] + up, before[1] + down)
            self._fresh.add(email)

    def _pending_clients(self, db: Session) -> list[Client]:
        return list(db.scalars(select(Client).where(Client.email.in_(self._pending))))

    def _note_use(self, db: Session) -> None:
        owners = db.scalars(select(Client.person_id).where(Client.email.in_(self._fresh)))
        self._used |= {owner: now() for owner in owners if owner is not None}
        self._fresh.clear()

    def _online(self, person: Person) -> bool:
        used = self._used.get(person.id)
        return used is not None and now() - used < ONLINE

    def _blocks_ads(self, person: Person) -> bool:
        """A choice wins over the default, whatever the default becomes later."""
        if person.ad_block_changed_at is None:
            return self._ad_blocking_default
        return person.ad_block

    def _add_usage(self, db: Session, client: Client, remote: BackendClient, today: date) -> int:
        # A counter that went down was reset on the server: count from zero.
        up = remote.up - client.seen_up if remote.up >= client.seen_up else remote.up
        down = remote.down - client.seen_down if remote.down >= client.seen_down else remote.down
        client.seen_up, client.seen_down = remote.up, remote.down
        self._move(PANEL, up, down)
        if up or down:
            self._fresh.add(client.email)
        return self._count(db, client, up, down, today)

    def _count(self, db: Session, client: Client, up: int, down: int, today: date) -> int:
        if up == 0 and down == 0:
            return 0
        row = insert(Traffic).values(client_id=client.id, day=today, up_bytes=up, down_bytes=down)
        db.execute(
            row.on_conflict_do_update(
                index_elements=[Traffic.client_id, Traffic.day],
                set_={
                    "up_bytes": Traffic.up_bytes + row.excluded.up_bytes,
                    "down_bytes": Traffic.down_bytes + row.excluded.down_bytes,
                },
            )
        )
        return 1

    def fetch(self, token: str, app: str, hwid_hash: str | None) -> Feed | None:
        """Look up a subscription token and note the fetch. None: no such token."""
        with Session(self._engine) as db, db.begin():
            sub = db.scalar(select(Subscription).where(Subscription.token == token))
            if sub is None:
                return None
            sub.last_fetch_at = now()
            sub.last_client_app = app[:200]
            if hwid_hash:
                row = insert(Device).values(
                    person_id=sub.person_id, hwid_hash=hwid_hash, first_seen=now(), last_seen=now()
                )
                db.execute(
                    row.on_conflict_do_update(
                        index_elements=[Device.person_id, Device.hwid_hash],
                        set_={"last_seen": row.excluded.last_seen},
                    )
                )
            person = sub.person
            current = self._current(person)
            active = person.status == PersonStatus.ACTIVE and current is not None
            return Feed(
                uuid=current.uuid if active and current else None,
                month=self._month(db, person),
                ad_block=self._blocks_ads(person),
                ad_block_changed_at=person.ad_block_changed_at,
            )

    # Helpers; callers hold the lock when they change something

    def _get(self, db: Session, person_id: int) -> Person:
        person = db.get(Person, person_id)
        if person is None:
            raise NotFoundError(f"no person {person_id}")
        return person

    def _by_telegram(self, db: Session, telegram_id: int) -> Person:
        person = db.scalar(select(Person).where(Person.telegram_id == telegram_id))
        if person is None:
            raise NotFoundError("this Telegram account has no access record")
        return person

    @staticmethod
    def _unclaimed_legacy(db: Session, username: str | None) -> Person | None:
        if username is None:
            return None
        return db.scalar(
            select(Person).where(
                func.lower(Person.username) == username.lower(),
                Person.telegram_id.is_(None),
                Person.source == Source.LEGACY,
            )
        )

    @staticmethod
    def _legacy_owner(
        db: Session, telegram_id: int | None, username: str | None, enabled: bool, fresh: set[int]
    ) -> Person:
        """Find or create the owner of an old key. The Telegram ID decides when the
        server has one: usernames change and can be taken by someone else."""
        if telegram_id is not None:
            match = Person.telegram_id == telegram_id
        else:
            match = func.lower(Person.username) == (username or "").lower()
        person = db.scalar(select(Person).where(match))
        if person is None:
            person = Person(
                telegram_id=telegram_id,
                username=username,
                source=Source.LEGACY,
                access_source=Source.LEGACY,
                # A key that was switched off by hand must not come back by itself.
                status=PersonStatus.ACTIVE if enabled else PersonStatus.DISABLED,
            )
            db.add(person)
            db.flush()
            fresh.add(person.id)
        elif enabled and (person.status == PersonStatus.PENDING or person.id in fresh):
            # Waiting for approval, or created by this import from a key that was off:
            # any working key counts. Someone disabled earlier stays disabled.
            person.status = PersonStatus.ACTIVE
            person.access_source = Source.LEGACY
        return person

    def _merge(self, db: Session, legacy: Person, person: Person) -> None:
        """The same human exists twice: by Telegram ID and as an unclaimed old key.
        Happens when they set or changed their username after first contact."""
        if legacy.status == PersonStatus.DISABLED or legacy.subscription is not None:
            return
        for client in list(legacy.clients):
            client.person = person
        db.flush()
        db.execute(delete(Person).where(Person.id == legacy.id))
        db.expire(person, ["clients"])
        if person.status == PersonStatus.PENDING:
            person.status = PersonStatus.ACTIVE
            person.access_source = Source.LEGACY
        self._log(db, f"tg:{person.telegram_id}", "claim-legacy", person)

    @staticmethod
    def _current(person: Person) -> Client | None:
        return next((c for c in person.clients if c.kind == ClientKind.CURRENT), None)

    def _ensure_access(self, db: Session, person: Person, actor: str) -> bool:
        """Create the client and token if missing. The server is changed last, so a
        failure there leaves nothing in the database."""
        created = False
        if person.subscription is None:
            person.subscription = Subscription(token=secrets.token_urlsafe(16))
            created = True
        if self._current(person) is None:
            tag = OWN_PREFIX + "".join(secrets.choice(_TAG_ALPHABET) for _ in range(8))
            client = Client(uuid=str(uuid4()), email=tag, kind=ClientKind.CURRENT)
            person.clients.append(client)
            self._log(db, actor, "create-client", person)
            db.flush()
            if self._backend:
                self._backend.add_client(client.uuid, client.email)
            created = True
        return created

    def _reset(self, db: Session, person: Person, actor: str) -> AccessView:
        current = self._current(person)
        if person.status != PersonStatus.ACTIVE or current is None or person.subscription is None:
            raise ConflictError("there is no active subscription to reset")
        old, current.uuid = current.uuid, str(uuid4())
        person.subscription.token = secrets.token_urlsafe(16)
        person.subscription.rotated_at = now()
        self._log(db, actor, "reset", person)
        db.flush()
        if self._backend:
            self._backend.replace_uuid(old, current.uuid)
        return self._access(person, created=True)

    def _switch(self, client: Client, enabled: bool) -> None:
        if client.enabled != enabled:
            if self._backend:
                self._backend.set_enabled(client.uuid, enabled)
            client.enabled = enabled

    def _access(self, person: Person, created: bool) -> AccessView:
        url = None
        if person.status == PersonStatus.ACTIVE and person.subscription is not None:
            url = f"{self._base}/{person.subscription.token}"
        return AccessView(
            status=person.status,
            url=url,
            migrating=any(c.kind == ClientKind.LEGACY for c in person.clients),
            created=created,
        )

    @staticmethod
    def _usage(db: Session, client_ids: list[int], since: object) -> Usage:
        up, down = db.execute(
            select(
                func.coalesce(func.sum(Traffic.up_bytes), 0),
                func.coalesce(func.sum(Traffic.down_bytes), 0),
            ).where(Traffic.client_id.in_(client_ids), Traffic.day >= since)
        ).one()
        return Usage(up=up, down=down)

    def _month(self, db: Session, person: Person) -> Usage:
        return self._usage(db, [c.id for c in person.clients], now().date().replace(day=1))

    def _view(self, db: Session, person: Person) -> PersonView:
        sub = person.subscription
        devices = db.scalar(
            select(func.count()).select_from(Device).where(Device.person_id == person.id)
        )
        return PersonView(
            id=person.id,
            telegram_id=person.telegram_id,
            username=person.username,
            display_name=person.display_name,
            source=person.source,
            status=person.status,
            access_source=person.access_source,
            created_at=person.created_at,
            has_subscription=sub is not None,
            has_legacy_key=any(c.kind == ClientKind.LEGACY for c in person.clients),
            month=self._month(db, person),
            last_fetch_at=sub.last_fetch_at if sub else None,
            last_client_app=sub.last_client_app if sub else None,
            devices=devices or 0,
            ad_block=self._blocks_ads(person) if self._ad_blocking else None,
            online=self._online(person),
        )

    @staticmethod
    def _tell(db: Session, person: Person, kind: str) -> None:
        # No link in the message: the bot asks for it when it delivers.
        if person.telegram_id is not None:
            outbox.put(db, "public", person.telegram_id, kind)

    @staticmethod
    def _log(db: Session, actor: str, action: str, person: Person) -> None:
        db.add(Event(actor=actor, action=action, subject=f"person:{person.id}"))
