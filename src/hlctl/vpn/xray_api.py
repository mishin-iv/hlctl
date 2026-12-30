"""People on a plain Xray server, through its management API (gRPC).

Four small messages are needed, so they are encoded here instead of generating code
from Xray's .proto files. Checked against v26.6.27 and v26.12.22 by tests/test_xray_real.py."""

from collections.abc import Generator, Iterable, Mapping
from typing import Protocol
from uuid import UUID, uuid5

import grpc

from hlctl.errors import BackendError

_HANDLER = "/xray.app.proxyman.command.HandlerService/"
_STATS = "/xray.app.stats.command.StatsService/"
# gRPC waits longer after each failed try, up to two minutes. People would wait as long
# after a server comes back, so the delay stays short.
_RETRY = [("grpc.initial_reconnect_backoff_ms", 500), ("grpc.max_reconnect_backoff_ms", 1000)]
_VARINT, _I64, _BYTES, _I32 = 0, 1, 2, 5


class SyncedServer(Protocol):
    """A VPN server without a memory of its own: hl-api keeps its people in line."""

    def users(self) -> dict[str, str]:
        """UUID by client name."""
        ...

    def add(self, email: str, uuid: str) -> None: ...

    def remove(self, email: str) -> None: ...

    def take_traffic(self) -> dict[str, tuple[int, int]]:
        """Bytes up and down by client name since the last call."""
        ...


def _varint(value: int) -> bytes:
    out = bytearray()
    while value > 0x7F:
        out.append(value & 0x7F | 0x80)
        value >>= 7
    out.append(value)
    return bytes(out)


def _field(number: int, value: str | bytes | int) -> bytes:
    if isinstance(value, int):
        return _varint(number << 3 | _VARINT) + _varint(value)
    data = value.encode() if isinstance(value, str) else value
    return _varint(number << 3 | _BYTES) + _varint(len(data)) + data


def _read_varint(data: bytes, at: int) -> tuple[int, int]:
    result = shift = 0
    while True:
        byte = data[at]
        at += 1
        result |= (byte & 0x7F) << shift
        if byte < 0x80:
            return result, at
        shift += 7


def _fields(data: bytes) -> Generator[tuple[int, int | bytes]]:
    at = 0
    while at < len(data):
        key, at = _read_varint(data, at)
        kind = key & 7
        if kind == _VARINT:
            value, at = _read_varint(data, at)
            yield key >> 3, value
            continue
        if kind == _BYTES:
            size, at = _read_varint(data, at)
        elif kind in (_I64, _I32):
            size = 8 if kind == _I64 else 4
        else:
            raise ValueError(f"wire type {kind}")
        yield key >> 3, data[at : at + size]
        at += size


def _parts(data: bytes, number: int) -> list[bytes]:
    return [v for n, v in _fields(data) if n == number and isinstance(v, bytes)]


def _text(data: bytes, number: int) -> str:
    return b"".join(_parts(data, number)[-1:]).decode()


def _number(data: bytes, number: int) -> int:
    return next((v for n, v in _fields(data) if n == number and isinstance(v, int)), 0)


def _typed(name: str, message: bytes) -> bytes:
    return _field(1, name) + _field(2, message)


class XrayServer:
    def __init__(self, target: str, tag: str, flow: str = "") -> None:
        self._tag = tag
        self._flow = flow
        self._channel = grpc.insecure_channel(target, options=_RETRY)

    def close(self) -> None:
        self._channel.close()

    def _call(self, method: str, request: bytes) -> bytes:
        call = self._channel.unary_unary(
            method, request_serializer=bytes, response_deserializer=bytes
        )
        try:
            return call(request, timeout=3)
        except grpc.RpcError as exc:
            # The details can hold a client name, never a UUID.
            code = exc.code().name if isinstance(exc, grpc.Call) else type(exc).__name__
            raise BackendError(f"Xray API: {code}") from exc

    def users(self) -> dict[str, str]:
        answer = self._call(_HANDLER + "GetInboundUsers", _field(1, self._tag))
        result: dict[str, str] = {}
        for user in _parts(answer, 1):
            account = b"".join(_parts(user, 3))
            result[_text(user, 2)] = _text(b"".join(_parts(account, 2)), 1)
        return result

    def _alter(self, operation: str, message: bytes) -> None:
        typed = _typed(f"xray.app.proxyman.command.{operation}", message)
        self._call(_HANDLER + "AlterInbound", _field(1, self._tag) + _field(2, typed))

    def add(self, email: str, uuid: str) -> None:
        fields = _field(1, uuid) + (_field(2, self._flow) if self._flow else b"")
        account = _typed("xray.proxy.vless.Account", fields)
        self._alter("AddUserOperation", _field(1, _field(2, email) + _field(3, account)))

    def remove(self, email: str) -> None:
        self._alter("RemoveUserOperation", _field(1, email))

    def take_traffic(self) -> dict[str, tuple[int, int]]:
        answer = self._call(_STATS + "QueryStats", _field(1, "user>>>") + _field(2, 1))
        return parse_traffic((_text(s, 1), _number(s, 2)) for s in _parts(answer, 1))


def parse_traffic(stats: Iterable[tuple[str, int]]) -> dict[str, tuple[int, int]]:
    result: dict[str, tuple[int, int]] = {}
    for name, value in stats:
        match name.split(">>>"):
            case ["user", email, "traffic", "uplink" | "downlink" as way] if value:
                up, down = result.get(email, (0, 0))
                result[email] = (up + value, down) if way == "uplink" else (up, down + value)
            case _:
                pass
    return result


def canonical(key: str) -> str:
    """The UUID that Xray makes of a key. A panel accepts any text of up to 30 bytes."""
    try:
        return str(UUID(key))
    except ValueError:
        return str(uuid5(UUID(int=0), key))


def sync(server: SyncedServer, keys: Mapping[str, str], prefix: str) -> int:
    """Make the server accept exactly these clients. Names without the prefix come
    from its config file and stay. One refused client doesn't keep the others out."""
    wanted = {email: canonical(key) for email, key in keys.items()}
    refused: BackendError | None = None
    present = {e: u for e, u in server.users().items() if e.startswith(prefix)}
    changes = 0
    for email, uuid in present.items():
        if wanted.get(email) != uuid:
            server.remove(email)
            changes += 1
    for email, uuid in wanted.items():
        if present.get(email) != uuid:
            try:
                server.add(email, uuid)
                changes += 1
            except BackendError as exc:
                refused = exc
    if refused:
        raise refused
    return changes
