import io
import json
import tarfile
from threading import Event

import httpx
import pytest
from typer.testing import CliRunner

from hlctl import __version__
from hlctl.agent import versions as versions_module
from hlctl.agent.agent import ATTEMPTS, Agent, Files
from hlctl.agent.github import GitHub
from hlctl.agent.versions import Result, Versions
from hlctl.agent.views import ReportAnswer
from hlctl.cli import main as cli
from hlctl.errors import ConflictError, HlctlError

REPO = "someone/config"
NOTHING = {"empty": True, "manual": [], "markdown": "No changes."}
CHANGE = {"empty": False, "manual": [], "markdown": "- update x"}
VPN = {"empty": False, "manual": ["hl-xhttp"], "markdown": "- update hl-xhttp"}


def archive(files, top="repo-abc"):
    out = io.BytesIO()
    with tarfile.open(fileobj=out, mode="w:gz") as tar:
        for name, text in files.items():
            info = tarfile.TarInfo(f"{top}/{name}")
            info.size = len(text)
            tar.addfile(info, io.BytesIO(text.encode()))
    return out.getvalue()


class FakeGitHub:
    def __init__(self):
        self.main, self.pulls, self.merged = "m1", {}, {}
        self.files = {"hl.lock": f"apiVersion: hl/v1\nkind: Lock\nhlctl: {__version__}\n"}
        self.comments, self.statuses, self.down = {}, [], False

    def open(self, number, head, mergeable=True, repo=REPO):
        self.pulls[number] = {
            "number": number,
            "head": {"sha": head, "repo": {"full_name": repo}},
            "mergeable": mergeable,
            "merge_commit_sha": f"test-{head}",
        }

    def merge(self, number, commit):
        del self.pulls[number]
        self.main, self.merged[commit] = commit, number

    def __call__(self, request):
        assert request.headers["authorization"] == "Bearer token"
        if self.down:
            raise httpx.ConnectError("no route")
        path = request.url.path.removeprefix(f"/repos/{REPO}/").split("/")
        body = json.loads(request.content) if request.content else None
        match request.method, path:
            case "GET", ["commits", "main"]:
                return httpx.Response(200, json={"sha": self.main})
            case "GET", ["commits", commit, "pulls"]:
                found = [self.merged[commit]] if commit in self.merged else []
                return httpx.Response(200, json=[{"number": n, "merged_at": "x"} for n in found])
            case "GET", ["pulls"]:
                return httpx.Response(200, json=list(self.pulls.values()))
            case "GET", ["pulls", number]:
                return httpx.Response(200, json=self.pulls[int(number)])
            case "GET", ["tarball", _]:
                return httpx.Response(200, content=archive(self.files))
            case "GET", ["issues", number, "comments"]:
                found = self.comments.get(int(number), {})
                page = int(request.url.params["page"])
                rows = [{"id": i, "body": b} for i, b in found.items()][100 * (page - 1) :][:100]
                return httpx.Response(200, json=rows)
            case "POST", ["issues", number, "comments"]:
                found = self.comments.setdefault(int(number), {})
                found[int(number) * 1000 + len(found)] = body["body"]
                return httpx.Response(201, json={})
            case "PATCH", ["issues", "comments", comment]:
                self.comments[int(comment) // 1000][int(comment)] = body["body"]
                return httpx.Response(200, json={})
            case "POST", ["statuses", commit]:
                self.statuses.append((commit, body["context"], body["state"]))
                return httpx.Response(201, json={})
        return httpx.Response(404, json={})

    def said(self, number):
        return "\n".join(self.comments.get(number, {}).values())


class FakeMonitor:
    def __init__(self):
        self.problems, self.reports, self.results = [], [], []
        self.approved, self.api = False, True

    def look(self):
        return self.problems

    def services(self):
        return []

    def host(self):
        return None

    def report(self, report):
        self.reports.append(report)
        return ReportAnswer(approved=self.approved)

    def result(self, result):
        if self.api:
            self.results.append(result.text)
        return self.api


class FakeVersions:
    def __init__(self):
        self.plan, self.calls, self.switched = CHANGE, [], None
        self.apply = Result(0, '{"generation": 7}', "")
        self.check = Result(0, "ok", "")

    def run(self, version, *args):
        self.calls.append((version, args[0]))
        if args[0] == "plan":
            return (
                self.plan if isinstance(self.plan, Result) else Result(0, json.dumps(self.plan), "")
            )
        return self.apply if args[0] == "apply" else self.check

    def switch(self, version):
        self.switched = version

    @property
    def applies(self):
        return len([c for c in self.calls if c[1] == "apply"])


@pytest.fixture
def github():
    return FakeGitHub()


@pytest.fixture
def versions():
    return FakeVersions()


@pytest.fixture
def files(tmp_path):
    return Files(tmp_path)


@pytest.fixture
def monitor():
    return FakeMonitor()


@pytest.fixture
def start(github, versions, files, monitor):
    return lambda: Agent(
        GitHub(REPO, "token", httpx.MockTransport(github)), versions, files, monitor
    )


@pytest.fixture
def agent(start, versions):
    agent = start()
    agent.tick()
    versions.calls.clear()
    return agent


def test_plan_apply_and_report(agent, github, versions, files):
    github.open(5, "h1")
    agent.tick()
    assert "### Plan for h1\n\n- update x" in github.said(5)
    assert ("h1", "hlctl/plan", "success") in github.statuses
    assert versions.applies == 0
    agent.tick()
    assert len(versions.calls) == 1  # nothing new, so no new plan

    github.open(5, "h2")
    agent.tick()
    assert len(github.comments[5]) == 1
    assert "Plan for h2" in github.said(5)

    github.merge(5, "m2")
    agent.tick()
    assert "✅ Applied: generation 7." in github.said(5)
    assert github.statuses[-1] == ("m2", "hlctl/apply", "success")
    assert (files.config / "hl.lock").is_file()
    assert [p.name for p in (files.root / "commits").iterdir()] == ["m2"]


def test_plans_follow_main(agent, github, versions):
    github.open(5, "h1")
    agent.tick()
    github.main = "m2"
    agent.tick()
    assert [c[1] for c in versions.calls] == ["plan", "plan", "apply", "plan"]


def test_what_gets_no_plan(agent, github, versions):
    github.open(1, "h1", mergeable=None)
    github.open(2, "h2", repo="stranger/config")
    github.open(3, "h3", mergeable=False)
    agent.tick()
    assert versions.calls == []
    assert set(github.comments) == {3}
    assert "conflicts with `main`" in github.said(3)
    github.open(1, "h1")
    agent.tick()
    assert 1 in github.comments


def test_bad_config_is_explained(agent, github, versions):
    versions.plan = Result(1, "", "error: site.yaml: not found")
    github.open(5, "h1")
    agent.tick()
    assert "**The plan failed.**\n\n````text\nsite.yaml: not found" in github.said(5)
    assert github.statuses[-1] == ("h1", "hlctl/plan", "failure")
    github.files = {"README": "x"}
    github.open(5, "h2")
    agent.tick()
    assert "hl.lock is missing" in github.said(5)


def test_vpn_change_waits_for_a_yes(agent, github, versions, files):
    versions.plan = VPN
    github.open(5, "h1")
    agent.tick()
    assert "waits for approval**: hl-xhttp" in github.said(5)
    github.merge(5, "m2")
    agent.tick()
    agent.tick()
    assert versions.applies == 0
    assert "Waiting for approval: hl-xhttp" in github.said(5)
    assert github.statuses[-1] == ("m2", "hlctl/apply", "pending")

    files.approve()
    versions.plan = {**VPN, "markdown": "- something else"}
    agent.tick()
    assert versions.applies == 0  # the yes was for another plan
    assert "something else" in github.said(5)

    files.approve()
    agent.tick()
    assert versions.applies == 1
    with pytest.raises(ConflictError):
        files.approve()


def test_a_yes_from_the_bot(agent, versions, github, monitor):
    versions.plan = VPN
    github.main = "m2"
    agent.tick()
    assert agent.look() is False
    assert monitor.reports[-1].waiting.names == "hl-xhttp"
    monitor.approved = True
    assert agent.look() is True  # goes on at once
    versions.apply = Result(1, "", "error: timeout")
    agent.tick()
    assert versions.applies == 1
    assert agent.look() is False  # tried again, but not in a hurry
    versions.apply = Result(3, "", "error: broken; the server is back as it was")
    agent.tick()
    monitor.reports.clear()
    agent.look()
    assert monitor.reports[-1].waiting is None
    assert monitor.results[-1] == "m2 was not applied: broken; the server is back as it was"


def test_results_wait_for_hl_api(agent, start, github, monitor):
    agent.look()
    monitor.api, monitor.results = False, []
    for commit in ("m2", "m3"):
        github.main = commit
        agent.tick()
        agent.look()
    monitor.api = True
    start().look()
    assert monitor.results == ["Applied m2: generation 7.", "Applied m3: generation 7."]


def test_long_github_outage_is_reported(agent, github, monitor):
    github.down, rounds = True, []
    stop = Event()
    stop.wait = lambda _: rounds.append(1) or (len(rounds) == 16 and stop.set())
    agent.run(stop)
    counts = [len(r.problems) for r in monitor.reports]
    assert counts == [0] * 14 + [1, 1]


def test_undone_change_is_not_tried_again(agent, github, versions, files):
    versions.apply = Result(3, "", "error: hl-api is unhealthy; the server is back as it was")
    github.open(5, "h1")
    github.merge(5, "m2")
    agent.tick()
    agent.tick()
    assert versions.applies == 1
    assert "❌ Not applied.\n\n````text\nhl-api is unhealthy" in github.said(5)
    assert github.statuses[-1] == ("m2", "hlctl/apply", "failure")

    files.retry()
    versions.apply = Result(0, '{"generation": null}', "")
    agent.tick()
    assert "✅ Applied: nothing to change." in github.said(5)


def test_passing_problems_are_tried_again(agent, github, versions):
    versions.apply = Result(1, "", "error: docker pull: timeout")
    github.main = "m2"
    for _ in range(ATTEMPTS + 3):
        agent.tick()
    assert versions.applies == ATTEMPTS
    assert [s for s in github.statuses if s[0] == "m2"] == [("m2", "hlctl/apply", "failure")]


def test_state_survives_a_restart_and_github_outages(agent, start, github, versions):
    github.open(5, "h1")
    agent.tick()
    versions.calls.clear()
    github.down = True
    stop = Event()
    stop.wait = lambda _: stop.set()
    start().run(stop)  # logs the problem and goes on
    github.down = False
    start().tick()
    assert versions.calls == []


@pytest.mark.parametrize("works", [True, False])
def test_new_version_takes_over_only_if_it_works(agent, github, versions, works):
    github.files["hl.lock"] = "apiVersion: hl/v1\nkind: Lock\nhlctl: 9.9.9\n"
    versions.check = Result(0 if works else 1, "", "error: broken")
    github.open(5, "h1")
    github.merge(5, "m2")
    stop = Event()
    stop.wait = lambda _: stop.set()
    agent.run(stop)
    assert versions.calls == [("9.9.9", "plan"), ("9.9.9", "apply"), ("9.9.9", "agent")]
    assert versions.switched == ("9.9.9" if works else None)
    assert ("goes on as 9.9.9" if works else "failed its check") in github.said(5)


def test_comments_are_found_on_later_pages_and_cut(github):
    client = GitHub(REPO, "token", httpx.MockTransport(github))
    github.comments[5] = {5000 + i: "chat" for i in range(120)}
    client.comment(5, "plan", "one")
    client.comment(5, "plan", "x" * 70_000)
    assert len(github.comments[5]) == 121
    assert len(github.comments[5][5120]) < 65_000


def test_archives_stay_in_their_folder(github, tmp_path):
    client = GitHub(REPO, "token", httpx.MockTransport(github))
    github.files = {"../../evil": "x"}
    with pytest.raises(HlctlError, match="bad archive"):
        client.checkout("c", tmp_path / "a" / "b")
    assert not list(tmp_path.rglob("evil"))


def test_install_run_and_switch(tmp_path, monkeypatch):
    installs = []

    def download(http, url, target):
        installs.append(url)
        (target / ".venv/bin").mkdir(parents=True)
        command = target / ".venv/bin/hlctl"
        command.write_text('#!/bin/sh\necho "$@"; echo "error: no" >&2; exit 3\n')
        command.chmod(0o755)

    (tmp_path / "uv").write_text("#!/bin/sh\n[ ! -e fail ]\n")
    (tmp_path / "uv").chmod(0o755)
    monkeypatch.setenv("PATH", f"{tmp_path}:/usr/bin:/bin")
    monkeypatch.setattr(versions_module, "download", download)
    versions = Versions(tmp_path / "v")
    for version in ("1.0.0", "1.0.0", "1.1.0", "1.2.0", "1.3.0"):
        assert versions.run(version, "a", "b") == Result(3, "a b\n", "error: no")
        versions.switch(version)
    assert len(installs) == 4
    assert versions.link.resolve().name == "1.3.0"
    assert {p.name for p in versions.root.iterdir()} == {"current", "1.1.0", "1.2.0", "1.3.0"}


def test_cli(agent, github, versions, files):
    run = CliRunner().invoke
    at = ["--dir", str(files.root)]
    versions.plan = VPN
    github.main = "m2"
    agent.tick()
    assert "waiting for approval: m2" in run(cli.app, ["agent", "status", *at]).output
    assert run(cli.app, ["agent", "approve", *at], input="n\n").exit_code == 1
    agent.tick()
    assert versions.applies == 0
    assert run(cli.app, ["agent", "approve", *at], input="y\n").exit_code == 0
    agent.tick()
    assert "applied: m2" in run(cli.app, ["agent", "status", *at]).output
    assert run(cli.app, ["agent", "retry", *at]).exit_code == 0
    assert files.take_retry()
