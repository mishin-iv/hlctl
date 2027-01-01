# hlctl

Homelab as code. A private config repo describes the server; `hlctl` checks it and runs what it describes.

**v0.2** covers VPN access, on its own Xray servers or on top of [3x-ui](https://github.com/MHSanaei/3x-ui) v2.4.11:

- every person gets a random key and a personal subscription link, so later changes reach their devices by themselves
- Happ-compatible subscriptions: title, update interval, monthly traffic, announcements and a routing profile
- daily traffic per person, last update and number of devices
- new people wait for an admin's approval; owners of an old key (matched by Telegram ID) switch without one
- import of the keys that already exist, without touching them
- a Telegram bot where people get their link, see their traffic and replace a leaked link
- a Telegram bot for admins: approve people, switch them on and off, write to everyone
- messages sent at fixed times

Status: early. The API and config format can still change between 0.x releases.

## How it fits together

`hl-api` is one container with two listeners, both on 127.0.0.1:

| Listener | Port | For |
| --- | --- | --- |
| Public | 8090 | Subscriptions and geo files, behind your web server |
| Private | 8091 | The CLI and bots, with a bearer token per client |

`hl-telegram` is a second container from the same image. It runs both bots and keeps no data: messages wait in hl-api until a bot confirms them, so nothing is lost while the bots are down.

Runtime data lives in SQLite. Settings come from one file that `hlctl api render` builds from the config repo and the local secret store.

## Try it

```sh
uv sync
uv run hlctl validate -c examples/demo-config
```

## Plan and apply

`hlctl` can also write the files and start the containers itself:

```sh
hlctl plan          # what would change on this server
hlctl apply         # do it, after a question
hlctl drift         # what was changed by hand since then
hlctl generations   # what was applied and when
hlctl rollback      # back to the apply before
```

- Every service has to be healthy within 3 minutes. If one isn't, everything the apply changed goes back.
- Secrets never appear in a plan or in the history. Both hold placeholders and version numbers.
- The hl-api database is copied before an update. The copy comes back if a failed update had changed its format.
- `hl.lock` in the config repo names the hlctl version. Another version refuses to work on it.
- Only services that hlctl started are ever removed, and their data stays.

These commands need Docker and root.

## The agent

`hlctl agent run` follows the config repo on GitHub, so nobody has to log in to the server:

1. Open a pull request. Within a minute or two the agent comments what it would change on the server.
2. Merge it. The agent applies it and comments the result. If a service doesn't start, everything goes back and the comment says why.
3. A change that VPN users would notice waits after the merge, until an admin approves it in the admin bot, or someone runs `hlctl agent approve` on the server.

The agent asks GitHub once a minute. It opens no port, and GitHub holds no key to the server. It ignores pull requests from forks.

`hl.lock` names the hlctl version for each commit, so an update is a pull request too: the agent installs that version next to its own, uses it for the plan and the apply, and continues as that version if it passes a check.

Install it as root, with [uv](https://docs.astral.sh/uv/) in `/usr/local/bin` and `hl.lock` in the config repo. The GitHub token is a fine-grained one for the config repo only, with *Contents: read*, *Pull requests: read and write* and *Commit statuses: read and write*.

```sh
v=0.13.0; dir=/var/lib/hl/hlctl
install -d -m 700 $dir/$v
curl -fsSL https://github.com/mishin-iv/hlctl/archive/refs/tags/v$v.tar.gz | tar xz --strip-components=1 -C $dir/$v
(cd $dir/$v && UV_PYTHON_INSTALL_DIR=$dir/python UV_CACHE_DIR=$dir/cache uv sync --locked --no-dev --no-editable && touch .ready)
ln -s $v $dir/current
$dir/current/.venv/bin/hlctl secret set kv/platform/github/agent-token
echo HL_AGENT_REPO=owner/config-repo > /etc/hl/agent.env
cp $dir/$v/deploy/hl-agent.service /etc/systemd/system/
systemctl enable --now hl-agent
```

`hlctl agent status` shows what is applied, waiting or failed. `hlctl agent retry` tries a failed change again.

### Alerts

Every minute the agent checks the containers, systemd units, disk, memory, temperature, the site and the subscriptions, and now and then the certificate and changes made by hand. The admin bot writes when something is wrong for a few minutes, repeats it every four hours, and writes again when it is over. Every alert has buttons to mute it. `/status` in the bot shows the same at any time.

If hl-api, the bots or Docker are down, the agent writes to the admins itself. If the agent is silent for 20 minutes, hl-api says so. When the whole server is down, only something outside can tell you: set `heartbeat` to the address of a service that expects regular calls.

An optional `health.yaml` in the config repo changes the limits:

```yaml
apiVersion: hl/v1
kind: Health
disk_percent: 90
http:
  wiki: https://wiki.example.com/
heartbeat: { ref: kv/platform/heartbeat-url }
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
docker compose -f src/hlctl/deploy/hl-api.yaml up -d
hlctl vpn import-legacy
```

Then add `deploy/nginx-location.conf` to your site, or use `ingress.yaml` (below), and enable `deploy/hl-api-backup.timer`.

If `docker compose` says the client is newer than the server, set `DOCKER_API_VERSION` to the server's version (`docker version`).

### Telegram bots

`telegram/` in the config repo names the bots, their texts and the scheduled messages. The texts of the public bot are yours, in any language; `hlctl validate` checks them. The admin bot speaks English and answers only people in the group `admins`.

```sh
install -d -o 10001 -g 10001 -m 700 /var/lib/hl/run/hl-telegram
hlctl secret set kv/platform/telegram/public-token
hlctl secret set kv/platform/telegram/admin-token
hlctl telegram render -c /etc/hl/config --out /var/lib/hl/run/hl-telegram/bots.json --owner 10001
docker compose -f src/hlctl/deploy/hl-telegram.yaml up -d
```

Telegram gives updates to one program per token. If a token is in use elsewhere, stop that program first, or leave the bot out of `telegram/bots.yaml` for now.

### Web interface

Read-only pages for the admins: which services are up and what they use, VPN traffic, changes and their plans, and the people on the VPN. The page has no scripts and shows no links or keys, and its token can't change anything: approvals stay in the admin bot.

A `web.yaml` in the config repo turns it on and names the services. Containers it doesn't list come last, under their own name.

```yaml
apiVersion: hl/v1
kind: Web
services:
  hl-api: VPN links
  nginx.service: Web server
```

The container `hl-web` needs the agent, listens on 127.0.0.1:8095 and has no login of its own, so don't put it behind a public web server as it is. Open it through SSH:

```sh
ssh -L 8095:127.0.0.1:8095 server    # then http://localhost:8095
```

### Metrics and dashboards

A `monitoring.yaml` starts VictoriaMetrics, node_exporter and Grafana with three dashboards: the server, its services and the VPN (traffic by person and by server). With `dns.yaml` there is one for DNS too.

```yaml
apiVersion: hl/v1
kind: Monitoring
retention_days: 90
```

hl-api publishes what it and the agent know at `/metrics`, and the VPN traffic, which is read every 10 seconds, at `/metrics/live`, with a token of its own. The dashboards are part of hlctl, so they change with its version; make your own in Grafana as its admin (`hlctl secret get kv/platform/grafana/admin-password`).

Everything listens on 127.0.0.1. Who can reach Grafana may look at everything, including the names of people, so open it like the web interface: `ssh -L 8095:127.0.0.1:8095 -L 3000:127.0.0.1:3000 server`. With `grafana: http://localhost:3000` in `web.yaml`, the web interface links to the dashboards.

### DNS with ad blocking

A `dns.yaml` starts [Technitium DNS Server](https://github.com/TechnitiumSoftware/DnsServer) for the home network:

```yaml
apiVersion: hl/v1
kind: Dns
node: pi0                 # it answers on this node's LAN address, port 53
forwarders:               # asked over HTTPS, the fastest answer wins
  - {url: "https://dns.quad9.net/dns-query", ip: 9.9.9.9}
  - {url: "https://cloudflare-dns.com/dns-query", ip: 1.1.1.1}
block_lists:
  - https://raw.githubusercontent.com/hagezi/dns-blocklists/main/wildcard/multi-onlydomains.txt
allow: []                 # domains that a list blocks by mistake
block: []
```

Then set the node's address as the DNS server in the router's DHCP settings. Don't add a second one: devices would use both, and ads would come back at random.

The file is the only place for settings. The server keeps its own config in memory, so what somebody changes on its page is gone after a restart. Its page is on 127.0.0.1:5380 (user `admin`, `hlctl secret get kv/platform/dns/admin-password`). Statistics stay in memory for an hour and queries are not logged; Grafana gets the totals only.

People on the VPN can use it too. Add this to `vpn/xray.yaml`:

```yaml
ad_blocking:
  address: 94.140.14.14    # a public DNS server that blocks ads, here AdGuard's
  default: true            # for everybody who has not chosen; without it, for nobody
```

Switch it on or off for someone in the admin bot or with `hlctl vpn block-ads @name` (`--off` to stop). Such a choice stays when the default changes. The Happ profile gets that address as its DNS server, at the next update of the subscription. The servers of hlctl catch questions to it and pass them to hl-dns, so they stay at home; over any other server the real one answers and blocks ads as well. Nothing changes for anyone else, and VPN users still can't reach private addresses. It works where the app handles DNS for the whole device: on phones, and on computers in TUN mode.

### Extra servers

`extra_servers` in `vpn/xray.yaml` adds entries to every subscription, for example with another TLS fingerprint. An entry with `transport: xhttp` gets through some mobile networks that break the normal handshake. It needs the `xhttp` section and a second container:

```sh
install -d -o 10001 -g 10001 -m 700 /var/lib/hl/run/hl-xhttp
hlctl secret set kv/platform/vpn/xhttp-path    # /something-random
hlctl vpn render-xhttp -c /etc/hl/config --out /var/lib/hl/run/hl-xhttp/xhttp.json --owner 10001
docker compose -f src/hlctl/deploy/hl-xhttp.yaml up -d
```

Then set the default fallback of the main inbound to `127.0.0.1:8092`. People have the same key on both servers. hl-api adds, resets and removes them on the second one within seconds, and counts its traffic too.

### Websites and certificates

An `ingress.yaml` starts [Traefik](https://traefik.io) as the web server, and a small server for the files of your website:

```yaml
apiVersion: hl/v1
kind: Ingress
cloudflare_token: {ref: kv/platform/cloudflare/dns-token}   # may edit the DNS records of the zone
website: /srv/website                                       # example.org, www leads there too
routes:
  files.example.org: {to: "http://127.0.0.1:3923"}          # a web server on this machine
  old.example.org: {passthrough: "127.0.0.1:8443"}          # one with its own certificate
follow_address: [example.org, files.example.org]            # optional, see below
```

Certificates come from Let's Encrypt, with a DNS record as proof, so no port has to be open for them. They are kept in `/var/lib/hl/traefik`. The subscriptions get their route by themselves, and a wrong link looks like any page that isn't there.

Traefik listens on 127.0.0.1:8445 only. Set `site: 127.0.0.1:8445` in the `tcp` section of `vpn/xray.yaml`, and the VPN server on port 443 sends every visitor without a key there. The VPN server then needs Traefik for every new connection, so changes to it wait for an admin's yes. Do that in a second step, when the certificates are there:

```sh
curl --resolve example.org:8445:127.0.0.1 https://example.org:8445/
```

#### When the provider changes your address

With `follow_address`, the agent asks two services for the public IPv4 address every five minutes. If both name a new one, it changes the A records of these names at Cloudflare and the admin bot tells you. If it can't for a quarter of an hour, you get an alert.

- It touches only the names in the list. Each needs exactly one A record: the agent never creates or deletes one.
- Records without Cloudflare's proxy get a lifetime of 60 seconds, so that devices notice a move quickly.
- `hlctl address` shows what the agent would change, and changes nothing. A plan doesn't show it, because DNS records are not part of the server.

### Leaving the old server

The `tcp` section runs a Reality server without the panel, in its own container on `127.0.0.1:8093` and with a key that hlctl creates:

```yaml
tcp:
  site: 127.0.0.1:8443    # the website: visitors without a key end up there
  listed: false           # true: subscriptions use this server
```

The old server keeps port 443 and its links. It sends every connection it doesn't know to its `dest`, so point that at the new server, through nginx (package `libnginx-mod-stream`):

```nginx
stream {
    upstream vpn_or_site {
        server 127.0.0.1:8093 max_fails=0;
        server 127.0.0.1:8443 backup;
    }
    server {
        listen 127.0.0.1:8094;
        proxy_pass vpn_or_site;
        proxy_connect_timeout 2s;
        proxy_timeout 2h;
        proxy_socket_keepalive on;
    }
}
```

Don't leave nginx out: the old server needs its `dest` for every connection, so without the backup line old links stop too while the new server restarts.

Try the new server first, then set `listed: true`. Apps pick the new key up at their next update, and until then the old server still accepts them, because people stay on both. Setting it back to `false` undoes the change.

### Without the panel

Once hl-api knows every key (`hlctl vpn import-legacy`), it can keep the old server's people itself. The `legacy` section takes over port 443 with the old key, so old links keep working, and 3x-ui can go:

```yaml
backend: xray                 # was threexui; remove the threexui section
legacy:
  site: 127.0.0.1:8094        # the old server's `dest`: hl-tcp behind nginx
  server_names: [example.org, www.example.org]
  private_key: {ref: kv/platform/vpn/legacy-private-key}
  short_ids: [{ref: kv/platform/vpn/legacy-short-id-1}]    # all that old links may have
```

Copy the values from the panel's inbound first. Xray opens ports in shared mode, so `hl-legacy` starts next to a panel that runs as root on the host's network, and both serve port 443. Stop the panel when `hl-legacy` has its people (`docker logs hl-api`): new connections don't fail, open ones reconnect.

To go back, start the panel again, then change the config back. New people and resets from after the switch are missing in the panel.

### From v0.1 to v0.2

1. Copy the database: `hlctl api backup`. v0.1 can't open it after the upgrade, so going back means restoring this copy.
2. Run `hlctl api render` again. It gives the bots permission to fetch their messages.
3. Start hl-api v0.2, then the bots.

### From v0.3 to v0.4

`block_sites` and `block_ip` moved from the `xhttp` section of `vpn/xray.yaml` to the top level, because every server of hlctl uses them now. Change that in the same commit as `hl.lock`.

### From v0.4 to v0.5

Nothing to do. Add `web.yaml` when you want the web interface.

### From v0.5 to v0.6

Nothing to do. Add `monitoring.yaml` when you want metrics. It needs about 500 MB of memory.

### From v0.6 to v0.7

Nothing to do. Add `dns.yaml` when you want DNS with ad blocking. It needs about 200 MB of memory, and port 53 has to be free.

### From v0.7 to v0.8

The database gets two new columns. Going back to v0.7 means restoring the copy from before the upgrade.

### From v0.8 to v0.9

Nothing to do. With `default: true` under `ad_blocking`, everybody with a link blocks ads unless they chose otherwise. Their app picks it up the next time it refreshes the subscription.

### From v0.9 to v0.10

Nothing to do. The `legacy` section and `backend: xray` replace the panel when you are ready.

### From v0.10 to v0.11

Nothing to do. Traffic is read every 10 seconds and stored once a minute, so a crash can lose the last minute of it.

### From v0.11 to v0.12

Nothing to do. Add `ingress.yaml` when you want Traefik instead of a web server of your own.

### From v0.12 to v0.13

Nothing to do. Add `follow_address` to `ingress.yaml` when the DNS records should follow your home address.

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
