"""Plans on pull requests, applies what is merged and says how it went.

The agent pulls. It opens no port, and nothing outside the server can start it."""

import hashlib
import json
import logging
import shutil
from pathlib import Path
from threading import Event

import yaml
from pydantic import BaseModel, Field, ValidationError

from hlctl import __version__
from hlctl.agent.github import GitHub
from hlctl.agent.monitor import Monitor, github_problem
from hlctl.agent.versions import Result, Versions
from hlctl.agent.views import ApplyResult, Report, Waiting
from hlctl.engine.engine import FAILED_AND_UNDONE
from hlctl.errors import ConfigError, ConflictError, HlctlError
from hlctl.inventory.models import Lock

log = logging.getLogger("hlctl.agent")

INTERVAL = 60
# For problems that may pass, such as a download that failed.
ATTEMPTS = 5


class AgentState(BaseModel):
    applied: str | None = None
    waiting: Waiting | None = None
    failed: str | None = None
    attempts: int = 0
    problem: str = ""
    # Not yet known to hl-api.
    results: list[ApplyResult] = Field(default_factory=list[ApplyResult])
    # What each open pull request was last planned for.
    planned: dict[int, str] = Field(default_factory=dict[int, str])


class PlanResult(BaseModel):
    empty: bool
    manual: list[str]
    markdown: str


class Files:
    """The agent's folder. People answer through `approved` and `retry`."""

    def __init__(self, root: Path) -> None:
        self.root = root
        self.config = root / "config"
        self._state, self._approved = root / "state.json", root / "approved"
        self._retry = root / "retry"

    def load(self) -> AgentState:
        if not self._state.is_file():
            return AgentState()
        return AgentState.model_validate_json(self._state.read_text(encoding="utf-8"))

    def save(self, state: AgentState) -> None:
        temporary = self._state.with_suffix(".tmp")
        temporary.write_text(state.model_dump_json(indent=2), encoding="utf-8")
        temporary.replace(self._state)

    def approve(self) -> Waiting:
        waiting = self.load().waiting
        if waiting is None:
            raise ConflictError("nothing is waiting for approval")
        self._approved.write_text(f"{waiting.commit} {waiting.plan}", encoding="utf-8")
        return waiting

    def answered(self) -> bool:
        return self._approved.exists()

    def take_approval(self) -> str | None:
        return self._take(self._approved)

    def retry(self) -> None:
        self._retry.touch()

    def take_retry(self) -> bool:
        return self._take(self._retry) is not None

    @staticmethod
    def _take(path: Path) -> str | None:
        try:
            text = path.read_text(encoding="utf-8")
        except FileNotFoundError:
            return None
        path.unlink()
        return text


