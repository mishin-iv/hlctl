import json
from threading import Event

import pytest
from fastapi.testclient import TestClient
from typer.testing import CliRunner

from hlctl.api import settings as api_settings
from hlctl.api.private import create_private_app
from hlctl.cli import client, main

runner = CliRunner()


@pytest.fixture
def run(settings, service, outbox, watch, store, monkeypatch):
    app = create_private_app(service, outbox, watch, settings.tokens, Event())

    def connect(self, url, token):
        self._http = TestClient(app, headers={"authorization": f"Bearer {token}"})

    monkeypatch.setattr(client.ApiClient, "__init__", connect)

    def call(*args, **kwargs):
        return runner.invoke(main.app, ["vpn", "--secrets", str(store.root), *args], **kwargs)

    return call


def test_first_day(run, panel):
    panel.seed("alice")
    panel.seed("None")
    assert "Without an owner: None" in run("import-legacy").output
    link = run("activate", "@alice").output.strip()
    assert link.startswith("https://example.org/pfx/")
    assert run("link", "alice").output.strip() == link
    listing = run("people").output
    assert "@alice" in listing
    assert "new+old" in listing
    assert "No traffic: 1" in run("migration").output
    assert run("disable", "alice", input="n\n").exit_code == 1
    assert panel.by_email("alice")["enable"] is True
    assert run("disable", "alice", input="y\n").exit_code == 0
    assert panel.by_email("alice")["enable"] is False
    assert "status: disabled" in run("show", "alice").output


def test_validate_render_and_errors(config, store, tmp_path, capsys, monkeypatch):
    assert "OK: example.org" in runner.invoke(main.app, ["validate", "-c", str(config)]).output
    out = tmp_path / "api.json"
    args = ["api", "render", "-c", str(config), "--secrets", str(store.root), "--out", str(out)]
    assert runner.invoke(main.app, args).exit_code == 0
    assert json.loads(out.read_text())["subscription"]["title"] == "Demo VPN"
    assert store.get(api_settings.PREFIX_SECRET) in out.read_text()

    monkeypatch.setattr("sys.argv", ["hlctl", "validate", "-c", str(tmp_path)])
    with pytest.raises(SystemExit) as stop:
        main.main()
    assert stop.value.code == 1
    assert "site.yaml: not found" in capsys.readouterr().err


def test_block_ads(run, service):
    service.add_person("Ann", 1, "ann", "cli")
    assert "not set up" in str(run("block-ads", "@ann").exception)
    service._ad_blocking = True
    assert run("block-ads", "@ann").output.strip() == "@ann: ads blocked"
    assert run("block-ads", "@ann", "--off").output.strip() == "@ann: ads not blocked"
