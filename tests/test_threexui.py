import pytest

from hlctl.errors import BackendError, NotFoundError


def test_logs_in_once_and_again_after_the_session_expires(backend, panel):
    panel.seed("alice", up=5, down=7)
    (client,) = backend.list_clients()
    assert (client.email, client.up, client.down, client.enabled) == ("alice", 5, 7, True)
    backend.list_clients()
    assert panel.sessions == 1
    panel.valid_cookie = "3x-ui=other"
    backend.add_client("uuid-1", "p-1")
    assert panel.sessions == 2
    assert [c["email"] for c in panel.clients] == ["alice", "p-1"]


def test_update_keeps_the_other_fields(backend, panel):
    panel.seed("odd name/ö")
    panel.clients[0]["comment"] = "keep me"
    backend.set_enabled("odd name/ö", False)
    assert panel.clients[0]["enable"] is False
    assert panel.clients[0]["comment"] == "keep me"


@pytest.mark.parametrize(
    ("stored", "expected"), [("123", 123), (123, 123), ("", None), (0, None), ("@x", None)]
)
def test_telegram_id_forms(backend, panel, stored, expected):
    panel.seed("a", tg=stored)
    assert backend.list_clients()[0].telegram_id == expected


def test_errors(backend, panel):
    with pytest.raises(NotFoundError):
        backend.set_enabled("ghost", False)
    panel.fail_next = True
    with pytest.raises(BackendError, match="Something went wrong"):
        backend.list_clients()
    panel.down = True
    with pytest.raises(BackendError, match="unreachable"):
        backend.list_clients()
