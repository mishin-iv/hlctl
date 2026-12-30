"""Compare a render with the server, change what differs and undo it if it doesn't work."""

import fcntl
import hashlib
import sqlite3
import time
from collections.abc import Callable, Generator
from contextlib import closing, contextmanager
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta

import yaml

from hlctl import __version__
from hlctl.api.backup import backup
from hlctl.engine.docker import Container, Docker
from hlctl.engine.generations import Generation, Generations
from hlctl.engine.host import Content, Host
from hlctl.engine.plan import FileChange, Plan, ProjectChange, diff
from hlctl.engine.render import CONFIG_HASH, GEO, File, Project, Render
from hlctl.engine.template import fill, references
from hlctl.errors import ConflictError, HlctlError, SecretError
from hlctl.inventory.models import GeoFiles
from hlctl.secrets.store import SecretStore
from hlctl.vpn import geo

GENERATIONS = "/var/lib/hl/generations"
DATABASE_COPIES = "/var/lib/hl/before-apply"
LOCK = "/var/lib/hl/apply.lock"
HEALTH_TIMEOUT = 180.0
# A container without a health check counts as working after this long without a restart.
SETTLE = timedelta(seconds=10)
# The exit code when a change was tried and taken back. Trying again would not help.
FAILED_AND_UNDONE = 3


class ApplyError(HlctlError):
    """An apply failed. The message says what was undone."""

    exit_code = FAILED_AND_UNDONE


@dataclass
class Desired:
    """A render with its secrets filled in. Never printed or stored."""

    render: Render
    files: dict[str, Content] = field(default_factory=dict[str, Content])
    hashes: dict[str, str] = field(default_factory=dict[str, str])
    missing: list[str] = field(default_factory=list[str])


@dataclass
class _Undo:
    geo: GeoFiles | None = None
    files: dict[str, Content | None] = field(default_factory=dict[str, Content | None])
    projects: list[Project] = field(default_factory=list[Project])
    schemas: dict[str, str | None] = field(default_factory=dict[str, str | None])


