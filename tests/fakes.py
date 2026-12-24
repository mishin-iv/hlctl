"""A stand-in for 3x-ui v2.4.11, shaped like its web/controller and web/service code."""

import json
from urllib.parse import parse_qs, unquote

import httpx


class FakePanel:
    def __init__(self) -> None:
        self.clients: list[dict] = []
        self.traffic: dict[str, list[int]] = {}
        self.sessions = 0
        self.valid_cookie = ""
        self.fail_next = False
        self.down = False

    def seed(
        self, name: str, *, enabled: bool = True, up: int = 0, down: int = 0, tg: str = ""
    ) -> None:
        # The old bot wrote tgId as text.
        self.clients.append({"id": name, "email": name, "enable": enabled, "flow": "f", "tgId": tg})
        self.traffic[name] = [up, down]

    def by_email(self, email: str) -> dict:
        return next(c for c in self.clients if c["email"] == email)

    def __call__(self, request: httpx.Request) -> httpx.Response:
        if self.down:
            raise httpx.ConnectError("refused", request=request)
        path = request.url.raw_path.decode()
        if path == "/panel-path/login":
            form = parse_qs(request.content.decode())
            if form != {"username": ["admin"], "password": ["pw"]}:
                return self._answer(False, "wrong")
            self.sessions += 1
            self.valid_cookie = f"3x-ui=s{self.sessions}"
            return httpx.Response(
                200,
                json={"success": True, "msg": "", "obj": None},
                headers={"set-cookie": f"{self.valid_cookie}; Path=/"},
            )
        if request.headers.get("cookie") != self.valid_cookie or not self.valid_cookie:
            return httpx.Response(307, headers={"location": "/panel-path/"})
        if self.fail_next:
            self.fail_next = False
            return self._answer(False, "Something went wrong!")
        base = "/panel-path/panel/api/inbounds/"
        action = path.removeprefix(base)
        if request.method == "GET" and action == "list":
            return self._answer(True, obj=[{"id": 9, "settings": "{}"}, self._inbound()])
        body = json.loads(request.content)
        assert body["id"] == 3
        (client,) = json.loads(body["settings"])["clients"]
        if action == "addClient":
            if any(c["email"] == client["email"] for c in self.clients):
                return self._answer(False, "Duplicate email")
            self.clients.append(client)
            self.traffic[client["email"]] = [0, 0]
            return self._answer(True)
        if action.startswith("updateClient/"):
            wanted = unquote(action.removeprefix("updateClient/"))
            for index, old in enumerate(self.clients):
                if old["id"] == wanted:
                    self.clients[index] = client
                    return self._answer(True)
            return self._answer(False, "empty client ID")
        return httpx.Response(404)

    def _inbound(self) -> dict:
        return {
            "id": 3,
            "settings": json.dumps({"clients": self.clients, "decryption": "none"}),
            "clientStats": [
                {"email": email, "up": up, "down": down}
                for email, (up, down) in self.traffic.items()
            ],
        }

    @staticmethod
    def _answer(success: bool, msg: str = "", obj: object = None) -> httpx.Response:
        return httpx.Response(200, json={"success": success, "msg": msg, "obj": obj})
