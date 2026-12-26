"""The `hlctl` command."""

import sys
from pathlib import Path
from typing import Annotated, Any

import typer

from hlctl import __version__
from hlctl.api import backup as api_backup
from hlctl.api import settings as api_settings
from hlctl.cli.client import ApiClient
from hlctl.errors import HlctlError
from hlctl.format import size
from hlctl.inventory.loader import load
from hlctl.inventory.models import GenerateSpec
from hlctl.secrets.store import DEFAULT_ROOT, SecretStore
from hlctl.vpn import geo
from hlctl.vpn.xhttp import xray_config

app = typer.Typer(no_args_is_help=True, help="Homelab as code.", pretty_exceptions_enable=False)
secret_app = typer.Typer(no_args_is_help=True, help="Manage the local secret store.")
api_app = typer.Typer(no_args_is_help=True, help="Run and maintain hl-api.")
vpn_app = typer.Typer(no_args_is_help=True, help="VPN people, subscriptions and statistics.")
app.add_typer(secret_app, name="secret")
app.add_typer(api_app, name="api")
app.add_typer(vpn_app, name="vpn")
telegram_app = typer.Typer(no_args_is_help=True, help="Run the Telegram bots.")
app.add_typer(telegram_app, name="telegram")

ConfigDir = Annotated[
    Path, typer.Option("--config", "-c", envvar="HL_CONFIG", help="Path of the config repo.")
]
SecretsDir = Annotated[Path, typer.Option("--secrets", envvar="HL_SECRETS")]
Who = Annotated[str, typer.Argument(help="Person ID, @username, Telegram ID or part of a name.")]


@app.command()
def version() -> None:
    """Show the version."""
    typer.echo(__version__)


@app.command()
def validate(config: ConfigDir = Path()) -> None:
    """Check a config repo."""
    inventory = load(config)
    typer.echo(f"OK: {inventory.site.domain}, {len(inventory.people)} people")


# Secrets


@secret_app.command("set")
def secret_set(path: str, secrets: SecretsDir = DEFAULT_ROOT) -> None:
    """Store a secret. The value comes from stdin or a hidden prompt, never an argument."""
    if sys.stdin.isatty():
        value = typer.prompt("Value", hide_input=True)
    else:
        value = sys.stdin.read().rstrip("\n")
    typer.echo(f"{path}: version {SecretStore(secrets).put(path, value)}")


@secret_app.command("generate")
def secret_generate(path: str, length: int = 32, secrets: SecretsDir = DEFAULT_ROOT) -> None:
    """Store a new random value without showing it."""
    from hlctl.secrets.store import generate

    value = generate(GenerateSpec(kind="token", length=length))
    typer.echo(f"{path}: version {SecretStore(secrets).put(path, value)}")


@secret_app.command("list")
def secret_list(secrets: SecretsDir = DEFAULT_ROOT) -> None:
    """List secret names (never values)."""
    for name in SecretStore(secrets).names():
        typer.echo(name)


# hl-api


@api_app.command("render")
def api_render(
    out: Annotated[Path, typer.Option(help="Settings file to write.")],
    config: ConfigDir = Path(),
    secrets: SecretsDir = DEFAULT_ROOT,
    owner: Annotated[int | None, typer.Option(help="UID that may read the file.")] = None,
) -> None:
    """Combine config and secrets into the settings file of hl-api."""
    api_settings.write(api_settings.build(load(config), SecretStore(secrets)), out, owner)
    typer.echo(f"wrote {out}")


@api_app.command("serve")
def api_serve(
    settings: Annotated[Path, typer.Option(envvar="HL_API_SETTINGS")],
    data: Annotated[Path, typer.Option(envvar="HL_API_DATA")],
    geo_dir: Annotated[Path, typer.Option(envvar="HL_API_GEO")],
    public_port: int = 8090,
    private_port: int = 8091,
) -> None:
    """Run hl-api in the foreground (loopback only)."""
    from hlctl.api.serve import serve

    serve(
        api_settings.read(settings, api_settings.ApiSettings),
        data,
        geo_dir,
        public_port,
        private_port,
    )


@api_app.command("backup")
def api_backup_command(
    database: Annotated[Path, typer.Option()],
    to: Annotated[Path, typer.Option()],
    keep: Annotated[int, typer.Option(min=1)] = 7,
) -> None:
    """Copy the live database and keep the newest copies."""
    typer.echo(f"wrote {api_backup.backup(database, to, keep)}")


