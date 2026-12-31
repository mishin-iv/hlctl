"""The files of Traefik: the web server for everything that isn't VPN, with its certificates.

It listens on loopback only. Visitors come from the Reality servers, which pass on every
connection without a key, so from outside port 443 is an ordinary website."""

import re
from typing import Any

import yaml

from hlctl.api.settings import PREFIX_SECRET
from hlctl.inventory.models import Ingress, Site, Subscription
from hlctl.secrets.store import SecretStore

NAME = "hl-traefik"
WEBSITE = "hl-website"
TLS, INTERNAL = "127.0.0.1:8445", "127.0.0.1:8446"
WEBSITE_URL, SUBSCRIPTIONS_URL = "http://127.0.0.1:8096", "http://127.0.0.1:8090"
RUN = "/run/hl"
CERTIFICATES = "/var/lib/hl/traefik"
RESOLVER = "letsencrypt"


def files(
    ingress: Ingress, site: Site, subscription: Subscription, store: SecretStore
) -> dict[str, str]:
    """By path below the folder that the container sees as /run/hl."""
    prefix = store.ensure(PREFIX_SECRET, subscription.prefix.generate)
    return {
        "traefik.yaml": _yaml(_static(ingress)),
        "routes.yaml": _yaml(_routes(ingress, site.domain, prefix)),
        "cloudflare-token": store.get(ingress.cloudflare_token.ref),
    }


def website(ingress: Ingress) -> dict[str, Any]:
    """What the compose file of the website gets besides the fixed parts."""
    return {"volumes": [f"{ingress.website}:/site:ro"]}


def _yaml(document: dict[str, Any]) -> str:
    return yaml.safe_dump(document, sort_keys=False, width=1000)


def _static(ingress: Ingress) -> dict[str, Any]:
    return {
        "global": {"checkNewVersion": False, "sendAnonymousUsage": False},
        "log": {"level": "INFO", "noColor": True},
        "entryPoints": {
            "tls": {
                "address": TLS,
                "asDefault": True,
                # Cloudflare's header with the visitor's address goes on as it came.
                "forwardedHeaders": {
                    "trustedIPs": ["127.0.0.1/32"],
                    "notAppendXForwardedFor": True,
                },
                # For a whole request, so long enough for a large upload. It is also the time an
                # unfinished handshake stays open, and those come by the thousand.
                "transport": {"respondingTimeouts": {"readTimeout": "5m"}},
            },
            "internal": {"address": INTERNAL},
        },
        "ping": {"entryPoint": "internal"},
        "providers": {"file": {"filename": f"{RUN}/routes.yaml", "watch": False}},
        "certificatesResolvers": {
            RESOLVER: {
                "acme": {
                    "caServer": ingress.acme_server,
                    "storage": "/certificates/acme.json",
                    "keyType": "EC256",
                    "dnsChallenge": {"provider": "cloudflare"},
                }
            }
        },
    }


def _routes(ingress: Ingress, domain: str, prefix: str) -> dict[str, Any]:
    names = {"main": domain, "sans": [f"www.{domain}"]}
    tls = {"certResolver": RESOLVER, "domains": [names]}
    routers: dict[str, Any] = {
        "website": {"rule": f"Host(`{domain}`)", "service": "website", "tls": tls},
        "www": {
            "rule": f"Host(`www.{domain}`)",
            "service": "website",
            "middlewares": ["to-domain"],
            "tls": tls,
        },
        "subscriptions": {
            # Other methods get the website's answer, like everywhere else.
            "rule": f"Host(`{domain}`) && PathPrefix(`/{prefix}/`)"
            " && (Method(`GET`) || Method(`HEAD`))",
            "priority": 1000,
            "service": "subscriptions",
            "middlewares": ["like-a-missing-page"],
            "tls": tls,
        },
    }
    services: dict[str, Any] = {
        "website": _http(WEBSITE_URL),
        "subscriptions": _http(SUBSCRIPTIONS_URL),
    }
    tcp_routers: dict[str, Any] = {}
    tcp_services: dict[str, Any] = {}
    for host, route in ingress.routes.items():
        name = host.replace(".", "-")
        if route.to is not None:
            routers[name] = {
                "rule": f"Host(`{host}`)",
                "service": name,
                "tls": {"certResolver": RESOLVER},
            }
            services[name] = _http(route.to)
        else:
            tcp_routers[name] = {
                "rule": f"HostSNI(`{host}`)",
                "entryPoints": ["tls"],
                "service": name,
                "tls": {"passthrough": True},
            }
            tcp_services[name] = {"loadBalancer": {"servers": [{"address": route.passthrough}]}}
    document: dict[str, Any] = {
        "http": {
            "routers": routers,
            "services": services,
            "middlewares": {
                "to-domain": {
                    "redirectRegex": {
                        "regex": rf"^https://www\.{re.escape(domain)}(?::\d+)?/(.*)",
                        "replacement": f"https://{domain}/${{1}}",
                        "permanent": True,
                    }
                },
                # A wrong link gets the website's answer to a page that isn't there. Otherwise
                # the secret path could be found by trying.
                "like-a-missing-page": {
                    "errors": {
                        "status": ["404"],
                        "service": "website",
                        "query": "/a-missing-page",
                        "errorRequestHeaders": ["Accept-Encoding"],
                    }
                },
            },
        },
        "tls": {
            "options": {
                "default": {
                    "minVersion": "VersionTLS12",
                    # Without post-quantum keys: they make the first answer more than twice
                    # as long, and the Reality servers copy this answer for VPN users.
                    "curvePreferences": ["X25519", "CurveP256", "CurveP384"],
                }
            },
            # Visitors who ask for an unknown name.
            "stores": {
                "default": {"defaultGeneratedCert": {"resolver": RESOLVER, "domain": names}}
            },
        },
    }
    if tcp_routers:
        document["tcp"] = {"routers": tcp_routers, "services": tcp_services}
    return document


def _http(url: str) -> dict[str, Any]:
    return {"loadBalancer": {"servers": [{"url": url}]}}
