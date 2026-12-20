"""Restrict the HTTP Host even when a foreign DNS name resolves to loopback."""

import os
import re

from starlette.middleware import Middleware
from starlette.responses import PlainTextResponse
from starlette.types import ASGIApp, Receive, Scope, Send

_LOCAL = {b"127.0.0.1", b"localhost", b"[::1]"}
_LABEL = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?")
_AUTHORITY = re.compile(rb"([a-z0-9.-]{1,253}|\[::1\])(?::([0-9]{1,5}))?")


def host_middleware() -> Middleware:
    """Validate additional proxy hostnames before starting the server."""
    hosts = _LOCAL.copy()
    extra = os.environ.get("CDR_ALLOWED_HOSTS", "").strip()
    if extra:
        for item in extra.split(","):
            name = item.strip()
            if (
                not name.isascii()
                or len(name) > 253
                or not all(_LABEL.fullmatch(label) for label in name.lower().split("."))
            ):
                raise ValueError("CDR_ALLOWED_HOSTS должен содержать точные имена без схемы, порта и *.")
            hosts.add(name.lower().encode("ascii"))
    return Middleware(HostGuard, hosts=frozenset(hosts))


class HostGuard:
    def __init__(self, app: ASGIApp, hosts: frozenset[bytes]):
        self.app = app
        self.hosts = hosts

    def allowed(self, scope: Scope) -> bool:
        # Never trust X-Forwarded-Host or pick one of several Host headers.
        values = [value for key, value in scope["headers"] if key.lower() == b"host"]
        if len(values) != 1:
            return False
        match = _AUTHORITY.fullmatch(values[0].lower())
        if not match or match[1] not in self.hosts:
            return False
        return match[2] is None or 1 <= int(match[2]) <= 65535

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] in {"http", "websocket"} and not self.allowed(scope):
            if scope["type"] == "websocket":
                await send({"type": "websocket.close", "code": 1008})
                return
            response = PlainTextResponse(
                "Недопустимый заголовок Host.", status_code=400, headers={"Cache-Control": "no-store"}
            )
            await response(scope, receive, send)
            return
        await self.app(scope, receive, send)