# Telegram


@telegram_app.command("render")
def telegram_render(
    out: Annotated[Path, typer.Option(help="Settings file to write.")],
    config: ConfigDir = Path(),
    secrets: SecretsDir = DEFAULT_ROOT,
    owner: Annotated[int | None, typer.Option(help="UID that may read the file.")] = None,
) -> None:
    """Combine config, texts and secrets into the settings file of the bots."""
    from hlctl.telegram import settings

    api_settings.write(settings.build(load(config), SecretStore(secrets)), out, owner)
    typer.echo(f"wrote {out}")


@telegram_app.command("run")
def telegram_run(
    settings: Annotated[Path, typer.Option(envvar="HL_TELEGRAM_SETTINGS")],
    alive: Annotated[Path, typer.Option(help="Folder for the health files.")] = Path("/tmp"),  # noqa: S108
) -> None:
    """Run the configured bots in the foreground."""
    from hlctl.telegram.run import run
    from hlctl.telegram.settings import TelegramSettings

    run(api_settings.read(settings, TelegramSettings), alive)


@telegram_app.command("health")
def telegram_health(
    settings: Annotated[Path, typer.Option(envvar="HL_TELEGRAM_SETTINGS")],
    alive: Annotated[Path, typer.Option()] = Path("/tmp"),  # noqa: S108
) -> None:
    """Exit with an error if a bot has not reached hl-api lately."""
    from hlctl.telegram.health import check_health
    from hlctl.telegram.settings import TelegramSettings

    check_health(api_settings.read(settings, TelegramSettings), alive)
    typer.echo("ok")


# VPN


@vpn_app.callback()
def vpn_options(
    ctx: typer.Context,
    api_url: Annotated[str, typer.Option(envvar="HL_API_URL")] = "http://127.0.0.1:8091",
    token: Annotated[
        str | None, typer.Option(envvar="HL_API_TOKEN", help="Default: from the secret store.")
    ] = None,
    secrets: SecretsDir = DEFAULT_ROOT,
) -> None:
    def connect() -> ApiClient:
        value = token or SecretStore(secrets).get(api_settings.token_secret("cli"))
        return ApiClient(api_url, value)

    ctx.obj = connect


def _find(api: ApiClient, who: str) -> dict[str, Any]:
    if who.isdigit() and len(who) < 6:
        return api.call("GET", f"/v1/vpn/people/{who}")
    found: list[dict[str, Any]] = api.call("GET", "/v1/vpn/people", params={"q": who})
    name = who.removeprefix("@").lower()
    exact = [p for p in found if (p["username"] or "").lower() == name]
    match exact or found:
        case [one]:
            return one
        case []:
            raise HlctlError(f"nobody matches {who!r}")
        case many:
            names = ", ".join(f"{p['id']}={_name(p)}" for p in many[:10])
            raise HlctlError(f"{who!r} matches several people: {names}")


def _name(person: dict[str, Any]) -> str:
    return f"@{person['username']}" if person["username"] else person["display_name"] or "?"


def _show_access(access: dict[str, Any]) -> None:
    typer.echo(access["url"] or f"no subscription (status: {access['status']})")


@vpn_app.command("people")
def vpn_people(
    ctx: typer.Context,
    query: Annotated[str, typer.Argument()] = "",
    status: Annotated[str | None, typer.Option(help="pending, active or disabled")] = None,
) -> None:
    """List people with this month's traffic."""
    params = {"q": query} | ({"status": status} if status else {})
    for p in ctx.obj().call("GET", "/v1/vpn/people", params=params):
        keys = "+".join(
            k for k, on in (("new", p["has_subscription"]), ("old", p["has_legacy_key"])) if on
        )
        month = size(p["month"]["up"] + p["month"]["down"])
        typer.echo(f"{p['id']:>4}  {_name(p):<32} {p['status']:<9} {keys or '-':<8} {month:>9}")


@vpn_app.command("show")
def vpn_show(ctx: typer.Context, who: Who, days: int = 14) -> None:
    """Show one person and their daily traffic."""
    api = ctx.obj()
    person = _find(api, who)
    for key, value in person.items():
        typer.echo(f"{key}: {value}")
    for row in api.call("GET", f"/v1/vpn/people/{person['id']}/traffic", params={"days": days}):
        typer.echo(f"  {row['day']}  up {size(row['up']):>9}  down {size(row['down']):>9}")


