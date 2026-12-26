"""Contract check against a real, throwaway Xray (Linux only):

docker run -d --rm --name xray-test --network host \\
    -v $PWD/tests/xray-test.json:/c.json:ro ghcr.io/xtls/xray-core:26.12.22 run -c /c.json
HLCTL_TEST_XRAY=unix-abstract:hl-xray-test uv run pytest tests/test_xray_real.py
"""

import os

import pytest

from hlctl.errors import BackendError
from hlctl.vpn.xray_api import XrayServer, sync

TARGETS = os.environ.get("HLCTL_TEST_XRAY", "").split()
ONE = "11111111-1111-4111-8111-111111111111"
TWO = "22222222-2222-4222-8222-222222222222"


@pytest.mark.skipif(not TARGETS, reason="HLCTL_TEST_XRAY is not set")
@pytest.mark.parametrize("target", TARGETS)
@pytest.mark.parametrize("flow", ["", "xtls-rprx-vision"])
def test_people_on_a_real_server(target, flow):
    server = XrayServer(target, "xhttp", flow)
    sync(server, {}, "p-")
    assert set(server.users()) == {"shared"}
    assert sync(server, {"p-1": ONE, "p-2": TWO}, "p-") == 2
    assert server.users()["p-1"] == ONE
    assert sync(server, {"p-1": ONE, "p-2": TWO}, "p-") == 0
    assert sync(server, {"p-1": TWO}, "p-") == 3
    assert {e: u for e, u in server.users().items() if e != "shared"} == {"p-1": TWO}
    assert isinstance(server.take_traffic(), dict)
    server.close()


def test_unreachable():
    with pytest.raises(BackendError, match=r"UNAVAILABLE|DEADLINE"):
        XrayServer("unix-abstract:hl-nobody-listens", "xhttp").users()
