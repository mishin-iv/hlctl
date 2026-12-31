import pytest

from hlctl.errors import ConfigError, SecretError
from hlctl.inventory.loader import load
from hlctl.inventory.models import GenerateSpec


def test_demo_config_is_valid(config):
    inventory = load(config)
    assert inventory.site.domain == "example.org"
    assert inventory.subscription.title == "Demo VPN"


def test_all_problems_are_reported_together(config):
    (config / "people" / "bad.yaml").write_text(
        "apiVersion: hl/v1\nkind: Person\nname: Bad Name\ntelegram_id: 5\nextra: 1\n"
    )
    (config / "nodes" / "pi0.yaml").write_text("apiVersion: hl/v1\nkind: [")
    with pytest.raises(ConfigError) as error:
        load(config)
    assert "bad.yaml: Person.name" in str(error.value) or "bad.yaml: name" in str(error.value)
    assert "extra" in str(error.value)
    assert "pi0.yaml" in str(error.value)


@pytest.mark.parametrize(
    ("file", "old", "new", "message"),
    [
        ("vpn/xray.yaml", "node: pi0", "node: pi9", "'pi9' is not in nodes/"),
        ("people/alex.yaml", "[admins]", "[]", "at least one person"),
        ("vpn/subscription.yaml", "title: Demo VPN", f"title: {'x' * 26}", "25 characters"),
        ("vpn/xray.yaml", "kv/platform/vpn/reality-short-id", "../../etc/passwd", "kv/<area>"),
        ("ingress.yaml", "files.example.org", "www.example.org", "already leads to the website"),
        ("ingress.yaml", "{to: ", "{passthrough: 127.0.0.1:1, to: ", "either to or passthrough"),
        ("ingress.yaml", "http://127.0.0.1:3923", "https://127.0.0.1:3923", "routes"),
        ("telegram/schedules.yaml", "0 7 * * *", "0 25 * * *", "not a valid cron"),
        ("telegram/schedules.yaml", "0 7 * * *", "* * * * * *", "five fields"),
        ("telegram/schedules.yaml", "to: alex", "to: sam", "'sam' is not in people/"),
    ],
)
def test_mistakes_are_caught(config, file, old, new, message):
    path = config / file
    path.write_text(path.read_text().replace(old, new))
    with pytest.raises(ConfigError, match=message):
        load(config)


def test_secret_versions_and_permissions(store):
    assert store.put("kv/a/b", "one") == 1
    assert store.put("kv/a/b", "two") == 2
    assert store.get("kv/a/b") == "two"
    assert (store.root / "kv/a/b.v1").read_text() == "one"
    assert (store.root / "kv/a/b.v2").stat().st_mode & 0o777 == 0o400
    assert "kv/a/b" in store.names()


def test_generated_secret_is_kept(store):
    spec = GenerateSpec(kind="path", length=16)
    first = store.ensure("kv/x", spec)
    assert len(first) == 16
    assert first.isalnum()
    assert store.ensure("kv/x", spec) == first


def test_missing_or_bad_secret(store):
    with pytest.raises(SecretError, match="not set"):
        store.get("kv/nope")
    with pytest.raises(SecretError, match="bad secret path"):
        store.get("kv/../../etc/passwd")