@vpn_app.command("add")
def vpn_add(
    ctx: typer.Context,
    name: str,
    telegram_id: Annotated[int | None, typer.Option()] = None,
    username: Annotated[str | None, typer.Option()] = None,
) -> None:
    """Create a person with a subscription and print the link."""
    api = ctx.obj()
    body = {"name": name, "telegram_id": telegram_id, "username": username}
    person = api.call("POST", "/v1/vpn/people", json=body)
    _show_access(api.call("GET", f"/v1/vpn/people/{person['id']}/access"))


@vpn_app.command("activate")
def vpn_activate(ctx: typer.Context, who: Who) -> None:
    """Approve or re-enable someone, or give an old-key owner a subscription."""
    api = ctx.obj()
    _show_access(api.call("POST", f"/v1/vpn/people/{_find(api, who)['id']}/activate"))


@vpn_app.command("disable")
def vpn_disable(ctx: typer.Context, who: Who) -> None:
    """Switch off every key of a person, old and new."""
    api = ctx.obj()
    person = _find(api, who)
    typer.confirm(f"Disable {_name(person)}?", abort=True)
    api.call("POST", f"/v1/vpn/people/{person['id']}/disable")
    typer.echo("disabled")


@vpn_app.command("link")
def vpn_link(ctx: typer.Context, who: Who) -> None:
    """Print someone's subscription link."""
    api = ctx.obj()
    _show_access(api.call("GET", f"/v1/vpn/people/{_find(api, who)['id']}/access"))


@vpn_app.command("reset")
def vpn_reset(ctx: typer.Context, who: Who) -> None:
    """Replace a leaked link. The old one stops working at once."""
    api = ctx.obj()
    person = _find(api, who)
    typer.confirm(f"Replace the link of {_name(person)}?", abort=True)
    _show_access(api.call("POST", f"/v1/vpn/people/{person['id']}/reset"))


@vpn_app.command("migration")
def vpn_migration(ctx: typer.Context) -> None:
    """Show who still uses an old key (last 7 days)."""
    view = ctx.obj().call("GET", "/v1/vpn/migration")
    for title, key in (
        ("On a subscription", "migrated"),
        ("Still on the old key", "legacy_active"),
        ("No traffic", "idle"),
    ):
        typer.echo(f"{title}: {len(view[key])}")
        if key == "legacy_active" and view[key]:
            typer.echo("  " + ", ".join(view[key]))
    for name, usage in view["unowned_legacy"].items():
        typer.echo(f"Shared old key {name}: {size(usage['up'] + usage['down'])}")


@vpn_app.command("import-legacy")
def vpn_import_legacy(ctx: typer.Context) -> None:
    """Record the server's existing clients. Changes nothing on the server."""
    view = ctx.obj().call("POST", "/v1/vpn/legacy-import")
    typer.echo(f"{view['imported']} imported, {view['known']} known already")
    if view["unowned"]:
        typer.echo("Without an owner: " + ", ".join(view["unowned"]))


@vpn_app.command("render-xhttp")
def vpn_render_xhttp(
    out: Annotated[Path, typer.Option(help="Xray config to write.")],
    config: ConfigDir = Path(),
    secrets: SecretsDir = DEFAULT_ROOT,
    owner: Annotated[int | None, typer.Option(help="UID that may read the file.")] = None,
) -> None:
    """Write the config of the XHTTP test container."""
    api_settings.write(xray_config(load(config).vpn, SecretStore(secrets)), out, owner)
    typer.echo(f"wrote {out}")


@vpn_app.command("fetch-geo")
def vpn_fetch_geo(
    to: Annotated[Path, typer.Option(help="Folder that hl-api serves.")],
    config: ConfigDir = Path(),
) -> None:
    """Download the pinned geo files and check their hashes."""
    changed = geo.fetch(load(config).subscription.geo_files, to)
    typer.echo("updated: " + ", ".join(changed) if changed else "up to date")


def main() -> None:
    try:
        app()
    except HlctlError as exc:
        typer.echo(f"error: {exc}", err=True)
        raise SystemExit(1) from None
