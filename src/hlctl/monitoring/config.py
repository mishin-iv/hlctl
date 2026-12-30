"""The files VictoriaMetrics and Grafana read."""

import json
from typing import Any

import yaml

from hlctl.api.settings import token_secret
from hlctl.inventory.models import GenerateSpec, Monitoring
from hlctl.monitoring.dashboards import LIVE_SECONDS, all_dashboards
from hlctl.secrets.store import SecretStore

NAME = "hl-monitoring"
# Grafana takes it when it starts for the first time.
PASSWORD_SECRET = "kv/platform/grafana/admin-password"  # noqa: S105 (a path, not a secret)
VICTORIA, NODE, API = "127.0.0.1:8428", "127.0.0.1:9100", "127.0.0.1:8091"


def files(store: SecretStore, *, dns: bool) -> dict[str, str]:
    """By path below the folder that the containers see as /run/hl."""
    password = store.ensure(PASSWORD_SECRET, GenerateSpec(kind="token", length=32))
    found = {
        "victoria/scrape.yaml": _yaml(_scrape()),
        "victoria/token": store.get(token_secret("metrics")),
        "grafana/admin-password": password,
        "grafana/provisioning/datasources/victoria.yaml": _yaml(_source()),
        "grafana/provisioning/dashboards/hlctl.yaml": _yaml(_provider()),
    }
    for board in all_dashboards(dns=dns):
        text = json.dumps(board, indent=1, ensure_ascii=False) + "\n"
        found[f"grafana/dashboards/{board['uid']}.json"] = text
    return found


def retention(settings: Monitoring) -> str:
    return f"-retentionPeriod={settings.retention_days}d"


def _yaml(document: dict[str, Any]) -> str:
    return yaml.safe_dump(document, sort_keys=False)


def _scrape() -> dict[str, Any]:
    def job(name: str, target: str, **more: Any) -> dict[str, Any]:
        return {"job_name": name, "static_configs": [{"targets": [target]}], **more}

    return {
        "global": {"scrape_interval": f"{LIVE_SECONDS}s"},
        "scrape_configs": [
            job("node", NODE),
            # The agent reports once a minute.
            job("hl-api", API, scrape_interval="60s", bearer_token_file="/run/hl/token"),  # noqa: S106
            job(
                "hl-api-live",
                API,
                metrics_path="/metrics/live",
                bearer_token_file="/run/hl/token",  # noqa: S106
                # The name of the job that had these figures before, so the lines go on.
                metric_relabel_configs=[{"target_label": "job", "replacement": "hl-api"}],
            ),
            job("victoria", VICTORIA, scrape_interval="60s"),
        ],
    }


def _source() -> dict[str, Any]:
    return {
        "apiVersion": 1,
        "datasources": [
            {
                "name": "VictoriaMetrics",
                "uid": "victoria",
                "type": "prometheus",
                "access": "proxy",
                "url": f"http://{VICTORIA}",
                "isDefault": True,
                "editable": False,
                "jsonData": {"httpMethod": "POST", "timeInterval": "60s"},
            }
        ],
    }


def _provider() -> dict[str, Any]:
    return {
        "apiVersion": 1,
        "providers": [
            {
                "name": "hlctl",
                "type": "file",
                "allowUiUpdates": False,
                "options": {"path": "/run/hl/dashboards"},
            }
        ],
    }
