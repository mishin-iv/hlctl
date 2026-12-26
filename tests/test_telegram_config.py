import json
import os
import time

import pytest

from hlctl.api import settings as api_settings
from hlctl.errors import ConfigError, HlctlError
from hlctl.inventory.loader import load
from hlctl.telegram import health, settings
from hlctl.telegram.settings import TelegramSettings

TEXTS = "telegram/texts/en.yaml"


@pytest.mark.parametrize(
    ("file", "old", "new", "message"),
    [
        (TEXTS, "  pending: Your", "  pendin: Your", "'pending' is missing"),
        (TEXTS, "  pending: Your", "  pendin: Your", "'pendin' is not used anywhere"),
        (TEXTS, "good_morning: Good", "good_evening: Good", "'good_morning' is missing"),
        (TEXTS, "{{ devices }}", "{{ device }}", "'device' is undefined"),
        (TEXTS, "{% endif %}", "", "Unexpected end of template"),
        (TEXTS, "</code>", "", "<code> is not closed"),
        (TEXTS, "Your access is ready.", "<h1>Ready</h1>", "does not support <h1>"),
        (TEXTS, "button_get: Get my link", f"button_get: {'x' * 65}", "65 characters"),
        (TEXTS, "button_get: Get my link", "button_get: <b>Get</b>", "must be plain text"),
        (TEXTS, "approved: Your access is ready.", 'approved: " "', "'approved': is empty"),
        ("telegram/bots.yaml", "language: en", "language: ru", "no texts in 'ru'"),
        ("telegram/bots.yaml", "admin:", "# admin:", "the admin bot is not in TelegramBots"),
    ],
)
def test_text_mistakes_are_caught(config, file, old, new, message):
    path = config / file
    path.write_text(path.read_text().replace(old, new))
    with pytest.raises(ConfigError) as error:
        load(config)
    assert message in str(error.value)


def test_admin_bot_alone_needs_only_scheduled_texts(config):
    bots = config / "telegram" / "bots.yaml"
    bots.write_text(bots.read_text().replace("public:", "# public:"))
    (config / TEXTS).write_text(
        "apiVersion: hl/v1\nkind: Texts\nlanguage: en\ntexts:\n  good_morning: Hi\n"
    )
    inventory = load(config)
    assert inventory.bots.public is None
    assert inventory.texts == {"good_morning": "Hi"}


def test_settings_file(config, store, tmp_path):
    api_settings.build(load(config), store)  # makes the hl-api tokens
    store.put("kv/platform/telegram/public-token", "1:public-secret")
    store.put("kv/platform/telegram/admin-token", "2:admin-secret")
    built = settings.build(load(config), store)
    assert "secret" not in repr(built)
    path = tmp_path / "bots.json"
    api_settings.write(built, path, None)
    assert path.stat().st_mode & 0o777 == 0o400
    assert json.loads(path.read_text())["public"]["telegram_token"] == "1:public-secret"
    again = api_settings.read(path, TelegramSettings)
    assert again == built
    assert again.admins == [100000001]


def test_health(config, store, tmp_path):
    test_settings_file(config, store, tmp_path)
    built = api_settings.read(tmp_path / "bots.json", TelegramSettings)
    (tmp_path / "hl-telegram-public.alive").touch()
    with pytest.raises(HlctlError, match="admin bot"):
        health.check_health(built, tmp_path)
    admin = tmp_path / "hl-telegram-admin.alive"
    admin.touch()
    health.check_health(built, tmp_path)
    old = time.time() - 600
    os.utime(admin, (old, old))
    with pytest.raises(HlctlError, match="admin bot"):
        health.check_health(built, tmp_path)
