"""Reports from the agent: tells the admins what is wrong, once, and passes on their answers."""

from collections.abc import Sequence
from datetime import datetime, timedelta

from sqlalchemy import Engine, select
from sqlalchemy.orm import Session

from hlctl.agent.views import (
    AlertView,
    ApplyResult,
    ApprovalView,
    HostView,
    Problem,
    Report,
    ReportAnswer,
    ServerStatus,
    ServiceView,
)
from hlctl.api.db import AgentReport, Alert, Approval, Event, now
from hlctl.errors import ConflictError, NotFoundError
from hlctl.telegram.outbox import put

REPEAT = timedelta(hours=4)
SILENCE = timedelta(minutes=20)  # longer than an apply that waits and goes back
FRESH = timedelta(minutes=5)
APPROVAL_REMINDER = timedelta(days=1)
SILENT = Problem(key="agent", text="The hlctl agent on the server is silent.")


class Watch:
    def __init__(self, engine: Engine, admins: Sequence[int] = ()) -> None:
        self._engine, self._admins = engine, admins
        # The agent's last look at the server. Kept in memory: a new one comes every minute.
        self.services: list[ServiceView] = []
        self.host: HostView | None = None
        self._reported: datetime | None = None

    @property
    def fresh(self) -> bool:
        """Whether `services` still says how it is now."""
        return self._reported is not None and now() - self._reported < FRESH

    # From the agent

    def report(self, report: Report) -> ReportAnswer:
        self.services, self.host, self._reported = report.services, report.host, now()
        with Session(self._engine) as db, db.begin():
            seen = db.get(AgentReport, 1) or AgentReport(id=1)
            seen.seen_at, seen.applied, seen.version = now(), report.applied, report.version
            db.add(seen)
            approval = self._waiting(db, report)
            self._alerts(db, self._reminder(report, approval) + report.problems)
            return ReportAnswer(approved=approval is not None and approval.approved_at is not None)

    def result(self, result: ApplyResult) -> None:
        with Session(self._engine) as db, db.begin():
            if result.topic == "address":
                last = select(Event.subject).where(Event.action == "address")
                if db.scalar(last.order_by(Event.id.desc()).limit(1)) != result.commit:
                    db.add(Event(actor="agent", action="address", subject=result.commit))
                    self._tell(db, "apply-result", {"ok": result.ok, "text": result.text})
                return
            done = "applied" if result.ok else "not-applied"
            if db.scalar(
                select(Event.id).where(Event.action == done, Event.subject == result.commit)
            ):
                return  # the agent repeats a result whose answer got lost
            db.add(Event(actor="agent", action=done, subject=result.commit))
            self._tell(db, "apply-result", {"ok": result.ok, "text": result.text})

    def tick(self) -> None:
        """Notice when the agent itself is gone. Its next report ends this alert."""
        with Session(self._engine) as db, db.begin():
            seen = db.get(AgentReport, 1)
            if seen is not None and now() - seen.seen_at > SILENCE:
                self._raise(db, SILENT)

    def _waiting(self, db: Session, report: Report) -> Approval | None:
        """The approval for exactly this plan. Another plan ends the ones before."""
        found: Approval | None = None
        for approval in db.scalars(select(Approval).where(Approval.closed_at.is_(None))):
            if report.waiting and (approval.commit, approval.plan) == (
                report.waiting.commit,
                report.waiting.plan,
            ):
                found = approval
            else:
                approval.closed_at = now()
        if report.waiting and found is None:
            found = Approval(**report.waiting.model_dump(), created_at=now())
            db.add(found)
            db.flush()
            self._tell(db, "approval", {"approval_id": found.id})
        return found

    @staticmethod
    def _reminder(report: Report, approval: Approval | None) -> list[Problem]:
        if (
            approval is None
            or approval.approved_at
            or now() - approval.created_at < (APPROVAL_REMINDER)
        ):
            return []
        text = f"A change is waiting for approval: {approval.names}. See /status."
        return [Problem(key="approval", text=text)]

    # Alerts

    def _alerts(self, db: Session, problems: list[Problem]) -> None:
        keys = {problem.key for problem in problems}
        for alert in db.scalars(select(Alert).where(Alert.key.not_in(keys))):
            self._tell(db, "alert-over", {"text": alert.text})
            db.delete(alert)
        for problem in problems:
            self._raise(db, problem)

    def _raise(self, db: Session, problem: Problem) -> None:
        moment = now()
        alert = db.scalar(select(Alert).where(Alert.key == problem.key))
        if alert is None:
            alert = Alert(key=problem.key, text=problem.text, since=moment, told_at=moment)
            db.add(alert)
            db.flush()
        else:
            alert.text = problem.text
            quiet = alert.muted or (alert.muted_until is not None and alert.muted_until > moment)
            if quiet or moment - alert.told_at < REPEAT:
                return
            alert.told_at = moment
        self._tell(db, "alert", {"alert_id": alert.id, "text": alert.text})

    def _tell(self, db: Session, kind: str, data: dict[str, object]) -> None:
        for admin in self._admins:
            # News that is a day old helps nobody.
            put(db, "admin", admin, kind, data, expires_at=now() + timedelta(days=1))

    # From the admins

    def mute(self, alert_id: int, hours: int | None) -> AlertView:
        with Session(self._engine) as db, db.begin():
            alert = db.get(Alert, alert_id)
            if alert is None:
                raise NotFoundError("this alert is over")
            alert.muted = hours is None
            alert.muted_until = now() + timedelta(hours=hours) if hours else None
            return self._alert(alert)

    def approval(self, approval_id: int) -> ApprovalView:
        with Session(self._engine) as db:
            return self._approval(self._get(db, approval_id))

    def approve(self, approval_id: int, actor: str) -> ApprovalView:
        with Session(self._engine) as db, db.begin():
            approval = self._get(db, approval_id)
            if approval.closed_at is not None:
                raise ConflictError("this change is not waiting any more")
            if approval.approved_at is None:
                approval.approved_at = now()
                db.add(Event(actor=actor, action="approved", subject=approval.commit))
            return self._approval(approval)

    def status(self) -> ServerStatus:
        with Session(self._engine) as db:
            seen = db.get(AgentReport, 1)
            waiting = db.scalar(
                select(Approval).where(Approval.closed_at.is_(None)).order_by(Approval.id.desc())
            )
            return ServerStatus(
                seen_at=seen.seen_at if seen else None,
                applied=seen.applied if seen else None,
                version=seen.version if seen else None,
                approval=self._approval(waiting) if waiting else None,
                alerts=[self._alert(a) for a in db.scalars(select(Alert).order_by(Alert.id))],
            )

    @staticmethod
    def _get(db: Session, approval_id: int) -> Approval:
        approval = db.get(Approval, approval_id)
        if approval is None:
            raise NotFoundError(f"no approval {approval_id}")
        return approval

    @staticmethod
    def _approval(row: Approval) -> ApprovalView:
        state = "gone" if row.closed_at else "approved" if row.approved_at else "waiting"
        return ApprovalView(
            id=row.id, commit=row.commit, names=row.names, text=row.text, state=state
        )

    @staticmethod
    def _alert(row: Alert) -> AlertView:
        muted = row.muted or (row.muted_until is not None and row.muted_until > now())
        return AlertView(id=row.id, text=row.text, since=row.since, muted=muted)
