"""The engine against a real Docker, with a throwaway container."""

import os

import pytest

from hlctl.engine import engine as engine_module
from hlctl.engine.docker import Docker
from hlctl.engine.engine import ApplyError, Engine
from hlctl.engine.host import Host
from hlctl.engine.render import CONFIG_HASH, File, Project, Render, compose_path

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(not os.environ.get("HLCTL_TEST_DOCKER"), reason="HLCTL_TEST_DOCKER unset"),
]
NAME = "hl-test-engine"
COMPOSE = """\
name: hl-test-engine
services:
  test:
    image: busybox:1.37
    container_name: hl-test-engine
    command: [sh, -c, "trap exit TERM; while :; do sleep 1; done"]
    volumes: ["SETTINGS:/settings:ro"]
    healthcheck: {test: ["CMD", "grep", "-q", "good", "/settings/x"], interval: 1s, retries: 2}
    labels: {hl.project: hl-test-engine, hl.config: "CONFIG"}
"""


def wanted(host, text):
    settings = f"/run/{NAME}/x"
    compose = COMPOSE.replace("SETTINGS", str(host.path(settings).parent))
    files = [
        File(path=settings, text=text, mode=0o444),
        File(path=compose_path(NAME), text=compose.replace("CONFIG", CONFIG_HASH)),
    ]
    return Render(projects=[Project(name=NAME, files=files)])


def test_start_change_break_and_stop(tmp_path, store, monkeypatch):
    monkeypatch.setattr(engine_module, "HEALTH_TIMEOUT", 60)
    host, docker = Host(tmp_path), Docker()
    engine = Engine(store, docker, host)
    try:
        engine.apply(wanted(host, "good 1"))
        (first,) = docker.containers(NAME)
        assert (first.project, first.health) == (NAME, "healthy")
        assert engine.plan(wanted(host, "good 1")).empty

        engine.apply(wanted(host, "good 2"))
        (second,) = docker.containers(NAME)
        assert second.config != first.config

        with pytest.raises(ApplyError, match="is unhealthy; the server is back as it was"):
            engine.apply(wanted(host, "bad"))
        (after,) = docker.containers(NAME)
        assert (after.config, after.health) == (second.config, "healthy")
        assert engine.drift().empty

        docker.stop(host.path(compose_path(NAME)))
        assert [p.action for p in engine.drift().projects] == ["start"]
        engine.apply(wanted(host, "good 2"))
        assert engine.drift().empty

        engine.apply(Render(projects=[]))
        assert docker.containers(NAME) == []
    finally:
        docker.down(NAME)