class Agent:
    def __init__(self, github: GitHub, versions: Versions, files: Files, monitor: Monitor) -> None:
        self._github, self._versions, self._files = github, versions, files
        self._monitor = monitor
        self._github_down = 0  # rounds in a row
        self._answered: Waiting | None = None
        self._state = files.load()
        self._new_version = False

    def run(self, stop: Event) -> None:
        """Returns when asked to stop, or to be started again as a newer version."""
        log.info("hlctl %s watches %s", __version__, self._github.repo)
        while not stop.is_set() and not self._new_version:
            hurry = False
            try:
                self.tick()
                self._github_down = 0
            except HlctlError as exc:
                self._github_down += 1
                log.warning("%s", exc)
            except Exception:
                self._github_down += 1
                log.exception("unexpected problem")
            try:
                hurry = self.look()
            except Exception:
                log.exception("the checks crashed")
            if not self._new_version:
                stop.wait(1 if hurry else INTERVAL)

    def look(self) -> bool:
        """Check the server and report. Returns True if a change was approved just now."""
        problems = self._monitor.look() + github_problem(self._github_down)
        state = self._state
        while state.results and self._monitor.result(state.results[0]):
            state.results.pop(0)
            self._files.save(state)
        report = Report(
            applied=state.applied,
            version=__version__,
            waiting=state.waiting,
            problems=problems,
            services=self._monitor.services(),
            host=self._monitor.host(),
        )
        if self._monitor.report(report).approved and state.waiting:
            self._files.approve()
            # Only a new yes is a reason to hurry, not one whose change is being retried.
            new, self._answered = state.waiting != self._answered, state.waiting
            return new
        return False

    def tick(self) -> None:
        main = self._github.main()
        if self._files.take_retry():
            self._state.failed, self._state.attempts = None, 0
        if main not in (self._state.applied, self._state.failed):
            self._deploy(main)
        # Plans are made again after main or the server changed.
        base = f"{main} {self._state.applied}"
        pulls = self._github.pulls()
        for number, head in pulls:
            if self._state.planned.get(number) != f"{head} {base}":
                self._preview(number, base)
        open_now = {number for number, _ in pulls}
        self._state.planned = {n: v for n, v in self._state.planned.items() if n in open_now}
        self._files.save(self._state)

    # Pull requests

    def _preview(self, number: int, base: str) -> None:
        pull = self._github.pull(number)
        if pull.merge is None and not pull.conflict:
            return  # GitHub needs a moment
        title = f"### Plan for {pull.head[:7]}\n\n"
        if pull.merge is None:
            body, good, summary = "This branch conflicts with `main`.", False, "conflicts with main"
        else:
            folder = self._files.root / "preview"
            # A problem with the download is tried again and says nothing about the change.
            self._github.checkout(pull.merge, folder)
            try:
                plan = self._plan(folder)
            except HlctlError as exc:
                body, good, summary = f"**The plan failed.**\n\n{_block(str(exc))}", False, "failed"
            else:
                body, good, summary = plan.markdown, True, _summary(plan)
                if plan.manual:
                    body += f"\n\n**After merging this waits for approval**: {_names(plan)}."
            finally:
                shutil.rmtree(folder, ignore_errors=True)
        self._github.comment(number, "plan", title + body)
        self._github.status(pull.head, "hlctl/plan", "success" if good else "failure", summary)
        self._state.planned[number] = f"{pull.head} {base}"
        log.info("planned #%s: %s", number, summary)

    def _plan(self, folder: Path) -> PlanResult:
        result = self._versions.run(_version(folder), "plan", "-c", str(folder), "--json")
        if result.code != 0:
            raise HlctlError(_reason(result))
        try:
            return PlanResult.model_validate_json(result.output)
        except ValidationError:
            raise HlctlError("this hlctl version can't make plans for the agent") from None

    # Main

    def _deploy(self, commit: str) -> None:
        waiting = self._state.waiting
        if waiting and waiting.commit == commit and not self._files.answered():
            return
        folder = self._files.root / "commits" / commit
        try:
            if not folder.is_dir():
                self._github.checkout(commit, folder)
            version = _version(folder)
            plan = self._plan(folder)
            if plan.manual and not self._approved(commit, plan):
                return
            args = ["apply", "-c", str(folder), "--commit", commit, "--yes", "--json"]
            result = self._versions.run(version, *args)
        except (HlctlError, OSError) as exc:
            self._failed(commit, str(exc), final=False)
            return
        if result.code != 0:
            self._failed(commit, _reason(result), final=result.code == FAILED_AND_UNDONE)
            return
        # Saved before anything is reported, so a problem with GitHub can't repeat an apply.
        self._state.applied, self._state.waiting = commit, None
        self._state.failed, self._state.attempts, self._state.problem = None, 0, ""
        number = json.loads(result.output)["generation"]
        if number:
            self._result(commit, True, f"Applied {commit[:7]}: generation {number}.")
        self._files.save(self._state)
        self._keep(folder)
        done = f"generation {number}" if number else "nothing to change"
        log.info("applied %s: %s", commit[:7], done)
        note = self._update(version)
        self._report(commit, "success", done, f"✅ Applied: {done}.{note}")

    def _approved(self, commit: str, plan: PlanResult) -> bool:
        """An approval counts for one commit and one plan. If the plan changes, ask again."""
        digest = hashlib.sha256(plan.markdown.encode()).hexdigest()
        if self._files.take_approval() == f"{commit} {digest}":
            return True
        waiting = Waiting(commit=commit, plan=digest, names=_names(plan)[:200], text=plan.markdown)
        if self._state.waiting != waiting:
            self._state.waiting = waiting
            self._files.save(self._state)
            text = f"⏸️ Waiting for approval: {_names(plan)}.\n\n{plan.markdown}"
            self._report(commit, "pending", "waiting for approval", text)
        return False

    def _failed(self, commit: str, problem: str, final: bool) -> None:
        self._state.attempts += 1
        self._state.problem = problem
        log.warning("apply of %s failed (%s): %s", commit[:7], self._state.attempts, problem)
        final = final or self._state.attempts >= ATTEMPTS
        if final:
            self._state.failed, self._state.attempts = commit, 0
            self._state.waiting = None
            self._result(commit, False, f"{commit[:7]} was not applied: {problem}")
        self._files.save(self._state)
        if final:
            self._report(commit, "failure", "failed", f"❌ Not applied.\n\n{_block(problem)}")

    def _result(self, commit: str, ok: bool, text: str) -> None:
        self._state.results.append(ApplyResult(commit=commit, ok=ok, text=text[:2000]))

    def _report(self, commit: str, state: str, summary: str, body: str) -> None:
        self._github.status(commit, "hlctl/apply", state, summary)  # pyright: ignore[reportArgumentType]
        for number in self._github.pulls_of(commit):
            self._github.comment(number, f"apply-{commit[:7]}", body)

    def _keep(self, folder: Path) -> None:
        """Let the CLI use the applied config, and drop older ones."""
        temporary = self._files.root / ".config.tmp"
        temporary.unlink(missing_ok=True)
        temporary.symlink_to(folder.relative_to(self._files.root))
        temporary.replace(self._files.config)
        for other in folder.parent.iterdir():
            if other != folder:
                shutil.rmtree(other, ignore_errors=True)

    def _update(self, version: str) -> str:
        """Start as the version the config names, once that version has shown it can run."""
        if version == __version__:
            return ""
        result = self._versions.run(version, "agent", "check", "--repo", self._github.repo)
        if result.code != 0:
            log.warning("staying on %s: %s", __version__, _reason(result))
            return f" The agent stays on {__version__}, because {version} failed its check."
        self._versions.switch(version)
        self._new_version = True
        return f" The agent goes on as {version}."


def _version(folder: Path) -> str:
    """Only this one file is read here. The rest may need a newer hlctl."""
    path = folder / "hl.lock"
    try:
        return Lock.model_validate(yaml.safe_load(path.read_text(encoding="utf-8"))).hlctl
    except FileNotFoundError:
        raise ConfigError("hl.lock is missing, so the hlctl version is unknown") from None
    except (ValidationError, yaml.YAMLError):
        raise ConfigError("hl.lock is invalid") from None


def _reason(result: Result) -> str:
    return (result.error or result.output or f"exit code {result.code}").removeprefix("error: ")


def _summary(plan: PlanResult) -> str:
    if plan.empty:
        return "no changes"
    return "needs approval after merging" if plan.manual else "applies after merging"


def _names(plan: PlanResult) -> str:
    return ", ".join(plan.manual)


def _block(text: str) -> str:
    return f"````text\n{text[:4000]}\n````"
