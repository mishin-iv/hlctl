"""The one file hl-web reads. `hlctl web render` builds it."""

from pydantic import SecretStr, field_serializer

from hlctl.api.settings import Frozen, token_secret
from hlctl.secrets.store import SecretStore


class WebSettings(Frozen):
    api_url: str = "http://127.0.0.1:8091"
    api_token: SecretStr

    @field_serializer("api_token", when_used="json")
    def _reveal(self, value: SecretStr) -> str:
        return value.get_secret_value()


def build(store: SecretStore) -> WebSettings:
    return WebSettings(api_token=SecretStr(store.get(token_secret("web"))))
