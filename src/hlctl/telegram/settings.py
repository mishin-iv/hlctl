"""The one file hl-telegram reads. `hlctl telegram render` builds it."""

from pydantic import SecretStr, field_serializer

from hlctl.api.settings import Frozen, token_secret
from hlctl.errors import ConfigError
from hlctl.inventory.loader import Inventory
from hlctl.inventory.models import BotConfig
from hlctl.secrets.store import SecretStore


class BotSettings(Frozen):
    telegram_token: SecretStr
    api_token: SecretStr

    @field_serializer("telegram_token", "api_token", when_used="json")
    def _reveal(self, value: SecretStr) -> str:
        return value.get_secret_value()


class TelegramSettings(Frozen):
    api_url: str = "http://127.0.0.1:8091"
    public: BotSettings | None = None
    admin: BotSettings | None = None
    admins: list[int]
    texts: dict[str, str]


def build(inventory: Inventory, store: SecretStore) -> TelegramSettings:
    bots = inventory.bots
    if bots is None:
        raise ConfigError("telegram/: there is no TelegramBots file")

    def bot(config: BotConfig | None, client: str) -> BotSettings | None:
        if config is None:
            return None
        return BotSettings(
            telegram_token=SecretStr(store.get(config.token.ref)),
            api_token=SecretStr(store.get(token_secret(client))),
        )

    return TelegramSettings(
        public=bot(bots.public, "public-bot"),
        admin=bot(bots.admin, "admin-bot"),
        admins=inventory.admins,
        texts=inventory.texts,
    )
