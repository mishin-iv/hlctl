"""The `hlctl` command."""

import json
import logging
import signal
import sys
from pathlib import Path
from threading import Event
from typing import Annotated, Any

import typer

from hlctl import __version__
from hlctl.agent.agent import Agent, Files
from hlctl.agent.github import GitHub
from hlctl.agent.monitor import Monitor
from hlctl.agent.versions import Versions
from hlctl.api import backup as api_backup
from hlctl.api import settings as api_settings
from hlctl.cli.client import ApiClient
from hlctl.engine.docker import Docker
from hlctl.engine.engine import Engine
from hlctl.engine.generations import Generation
from hlctl.engine.render import render
from hlctl.errors import ConfigError, HlctlError
from hlctl.format import size
from hlctl.ingress.address import Records, home_address
from hlctl.inventory.loader import load
from hlctl.inventory.models import GenerateSpec
from hlctl.secrets.store import DEFAULT_ROOT, SecretStore
from hlctl.vpn import geo
from hlctl.vpn.xray import tcp_config, xhttp_config

app = typer.Typer(no_args_is_help=True, help="Homelab as code.", pretty_exceptions_enable=False)
secret_app = typer.Typer(no_args_is_help=True, help="Manage the local secret store.")
api_app = typer.Typer(no_args_is_help=True, help="Run and maintain hl-api.")
vpn_app = typer.Typer(no_args_is_help=True, help="VPN people, subscriptions and statistics.")
app.add_typer(secret_app, name="secret")
app.add_typer(api_app, name="api")
app.add_typer(vpn_app, name="vpn")
telegram_app = typer.Typer(no_args_is_help=True, help="Run the Telegram bots.")
app.add_typer(telegram_app, name="telegram")
web_app = typer.Typer(no_args_is_help=True, help="Run the web interface.")
app.add_typer(web_app, name="web")
agent_app = typer.Typer(no_args_is_help=True, help="Follow the config repo on GitHub.")
app.add_typer(agent_app, name="agent")

ConfigDir = Annotated[
    Path, typer.Option("--config", "-c", envvar="HL_CONFIG", help="Path of the config repo.")
]
SecretsDir = Annotated[Path, typer.Option("--secrets", envvar="HL_SECRETS")]
AsJson = Annotated[bool, typer.Option("--json", help="For the agent.")]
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


# Files and containers


def _engine(secrets: Path) -> Engine:
    return Engine(SecretStore(secrets), Docker())


@app.command("render")
def render_command(
    config: ConfigDir = Path(),
    out: Annotated[Path | None, typer.Option(help="Write files here instead of a list.")] = None,
) -> None:
    """Show what the config describes. Secrets appear as placeholders."""
    for project in render(load(config)).projects:
        for file in project.files:
            typer.echo(file.path)
            if out is not None:
                target = out / file.path.lstrip("/")
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text(file.text, encoding="utf-8")


@app.command("plan")
def plan_command(
    config: ConfigDir = Path(), secrets: SecretsDir = DEFAULT_ROOT, as_json: AsJson = False
) -> None:
    """Compare the config with this server. Changes nothing."""
    plan = _engine(secrets).plan(render(load(config)))
    if as_json:
        view = {"empty": plan.empty, "manual": plan.manual, "markdown": plan.markdown()}
        typer.echo(json.dumps(view))
    else:
        typer.echo(plan.text())


@app.command("apply")
def apply_command(
    config: ConfigDir = Path(),
    secrets: SecretsDir = DEFAULT_ROOT,
    commit: Annotated[str | None, typer.Option(help="Recorded in the history.")] = None,
    yes: Annotated[bool, typer.Option("--yes", help="Don't ask.")] = False,
    as_json: AsJson = False,
) -> None:
    """Make this server match the config. Goes back by itself if a service doesn't start."""
    engine, wanted = _engine(secrets), render(load(config))
    if as_json:
        if not yes:
            raise HlctlError("--json needs --yes")
        generation = engine.apply(wanted, commit)
        typer.echo(json.dumps({"generation": generation.number if generation else None}))
        return
    plan = engine.plan(wanted)
    typer.echo(plan.text())
    if not (plan.empty or yes):
        typer.confirm("Apply?", abort=True)
    _applied(engine.apply(wanted, commit))


@app.command("address")
def address_command(config: ConfigDir = Path(), secrets: SecretsDir = DEFAULT_ROOT) -> None:
    """Show which DNS records the agent would move to the home address. Changes nothing."""
    inventory = load(config)
    if inventory.ingress is None or not inventory.ingress.follow_address:
        raise HlctlError("ingress.yaml has no follow_address")
    now = home_address()
    typer.echo(f"The home address is {now}.")
    token = SecretStore(secrets).get(inventory.ingress.cloudflare_token.ref)
    with Records(inventory.site.domain, token) as records:
        moves, problems = records.compare(inventory.ingress.follow_address, now)
    for line in [*map(str, moves), *problems.values()] or ["Every record is right."]:
        typer.echo(line)


@app.command("rollback")
def rollback_command(
    to: Annotated[int | None, typer.Option(help="Default: the generation before.")] = None,
    secrets: SecretsDir = DEFAULT_ROOT,
    yes: Annotated[bool, typer.Option("--yes", help="Don't ask.")] = False,
) -> None:
    """Apply an earlier generation again, with the secrets it had."""
    if not yes:
        typer.confirm(f"Go back to generation {to or 'before the last'}?", abort=True)
    _applied(_engine(secrets).rollback(to))


def _applied(generation: Generation | None) -> None:
    typer.echo(f"generation {generation.number}" if generation else "nothing to do")


