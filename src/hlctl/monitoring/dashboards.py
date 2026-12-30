"""The Grafana dashboards. Written in Python, because the JSON of a dashboard is mostly noise."""

from typing import Any, Literal

type Json = dict[str, Any]
type Kind = Literal["timeseries", "stat", "bargauge", "state-timeline", "table"]

SOURCE: Json = {"type": "prometheus", "uid": "victoria"}
WIDTH = 24
BUSY = '100 * (1 - avg(rate(node_cpu_seconds_total{mode="idle"}[$__rate_interval])))'
DISKS = '{fstype=~"ext4|btrfs|xfs|zfs|vfat|exfat|ntfs3?|fuseblk",mountpoint!~"/boot.*"}'
# How often the figures of the machine and the VPN are read. Everything else: once a minute.
LIVE_SECONDS = 10
RECENT = "40s"  # the speed "now"


def panel(
    title: str,
    queries: dict[str, str],
    unit: str = "short",
    *,
    kind: Kind = "timeseries",
    size: tuple[int, int] = (12, 8),
    about: str = "",
    instant: bool = False,
    stack: bool = False,
    limits: tuple[float, float] | None = None,
    top: float | None = None,
    decimals: int | None = None,
    options: Json | None = None,
    empty: str | None = None,
    mappings: list[Json] | None = None,
    live: bool = False,
    side: bool = False,
) -> Json:
    """`queries` maps a legend (or a template of one) to an expression. `live` figures are read
    every few seconds. `side` puts the legend next to the graph, with the last value."""
    custom: Json = {}
    if kind == "timeseries":
        custom = {"fillOpacity": 25 if stack else 8, "lineWidth": 1, "showPoints": "never"}
        custom["stacking"] = {"mode": "normal" if stack else "none"}
        base: Json = {
            "legend": {"displayMode": "list", "placement": "bottom"},
            "tooltip": {"mode": "multi", "sort": "desc"},
        }
        if side:
            base["legend"] = {
                "displayMode": "table",
                "placement": "right",
                "calcs": ["lastNotNull"],
                "sortBy": "Last *",
                "sortDesc": True,
            }
    elif kind == "state-timeline":
        custom = {"fillOpacity": 70, "lineWidth": 0}
        base = {"showValue": "never", "mergeValues": True, "legend": {"showLegend": False}}
    elif kind == "stat":
        base = {
            "graphMode": "area",
            "colorMode": "value",
            "reduceOptions": {"calcs": ["lastNotNull"]},
        }
    elif kind == "bargauge":
        base = {"orientation": "horizontal", "displayMode": "basic", "valueMode": "text"}
        base["reduceOptions"] = {"calcs": ["lastNotNull"]}
    else:
        base = {}
    steps: list[Json] = [{"color": "green", "value": None}]
    if limits:
        steps += [{"color": "orange", "value": limits[0]}, {"color": "red", "value": limits[1]}]
    defaults: Json = {
        "unit": unit,
        "custom": custom,
        "thresholds": {"mode": "absolute", "steps": steps},
    }
    if not limits and kind not in ("state-timeline",):
        defaults["color"] = {"mode": "palette-classic"}
    if unit == "percent":
        defaults |= {"min": 0, "max": 100}
    elif kind in ("timeseries", "bargauge"):
        defaults["min"] = 0
    if top is not None:
        defaults["max"] = top
    if decimals is not None:
        defaults["decimals"] = decimals
    if empty is not None:
        defaults["noValue"] = empty
    if mappings:
        defaults["mappings"] = mappings
    return {
        "type": kind,
        "title": title,
        "description": about,
        "datasource": SOURCE,
        "gridPos": {"w": size[0], "h": size[1]},
        "fieldConfig": {"defaults": defaults, "overrides": []},
        "options": base | (options or {}),
        "targets": [
            {
                "refId": chr(ord("A") + number),
                "datasource": SOURCE,
                "expr": expression,
                "legendFormat": legend,
                "instant": instant,
                "range": not instant,
            }
            | ({"interval": f"{LIVE_SECONDS}s"} if live else {})
            for number, (legend, expression) in enumerate(queries.items())
        ],
    }


def choice(name: str, label: str, query: str) -> Json:
    """A list at the top of the dashboard. Everything is chosen at first."""
    return {
        "name": name,
        "label": label,
        "type": "query",
        "datasource": SOURCE,
        "query": {"query": query, "refId": name},
        "refresh": 2,
        "sort": 1,
        "multi": True,
        "includeAll": True,
        "allValue": ".*",
        "current": {"text": ["All"], "value": ["$__all"]},
    }


