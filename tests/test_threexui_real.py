"""Contract check against a real, throwaway 3x-ui v2.4.11 with default settings:

    docker run -d --rm --name 3x-ui-test -p 127.0.0.1:12053:2053 ghcr.io/mhsanaei/3x-ui:v2.4.11
    HLCTL_TEST_3XUI_URL=http://127.0.0.1:12053 uv run pytest -m integration

Never point it at a panel that is in use.
"""

import json
import os
from uuid import uuid4

import httpx
import pytest

from hlctl.errors import BackendError
from hlctl.vpn.threexui import Login, ThreexuiBackend

URL = os.environ.get("HLCTL_TEST_3XUI_URL")
pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(not URL, reason="HLCTL_TEST_3XUI_URL is not set"),
]


@pytest.fixture
def inbound_id():
    with httpx.Client(base_url=URL) as http:
        login = http.post("/login", data={"username": "admin", "password": "admin"})
        assert login.json()["success"]
        # Shaped like entries written by an older bot: tgId is text, not a number.
        legacy = {
            "id": "Old_User",
            "email": "Old_User",
            "flow": "",
            "enable": True,
            "tgId": "12345",
            "limitIp": 0,
            "totalGB": 0,
            "expiryTime": 0,
            "subId": "sub",
            "reset": 0,
        }
        answer = http.post(
            "/panel/api/inbounds/add",
            json={
                "enable": True,
                "port": 20000 + uuid4().int % 20000,
                "protocol": "vless",
                "settings": json.dumps({"clients": [legacy], "decryption": "none"}),
                "streamSettings": json.dumps({"network": "tcp", "security": "none"}),
                "sniffing": "{}",
            },
        ).json()
        assert answer["success"], answer
        number = answer["obj"]["id"]
        yield number
        http.post(f"/panel/api/inbounds/del/{number}")


def test_whole_life_of_a_client(inbound_id):
    backend = ThreexuiBackend(URL, inbound_id, Login("admin", "admin"), flow="xtls-rprx-vision")

    def state():
        return {c.email: (c.uuid, c.enabled) for c in backend.list_clients()}

    old, new, tag = str(uuid4()), str(uuid4()), f"p-{uuid4().hex[:8]}"
    backend.add_client(old, tag)
    with pytest.raises(BackendError, match="Duplicate"):
        backend.add_client(old, tag)
    assert state() == {"Old_User": ("Old_User", True), tag: (old, True)}
    backend.set_enabled(old, False)
    backend.set_enabled("Old_User", False)
    assert state() == {"Old_User": ("Old_User", False), tag: (old, False)}
    backend.set_enabled(old, True)
    backend.replace_uuid(old, new)
    assert state()[tag] == (new, True)

    assert {c.telegram_id for c in backend.list_clients()} == {12345, None}
    backend.set_enabled("Old_User", True)
    assert state() == {"Old_User": ("Old_User", True), tag: (new, True)}

    backend._http.cookies.clear()  # an expired session
    assert len(state()) == 2
    wrong = ThreexuiBackend(URL, inbound_id, Login("admin", "nope"), flow="")
    with pytest.raises(BackendError, match="login"):
        wrong.list_clients()