@app.command("generations")
def generations_command(secrets: SecretsDir = DEFAULT_ROOT) -> None:
    """List what was applied and when."""
    history = _engine(secrets).generations
    for item in map(history.get, history.numbers()):
        back = f"  rollback to {item.rollback_of}" if item.rollback_of else ""
        commit = (item.commit or "-")[:12]
        typer.echo(f"{item.number:>4}  {item.created:%Y-%m-%d %H:%M}  {item.hlctl}  {commit}{back}")


@app.command("drift")
def drift_command(secrets: SecretsDir = DEFAULT_ROOT) -> None:
    """Show changes made outside hlctl. Exits with 2 if there are any."""
    engine = _engine(secrets)
    drift = engine.drift()
    typer.echo("No drift." if drift.empty else drift.text())
    if others := engine.unmanaged():
        typer.echo("Not managed by hlctl: " + ", ".join(others))
    if not drift.empty:
        raise typer.Exit(2)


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


# Web interface


@web_app.command("render")
def web_render(
    out: Annotated[Path, typer.Option(help="Settings file to write.")],
    config: ConfigDir = Path(),
    secrets: SecretsDir = DEFAULT_ROOT,
    owner: Annotated[int | None, typer.Option(help="UID that may read the file.")] = None,
) -> None:
    """Write the settings file of the web interface."""
    from hlctl.web import settings

    web = load(config).web
    if web is None:
        raise ConfigError("there is no web.yaml in the config")
    api_settings.write(settings.build(web, SecretStore(secrets)), out, owner)
    typer.echo(f"wrote {out}")


@web_app.command("run")
def web_run(
    settings: Annotated[Path, typer.Option(envvar="HL_WEB_SETTINGS")],
    port: Annotated[int, typer.Option()] = 8095,
) -> None:
    """Serve the web interface on loopback."""
    from hlctl.web.app import run
    from hlctl.web.settings import WebSettings

    run(api_settings.read(settings, WebSettings), port)


# Agent

Repo = Annotated[str, typer.Option(envvar="HL_AGENT_REPO", help="owner/name of the config repo.")]
AgentDir = Annotated[Path, typer.Option("--dir", envvar="HL_AGENT_DIR")]
AGENT_DIR = Path("/var/lib/hl/agent")
VERSIONS_DIR = Path("/var/lib/hl/hlctl")
AGENT_TOKEN = "kv/platform/github/agent-token"  # noqa: S105 (a path, not a secret)


def _github(repo: str, secrets: Path) -> GitHub:
    return GitHub(repo, SecretStore(secrets).get(AGENT_TOKEN))


@agent_app.command("run")
def agent_run(repo: Repo, folder: AgentDir = AGENT_DIR, secrets: SecretsDir = DEFAULT_ROOT) -> None:
    """Plan pull requests and apply what is merged, until stopped."""
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    stop = Event()

    def end(number: int, frame: object) -> None:
        stop.set()

    signal.signal(signal.SIGTERM, end)
    files = Files(folder)
    monitor = Monitor(files.config, SecretStore(secrets), Docker())
    Agent(_github(repo, secrets), Versions(VERSIONS_DIR), files, monitor).run(stop)


@agent_app.command("check")
def agent_check(repo: Repo, secrets: SecretsDir = DEFAULT_ROOT) -> None:
    """Check that this version can run here: GitHub, Docker and the history."""
    commit = _github(repo, secrets).main()
    engine = _engine(secrets)
    engine.unmanaged()
    last = engine.generations.last()
    typer.echo(f"ok: main is {commit[:7]}, generation {last.number if last else '-'}")


@agent_app.command("status")
def agent_status(folder: AgentDir = AGENT_DIR) -> None:
    """Show what is applied, waiting or failed."""
    state = Files(folder).load()
    typer.echo(f"applied: {state.applied or '-'}")
    if state.problem:
        typer.echo(f"last problem: {state.problem}")
    if state.waiting:
        typer.echo(f"waiting for approval: {state.waiting.commit}\n\n{state.waiting.text}")


@agent_app.command("approve")
def agent_approve(folder: AgentDir = AGENT_DIR) -> None:
    """Allow the change that is waiting. It starts within a minute."""
    files = Files(folder)
    if (waiting := files.load().waiting) is not None:
        typer.echo(waiting.text)
        typer.confirm(f"Apply {waiting.commit[:7]}?", abort=True)
    files.approve()


@agent_app.command("retry")
def agent_retry(folder: AgentDir = AGENT_DIR) -> None:
    """Try a failed change again."""
    Files(folder).retry()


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


@vpn_app.command("block-ads")
def vpn_block_ads(
    ctx: typer.Context, who: Who, on: Annotated[bool, typer.Option("--on/--off")] = True
) -> None:
    """Block ads for a person with our DNS server. The app follows at its next update."""
    api = ctx.obj()
    person = _find(api, who)
    view = api.call("PUT", f"/v1/vpn/people/{person['id']}/ad-block", json={"on": on})
    typer.echo(f"{_name(view)}: ads {'blocked' if view['ad_block'] else 'not blocked'}")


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
    """Write the config of the XHTTP container."""
    api_settings.write(xhttp_config(load(config).vpn, SecretStore(secrets)), out, owner)
    typer.echo(f"wrote {out}")


@vpn_app.command("render-tcp")
def vpn_render_tcp(
    out: Annotated[Path, typer.Option(help="Xray config to write.")],
    config: ConfigDir = Path(),
    secrets: SecretsDir = DEFAULT_ROOT,
    owner: Annotated[int | None, typer.Option(help="UID that may read the file.")] = None,
) -> None:
    """Write the config of the Reality container. Creates its key the first time."""
    api_settings.write(tcp_config(load(config).vpn, SecretStore(secrets)), out, owner)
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
        raise SystemExit(exc.exit_code) from None