class Engine:
    def __init__(
        self,
        store: SecretStore,
        docker: Docker,
        host: Host | None = None,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self._store, self._docker, self._host = store, docker, host or Host()
        self._sleep = sleep
        self.generations = Generations(self._host.path(GENERATIONS))

    # Compare

    def plan(self, render: Render) -> Plan:
        return self._compare(self._fill(render, None), self.generations.last())

    def drift(self) -> Plan:
        """What was changed outside hlctl since the last apply."""
        last = self._last()
        return self._compare(self._fill(last.render, last.secrets), last)

    def unmanaged(self) -> list[str]:
        return [c.name for c in self._docker.containers() if c.project is None]

    def _last(self) -> Generation:
        last = self.generations.last()
        if last is None:
            raise ConflictError("nothing has been applied yet")
        return last

    def _fill(self, render: Render, versions: dict[str, int] | None) -> Desired:
        """`versions` are those of an earlier apply. Without them, current secrets are used."""
        desired = Desired(render)

        def value_of(path: str) -> str:
            if versions is not None:
                return self._store.get(path, versions.get(path))
            created = path in render.generated or path in render.reality_keys
            if created and not self._store.exists(path):
                if path not in desired.missing:
                    desired.missing.append(path)
                return ""
            return self._store.get(path)

        for project in render.projects:
            filled = {file.path: (file, fill(file.text, value_of)) for file in project.files}
            digest = hashlib.sha256()
            for path, (_, text) in sorted(filled.items()):
                digest.update(f"{path}\0{text}\0".encode())
            desired.hashes[project.name] = digest.hexdigest()[:16]
            for path, (file, text) in filled.items():
                data = text.replace(CONFIG_HASH, desired.hashes[project.name]).encode()
                desired.files[path] = Content(data, file.mode, file.owner)
        return desired

    def _compare(self, desired: Desired, last: Generation | None) -> Plan:
        plan = Plan(new_secrets=desired.missing)
        if desired.render.geo:
            plan.downloads = geo.outdated(desired.render.geo, self._host.path(GEO))
        before = _files(last.render) if last else {}
        try:
            expected = self._fill(last.render, last.secrets).files if last else {}
        except SecretError:
            expected = {}  # an old secret version is gone, so nothing can be said about edits
        for path, file in _files(desired.render).items():
            live = self._host.read(path)
            if self._host.same(live, desired.files[path]):
                continue
            old = before.get(path)
            changes = diff(old.text, file.text) if old else ""
            notes: list[str] = []
            if live is not None and old is None:
                notes.append("replaces a file hlctl didn't write")
            elif live is not None and path in expected:
                if not self._host.same(live, expected[path]):
                    notes.append("was changed outside hlctl")
                elif not changes and old and references(old.text):
                    notes.append("a secret changed")
            action = "create" if live is None else "update"
            plan.files.append(FileChange(path, action, changes, ", ".join(notes)))
        for path in before.keys() - desired.files.keys():
            if self._host.read(path) is not None:
                plan.files.append(FileChange(path, "delete"))

        touched = {change.path for change in plan.files}
        for project in desired.render.projects:
            change = _project_change(
                project.name,
                self._docker.containers(project.name),
                desired.hashes[project.name],
            )
            if change is None and touched & {file.path for file in project.files}:
                change = ProjectChange(project.name, "update", "restarts")
            if change:
                plan.projects.append(replace(change, manual=project.manual))
        wanted = {p.name for p in desired.render.projects}
        # Only what an earlier apply started. A label alone could come from somewhere else.
        for project in last.render.projects if last else []:
            if project.name not in wanted and self._docker.containers(project.name):
                plan.projects.append(
                    ProjectChange(project.name, "remove", "data stays", project.manual)
                )
        return plan

    # Change

    def apply(self, render: Render, commit: str | None = None) -> Generation | None:
        """Returns None if there was nothing to do."""
        with self._lock():
            return self._apply(render, None, commit, None)

    def rollback(self, number: int | None = None) -> Generation | None:
        """Apply an earlier generation again, by default the one before the last."""
        with self._lock():
            last = self._last()
            if number is None:
                earlier = [n for n in self.generations.numbers() if n < last.number]
                if not earlier:
                    raise ConflictError("there is no earlier generation")
                number = earlier[-1]
            target = self.generations.get(number)
            for project in target.render.projects:
                then, today = target.schemas.get(project.name), self._schema(project)
                if today is not None and then != today:
                    raise ConflictError(
                        f"the database of {project.name} changed its format since generation"
                        f" {number}, so the older version can't read it"
                    )
            return self._apply(target.render, target.secrets, target.commit, number)

    def _apply(
        self,
        render: Render,
        versions: dict[str, int] | None,
        commit: str | None,
        rollback_of: int | None,
    ) -> Generation | None:
        last = self.generations.last()
        desired = self._fill(render, versions)
        plan = self._compare(desired, last)
        if plan.empty and last is not None and last.render == render:
            return None
        # Nothing running is touched until the secrets and images are here.
        if desired.missing:
            for path in desired.missing:
                if path in render.reality_keys:
                    self._store.ensure_reality(path)
                else:
                    self._store.ensure(path, render.generated[path])
            desired = self._fill(render, versions)
        images = _images(render)
        for image in sorted(set(images.values())):
            self._docker.pull(image)

        undo = _Undo(geo=last.render.geo if last else None)
        changed = {p.name: p.action for p in plan.projects if p.action != "remove"}
        try:
            self._change(desired, plan, changed, undo)
        except BaseException as exc:
            problems = self._undo(undo)
            reason = str(exc) or type(exc).__name__
            result = (
                "the server is back as it was"
                if not problems
                else "undoing it failed too: " + "; ".join(problems)
            )
            raise ApplyError(f"{reason}; {result}") from exc
        for project in plan.projects:
            if project.action == "remove":
                self._docker.down(project.name)

        used = {path for file in _files(render).values() for path in references(file.text)}
        schemas = {p.name: self._schema(p) for p in render.projects}
        generation = Generation(
            number=self.generations.next_number(),
            created=datetime.now(UTC),
            hlctl=__version__,
            commit=commit,
            rollback_of=rollback_of,
            render=render,
            secrets=versions or {path: self._store.version(path) for path in sorted(used)},
            schemas={name: schema for name, schema in schemas.items() if schema is not None},
            images=images,
            plan=plan.text(),
        )
        self.generations.save(generation)
        return generation

    def _change(self, desired: Desired, plan: Plan, changed: dict[str, str], undo: _Undo) -> None:
        projects = [p for p in desired.render.projects if p.name in changed]
        for project in desired.render.projects:
            for folder in project.folders:
                self._host.folder(folder.path, folder.owner, folder.mode)
        if desired.render.geo:
            geo.fetch(desired.render.geo, self._host.path(GEO))
        for project in projects:
            if project.database and self._host.path(project.database).is_file():
                undo.schemas[project.name] = self._schema(project)
                self._copy_database(project)
        for change in plan.files:
            undo.files[change.path] = self._host.read(change.path)
            if change.action == "delete":
                self._host.delete(change.path)
            else:
                self._host.write(change.path, desired.files[change.path])
        for project in projects:
            undo.projects.append(project)
            recreate = changed[project.name] != "start"
            self._docker.up(self._host.path(project.compose_file), recreate)
            self._wait(project.name)

    def _undo(self, undo: _Undo) -> list[str]:
        """Go on after a problem, so one broken service doesn't keep the others down."""
        problems: list[str] = []

        def attempt(action: Callable[[], None]) -> None:
            try:
                action()
            except (HlctlError, OSError, sqlite3.Error) as exc:
                problems.append(str(exc))

        if undo.geo:
            old = undo.geo
            attempt(lambda: _ignore(geo.fetch(old, self._host.path(GEO))))
        for project in reversed(undo.projects):
            attempt(lambda p=project: self._restore_database(p, undo))
        for path, content in undo.files.items():
            if content is None:
                attempt(lambda path=path: self._host.delete(path))
            else:
                attempt(lambda path=path, content=content: self._host.write(path, content))
        for project in undo.projects:
            compose = self._host.path(project.compose_file)
            if not compose.is_file():
                attempt(lambda p=project: self._docker.down(p.name))
                continue
            attempt(lambda compose=compose: self._docker.up(compose, recreate=True))
            attempt(lambda p=project: self._wait(p.name))
        return problems

    # Databases

    def _schema(self, project: Project) -> str | None:
        """The migration a database is at."""
        if project.database is None or not self._host.path(project.database).is_file():
            return None
        uri = f"file:{self._host.path(project.database)}?mode=ro"
        with closing(sqlite3.connect(uri, uri=True)) as connection:
            try:
                row = connection.execute("SELECT version_num FROM alembic_version").fetchone()
            except sqlite3.OperationalError:
                return None
        return row[0] if row else None

    def _copy_database(self, project: Project) -> None:
        assert project.database is not None  # noqa: S101
        folder = f"{DATABASE_COPIES}/{project.name}"
        self._host.folder(folder, 0)
        backup(self._host.path(project.database), self._host.path(folder), keep=5)

    def _restore_database(self, project: Project, undo: _Undo) -> None:
        """Put the copy back, but only if the new version changed the format."""
        before = undo.schemas.get(project.name)
        if project.database is None or before is None or self._schema(project) == before:
            return
        self._docker.stop(self._host.path(project.compose_file))
        copies = self._host.path(f"{DATABASE_COPIES}/{project.name}")
        newest = max(copies.glob("hl-*.db"))
        live = self._host.read(project.database)
        assert live is not None  # noqa: S101
        for suffix in ("-wal", "-shm"):
            self._host.delete(project.database + suffix)
        self._host.write(project.database, Content(newest.read_bytes(), live.mode, live.owner))

    # Health

    def _wait(self, project: str) -> None:
        """Wait until every container of a project works."""
        deadline = time.monotonic() + HEALTH_TIMEOUT
        while True:
            containers = self._docker.containers(project)
            waiting = [c for c in containers if not _works(c)]
            if containers and not waiting:
                return
            for container in waiting:
                if container.health == "unhealthy":
                    raise HlctlError(f"{container.name} is unhealthy")
            if time.monotonic() > deadline:
                names = ", ".join(c.name for c in waiting) or project
                raise HlctlError(f"{names} did not start in {HEALTH_TIMEOUT:.0f} s")
            self._sleep(2)

    @contextmanager
    def _lock(self) -> Generator[None]:
        path = self._host.path(LOCK)
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        with path.open("w") as handle:
            try:
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise ConflictError("another apply is running") from None
            yield


def _ignore(_: object) -> None:
    pass


def _files(render: Render) -> dict[str, File]:
    return {file.path: file for project in render.projects for file in project.files}


def _images(render: Render) -> dict[str, str]:
    images: dict[str, str] = {}
    for project in render.projects:
        text = _files(render)[project.compose_file].text
        for name, service in yaml.safe_load(text)["services"].items():
            images[f"{project.name}/{name}"] = service["image"]
    return images


def _project_change(name: str, containers: list[Container], config: str) -> ProjectChange | None:
    if not containers:
        return ProjectChange(name, "create")
    if any(c.project is None for c in containers):
        return ProjectChange(name, "update", "first time by hlctl")
    if any(c.config != config for c in containers):
        return ProjectChange(name, "update", "restarts")
    if not all(c.running for c in containers):
        return ProjectChange(name, "start", "is stopped")
    return None


def _works(container: Container) -> bool:
    if not container.running:
        return False
    if container.health is not None:
        return container.health == "healthy"
    return datetime.now(UTC) - container.started >= SETTLE
