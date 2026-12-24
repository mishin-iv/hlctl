# hlctl

Homelab as code. A private config repo describes the server; `hlctl` checks it and runs what it describes.

**v0.1** covers VPN access on top of [3x-ui](https://github.com/MHSanaei/3x-ui) v2.4.11:

- every person gets a random key and a personal subscription link, so later changes reach their devices by themselves
- Happ-compatible subscriptions: title, update interval, monthly traffic, announcements and a routing profile
- daily traffic per person, last update and number of devices
- new people wait for an admin's approval; owners of an old key (matched by Telegram ID) switch without one
- import of the keys that already exist, without touching them

Status: early. The API and config format can still change between 0.x releases.

## How it fits together

`hl-api` is one container with two listeners, both on 127.0.0.1:

| Listener | Port | For |
| --- | --- | --- |
| Public | 8090 | Subscriptions and geo files, behind your web server |
| Private | 8091 | The CLI and bots, with a bearer token per client |

Runtime data lives in SQLite. Settings come from one file that `hlctl api render` builds from the config repo and the local secret store.

## Try it

```sh
uv sync
uv run hlctl validate -c examples/demo-config
```

## Install on a server

As root, with a config repo in `/etc/hl/config` shaped like `examples/demo-config`:

```sh
install -d -m 700 /etc/hl/secrets
install -d -o 10001 -g 10001 -m 700 /var/lib/hl/api /var/lib/hl/run/hl-api
hlctl secret set kv/platform/threexui/login           # {"username": …, "password": …, "base_path": …}
hlctl secret set kv/platform/vpn/reality-public-key
hlctl secret set kv/platform/vpn/reality-short-id
hlctl vpn fetch-geo -c /etc/hl/config --to /var/lib/hl/geo
hlctl api render -c /etc/hl/config --out /var/lib/hl/run/hl-api/api.json --owner 10001
docker compose -f deploy/compose.yaml up -d
hlctl vpn import-legacy
```

Then add `deploy/nginx-location.conf` to your site and enable `deploy/hl-api-backup.timer`.

## Everyday commands

```sh
hlctl vpn people              # everyone, with this month's traffic
hlctl vpn activate @name      # approve, re-enable, or give an old-key owner a link
hlctl vpn show @name          # details and daily traffic
hlctl vpn reset @name         # replace a leaked link
hlctl vpn migration           # who still uses an old key
```

## Development

```sh
uv run ruff format && uv run ruff check && uv run pyright && uv run pytest
```

`tests/test_threexui_real.py` explains how to run the adapter against a throwaway 3x-ui.

## License

AGPL-3.0-or-later
