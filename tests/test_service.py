from datetime import timedelta

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from hlctl.api import db as models
from hlctl.errors import BackendError, ConflictError


def token_of(access):
    return access.url.rsplit("/", 1)[1]


def test_unknown_person_waits_for_approval(service, panel):
    first = service.request_access(10, "New_User", "New")
    assert (first.status, first.url) == ("pending", None)
    assert service.request_access(10, "New_User", "New").status == "pending"
    assert panel.clients == []

    (waiting,) = service.people(status="pending")
    approved = service.activate(waiting.id, "admin-bot")
    assert approved.created
    assert len(token_of(approved)) == 22
    assert len(panel.clients) == 1
    again = service.request_access(10, "New_User", "New")
    assert again.url == approved.url
    assert not again.created


def test_old_key_owner_switches_without_approval(service, panel):
    panel.seed("Alice", up=1000, down=2000)
    result = service.import_legacy("cli")
    assert (result.imported, result.unowned) == (1, [])
    access = service.request_access(11, "alice", "Alice")
    assert access.status == "active"
    assert access.migrating
    assert panel.clients[0]["email"] == "Alice"
    assert panel.by_email("Alice")["enable"] is True
    assert len(service.people()) == 1


def test_shared_key_gives_nobody_access(service, panel):
    panel.seed("None")
    assert service.import_legacy("cli").unowned == ["None"]
    assert service.request_access(12, None, "No Username").status == "pending"
    assert service.request_access(13, "none", "Clever").status == "pending"


def test_a_claimed_old_key_cant_be_claimed_twice(service, panel):
    panel.seed("bob")
    service.import_legacy("cli")
    assert service.request_access(20, "bob", "Bob").status == "active"
    assert service.request_access(21, "bob", "Other").status == "pending"


def test_pending_person_who_sets_the_old_username_is_merged(service, panel):
    panel.seed("carol")
    service.import_legacy("cli")
    assert service.request_access(30, None, "Carol").status == "pending"
    access = service.request_access(30, "carol", "Carol")
    assert access.status == "active"
    assert access.migrating
    assert len(service.people()) == 1


def test_disabled_old_key_stays_disabled(service, panel):
    panel.seed("dave", enabled=False)
    service.import_legacy("cli")
    access = service.request_access(40, "dave", "Dave")
    assert (access.status, access.url) == ("disabled", None)
    assert len(panel.clients) == 1


def test_import_twice_and_own_clients(service, panel):
    panel.seed("erin")
    service.import_legacy("cli")
    service.add_person("Frank", 50, None, "cli")
    result = service.import_legacy("cli")
    assert (result.imported, result.known) == (0, 2)


def test_disable_covers_old_and_new_keys(service, panel):
    panel.seed("gina")
    service.import_legacy("cli")
    service.request_access(60, "gina", "Gina")
    person = service.own_access(60)
    service.disable(person.id, "admin-bot")
    assert [c["enable"] for c in panel.clients] == [False, False]
    assert service.request_access(60, "gina", "Gina").url is None
    service.activate(person.id, "admin-bot")
    assert [c["enable"] for c in panel.clients] == [True, True]


def test_reset_replaces_uuid_and_token(service, panel):
    service.add_person("Hugo", 70, None, "cli")
    before = service.request_access(70, None, "Hugo")
    old_uuid = panel.clients[0]["id"]
    after = service.reset_own(70)
    assert after.url != before.url
    assert len(panel.clients) == 1
    assert panel.clients[0]["id"] != old_uuid
    assert service.fetch(token_of(before), "", None) is None
    assert service.fetch(token_of(after), "", None).uuid == panel.clients[0]["id"]


def test_backend_failure_leaves_nothing_behind(service, panel):
    panel.fail_next = True
    with pytest.raises(BackendError):
        service.add_person("Ivy", 80, None, "cli")
    assert service.people() == []
    service.add_person("Ivy", 80, None, "cli")
    with pytest.raises(ConflictError):
        service.add_person("Ivy", 80, None, "cli")


def test_config_people_need_no_approval(service):
    service.request_access(90, "early", "Early")
    service.sync_config_people([(90, "early"), (91, "admin")])
    assert service.request_access(90, "early", "Early").status == "active"
    assert service.request_access(91, "admin", "Admin").status == "active"


def test_traffic_is_counted_from_the_import_on(service, panel):
    panel.seed("jack", up=1000, down=5000)
    service.import_legacy("cli")
    assert service.record_traffic() == 0
    panel.traffic["jack"] = [1100, 5500]
    service.record_traffic()
    panel.traffic["jack"] = [30, 40]  # the server's counter was reset
    service.record_traffic()
    (person,) = service.people()
    assert (person.month.up, person.month.down) == (130, 540)
    (day,) = service.daily(person.id, 7)
    assert (day.up, day.down) == (130, 540)


def test_migration_status(service, panel, engine):
    for name in ("kate", "liam", "mona", "None"):
        panel.seed(name)
    service.import_legacy("cli")
    service.request_access(100, "kate", "Kate")
    new_tag = panel.clients[-1]["email"]
    panel.traffic |= {"kate": [1, 1], new_tag: [1, 1], "liam": [1, 1], "None": [3, 4]}
    service.record_traffic()
    view = service.migration()
    assert view.migrated == ["@kate"]
    assert view.legacy_active == ["@liam"]
    assert view.idle == ["@mona"]
    assert view.unowned_legacy["None"].down == 4

    with Session(engine) as db, db.begin():
        for row in db.scalars(select(models.Traffic)):
            row.day -= timedelta(days=9)
    assert service.migration().migrated == []


def test_events_hold_no_secrets(service, panel, engine):
    access = service.request_access(110, "nick", "Nick")
    service.activate(service.own_access(110).id, "cli")
    access = service.reset_own(110)
    with Session(engine) as db:
        text = " ".join(
            f"{e.actor} {e.action} {e.detail}" for e in db.scalars(select(models.Event))
        )
    assert "reset" in text
    assert token_of(access) not in text
    assert panel.clients[0]["id"] not in text
