"""The one file hl-web reads. `hlctl web render` builds it."""

from pydantic import SecretStr, field_serializer

from hlctl.api.settings import Frozen, token_secret
from hlctl.inventory.models import Web
from hlctl.secrets.store import SecretStore


class WebSettings(Frozen):
    api_url: str = "http://127.0.0.1:8091"
    api_token: SecretStr
    grafana: str | None = None

    @field_serializer("api_token", when_used="json")
    def _reveal(self, value: SecretStr) -> str:
        return value.get_secret_value()


def build(web: Web, store: SecretStore) -> WebSettings:
    token = SecretStr(store.get(token_secret("web")))
    return WebSettings(api_token=token, grafana=web.grafana)