def dashboard(
    uid: str,
    title: str,
    panels: list[Json],
    choices: list[Json] | None = None,
    since: str = "24h",
    refresh: str = "1m",
) -> Json:
    x = y = row = 0
    placed: list[Json] = []
    for number, item in enumerate(panels, 1):
        grid = item["gridPos"]
        if x + grid["w"] > WIDTH:
            x, y, row = 0, y + row, 0
        placed.append(item | {"id": number, "gridPos": grid | {"x": x, "y": y}})
        x, row = x + grid["w"], max(row, grid["h"])
    link = {"type": "dashboards", "tags": ["hlctl"], "asDropdown": False, "keepTime": True}
    return {
        "uid": uid,
        "title": title,
        "tags": ["hlctl"],
        "timezone": "browser",
        "schemaVersion": 41,
        "editable": False,
        "graphTooltip": 1,
        "refresh": refresh,
        "time": {"from": f"now-{since}", "to": "now"},
        "links": [link | {"title": "Dashboards", "includeVars": False}],
        "templating": {"list": choices or []},
        "panels": placed,
    }


def server() -> Json:
    stat: Any = {"kind": "stat", "size": (4, 4)}
    memory = "node_memory_MemTotal_bytes - node_memory_MemAvailable_bytes"
    disk = f"100 * (1 - node_filesystem_avail_bytes{DISKS} / node_filesystem_size_bytes{DISKS})"
    drives = '{device!~".+p[0-9]+|sd[a-z][0-9]+"}[$__rate_interval]'  # not their partitions
    net = '{device!~"lo|veth.*|br-.*|docker.*"}[$__rate_interval]'
    return dashboard(
        "hl-server",
        "Server",
        [
            panel("Processor", {"busy": BUSY}, "percent", limits=(70, 90), decimals=0, **stat),
            panel(
                "Memory",
                {"used": f"100 * ({memory}) / node_memory_MemTotal_bytes"},
                "percent",
                limits=(80, 92),
                decimals=0,
                **stat,
            ),
            panel(
                "Temperature",
                {"processor": "max(node_thermal_zone_temp)"},
                "celsius",
                limits=(65, 75),
                decimals=0,
                **stat,
            ),
            panel(
                "Fullest disk",
                {"used": f"max({disk})"},
                "percent",
                limits=(75, 85),
                decimals=0,
                **stat,
            ),
            panel("Load, 5 minutes", {"load": "node_load5"}, limits=(4, 8), decimals=1, **stat),
            panel("Up for", {"up": "time() - node_boot_time_seconds"}, "s", decimals=0, **stat),
            panel(
                "Processor by kind of work",
                {
                    "{{mode}}": "100 * sum by (mode) (rate(node_cpu_seconds_total"
                    '{mode!="idle"}[$__rate_interval])) / scalar(count(node_cpu_seconds_total'
                    '{mode="idle"}))'
                },
                "percent",
                stack=True,
                live=True,
            ),
            panel(
                "Memory",
                {
                    "used": memory,
                    "swap": "node_memory_SwapTotal_bytes - node_memory_SwapFree_bytes",
                },
                "bytes",
            ),
            panel(
                "Network",
                {
                    "{{device}} in": f"8 * rate(node_network_receive_bytes_total{net})",
                    "{{device}} out": f"8 * rate(node_network_transmit_bytes_total{net})",
                },
                "bps",
                live=True,
            ),
            panel("Temperature", {"processor": "max(node_thermal_zone_temp)"}, "celsius"),
            panel(
                "Disk activity",
                {
                    "{{device}} read": f"rate(node_disk_read_bytes_total{drives})",
                    "{{device}} write": f"rate(node_disk_written_bytes_total{drives})",
                },
                "Bps",
                live=True,
            ),
            panel(
                "Disks",
                {"{{mountpoint}}": disk},
                "percent",
                kind="bargauge",
                instant=True,
                limits=(75, 85),
                decimals=0,
            ),
        ],
        refresh=f"{LIVE_SECONDS}s",
        since="6h",
    )


def services() -> Json:
    chosen = '{service=~"$service"}'
    states = [
        {
            "type": "value",
            "options": {
                "0": {"text": "Down", "color": "red", "index": 0},
                "1": {"text": "Up", "color": "green", "index": 1},
            },
        }
    ]
    down = f"(min_over_time(hl_service_up{chosen}[$__range] @ end()) == 0)"
    return dashboard(
        "hl-services",
        "Services",
        [
            panel(
                "Down now",
                {"services": f"count(hl_service_up{chosen} == 0) or vector(0)"},
                kind="stat",
                size=(4, 5),
                limits=(1, 2),
                decimals=0,
            ),
            panel(
                "Up and down",
                {
                    "{{name}}": f"(hl_service_up{chosen} and on(service) {down}) or "
                    f'(label_set(1, "name", "Everything") unless on() count({down}))'
                },
                kind="state-timeline",
                size=(20, 5),
                mappings=states,
                about="Only services that were down in this period, or one line for everything.",
            ),
            panel(
                "Processor",
                {"{{name}}": f"100 * rate(hl_service_cpu_seconds_total{chosen}[$__rate_interval])"},
                "none",
                stack=True,
                about="100 is one core. The server has four.",
                size=(12, 10),
            ),
            panel(
                "Memory",
                {"{{name}}": f"hl_service_memory_bytes{chosen}"},
                "bytes",
                stack=True,
                size=(12, 10),
            ),
            panel(
                "Restarts after a crash",
                {"{{name}}": f"increase(hl_service_restarts_total{chosen}[$__range])"},
                kind="bargauge",
                instant=True,
                decimals=0,
            ),
            panel(
                "Problems",
                {"alerts": "hl_alerts", "changes waiting": "hl_change_waiting"},
                about="The admin bot has the details.",
                decimals=0,
            ),
        ],
        [choice("service", "Service", "label_values(hl_service_up, service)")],
    )


