import re

import yaml

from hlctl.engine.render import render
from hlctl.engine.template import fill
from hlctl.inventory.loader import load


def projects(config):
    return {project.name: project for project in render(load(config)).projects}


def documents(config):
    files = {f.path.rpartition("/")[2]: f for f in projects(config)["hl-traefik"].files}
    return files, *(yaml.safe_load(files[n].text) for n in ("traefik.yaml", "routes.yaml"))


def test_every_name_has_its_route(config):
    _, _, routes = documents(config)
    http, tcp = routes["http"], routes["tcp"]
    assert http["routers"]["website"]["rule"] == "Host(`example.org`)"
    assert http["services"]["files-example-org"]["loadBalancer"]["servers"] == [
        {"url": "http://127.0.0.1:3923"}
    ]
    assert tcp["routers"]["old-example-org"]["tls"] == {"passthrough": True}
    assert tcp["services"]["old-example-org"]["loadBalancer"]["servers"] == [
        {"address": "127.0.0.1:8443"}
    ]
    for router in http["routers"].values():
        assert router["service"] in http["services"]
        assert set(router.get("middlewares", [])) <= http["middlewares"].keys()


def test_www_leads_to_the_domain(config):
    _, _, routes = documents(config)
    rule = routes["http"]["middlewares"]["to-domain"]["redirectRegex"]
    replacement = rule["replacement"].replace("${1}", r"\1")
    assert re.sub(rule["regex"], replacement, "https://www.example.org/a?b=1") == (
        "https://example.org/a?b=1"
    )
    assert not re.search(rule["regex"], "https://wwwxexample.org/")


def test_a_wrong_subscription_link_looks_like_a_missing_page(config):
    _, _, routes = documents(config)
    router = routes["http"]["routers"]["subscriptions"]
    assert router["priority"] > len(routes["http"]["routers"]["website"]["rule"])
    errors = routes["http"]["middlewares"][router["middlewares"][0]]["errors"]
    assert errors["service"] == "website"
    assert "statusRewrites" not in errors


def test_secrets_are_filled_in_on_the_server_only(config):
    files, static, _ = documents(config)
    assert files["cloudflare-token"].text == "{{kv/platform/cloudflare/dns-token}}"
    filled = yaml.safe_load(fill(files["routes.yaml"].text, lambda path: "abc123"))
    assert "PathPrefix(`/abc123/`)" in filled["http"]["routers"]["subscriptions"]["rule"]
    assert all(file.mode == 0o400 for name, file in files.items() if name != "compose.yaml")
    listens = [point["address"] for point in static["entryPoints"].values()]
    assert all(address.startswith("127.0.0.1:") for address in listens)


def test_website_gets_its_folder_read_only(config):
    text = projects(config)["hl-website"].files[-1].text
    service = yaml.safe_load(text)["services"]["hl-website"]
    assert service["volumes"] == ["/srv/website:/site:ro"]


def test_without_the_file_there_is_no_web_server(config):
    (config / "ingress.yaml").unlink()
    assert not {"hl-traefik", "hl-website"} & projects(config).keys()


def test_changes_wait_for_an_admin_once_the_vpn_needs_it(config):
    assert not projects(config)["hl-traefik"].manual
    vpn = config / "vpn" / "xray.yaml"
    vpn.write_text(vpn.read_text() + "tcp: {site: '127.0.0.1:8445'}\n")
    assert projects(config)["hl-traefik"].manual