def vpn() -> Json:
    person = '{person=~"$person"}'
    stat: Any = {"kind": "stat", "size": (6, 4), "decimals": 0}
    speed = f"8 * sum by (person) (rate(hl_vpn_person_bytes_total{person}"
    connected = f"hl_vpn_person_online{person} == 1"
    # Who used nothing in this period would only fill the legend.
    used = f"sum by (person) (increase(hl_vpn_person_bytes_total{person}[$__range] @ end())) > 0"
    ranking = (
        f"topk(20, sum by (person) (increase(hl_vpn_person_bytes_total{person}[$__range])) > 0)"
    )
    return dashboard(
        "hl-vpn",
        "VPN",
        [
            panel(
                "People online",
                {"people": "sum(hl_vpn_person_online)"},
                about="With traffic in the last three minutes.",
                **stat,
            ),
            panel(
                "Traffic in this period",
                {"traffic": "sum(increase(hl_vpn_person_bytes_total[$__range]))"},
                "decbytes",
                instant=True,
                **stat,
            ),
            panel("On a new link", {"people": 'hl_vpn_people{access="link"}'}, **stat),
            panel("Still on an old key", {"people": 'hl_vpn_people{access="old key"}'}, **stat),
            panel(
                "Speed by server",
                {
                    "{{server}}": "8 * sum by (server) "
                    "(rate(hl_vpn_server_bytes_total[$__rate_interval]))"
                },
                "bps",
                size=(24, 10),
                stack=True,
                live=True,
                side=True,
                about="3x-ui or hl-legacy is the old server, hl-tcp and hl-xhttp are the new ones.",
            ),
            panel(
                "Speed by person",
                {"{{person}}": f"{speed}[$__rate_interval])) and on(person) ({used})"},
                "bps",
                size=(24, 12),
                stack=True,
                live=True,
                side=True,
            ),
            panel(
                "Connected now, by speed",
                {"{{person}}": f"sort_desc({speed}[{RECENT}])) and on(person) ({connected}))"},
                "bps",
                kind="bargauge",
                instant=True,
                size=(12, 12),
                empty="Nobody is connected",
            ),
            panel(
                "Time connected in this period",
                {
                    "{{person}}": "sort_desc(60 * sum_over_time("
                    f"hl_vpn_person_online{person}[$__range:1m]) > 0)"
                },
                "s",
                kind="bargauge",
                instant=True,
                size=(12, 12),
                about="Minutes with traffic in them or shortly before.",
            ),
            panel(
                "Most traffic in this period",
                {"{{person}}": ranking},
                "decbytes",
                kind="bargauge",
                instant=True,
                size=(12, 14),
            ),
            panel(
                "People online",
                {"people": "sum(hl_vpn_person_online)"},
                size=(12, 14),
                decimals=0,
            ),
        ],
        [choice("person", "Person", "label_values(hl_vpn_person_bytes_total, person)")],
        refresh=f"{LIVE_SECONDS}s",
    )


def _dns() -> Json:
    stat: Any = {"kind": "stat", "size": (6, 4)}
    share = "100 * hl_dns_blocked / (hl_dns_queries > 0)"
    return dashboard(
        "hl-dns",
        "DNS",
        [
            panel("Questions in an hour", {"questions": "hl_dns_queries"}, decimals=0, **stat),
            panel("Blocked", {"blocked": share}, "percent", decimals=0, **stat),
            panel("Devices that ask", {"devices": "hl_dns_devices"}, decimals=0, **stat),
            panel("Domains on the lists", {"domains": "hl_dns_listed"}, decimals=0, **stat),
            panel(
                "Questions per minute",
                {"{{kind}}": "60 * sum by (kind) (rate(hl_dns_questions_total[$__rate_interval]))"},
                about="Two a minute are the server checking itself.",
            ),
            panel(
                "Questions per minute by who asks",
                {"{{device}}": "hl_dns_device_questions / 60"},
                stack=True,
                about="Average of the hour before. VPN users can't be told apart yet: their "
                "questions all come from the VPN server.",
            ),
        ],
    )


def all_dashboards(*, dns: bool = False) -> list[Json]:
    return [server(), services(), vpn(), *([_dns()] if dns else [])]
