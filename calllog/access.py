"""Access checks cover the whole application, including exports and POST bodies."""

import asyncio
import hmac
import os
import secrets
import time
from urllib.parse import parse_qsl

from starlette.concurrency import run_in_threadpool
from starlette.exceptions import HTTPException
from starlette.requests import Request
from starlette.responses import HTMLResponse, PlainTextResponse, RedirectResponse

from . import auth

HEADERS = {
    "Cache-Control": "no-store",
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    "Content-Security-Policy": "default-src 'none'; style-src 'self'; form-action 'self'; frame-ancestors 'none'; base-uri 'none'",
}


def redirect(path):
    return RedirectResponse(path, status_code=303, headers=HEADERS)


async def form_fields(request, expected):
    if request.headers.get("sec-fetch-site", "same-origin") != "same-origin":
        raise HTTPException(403, "Отправьте форму со страницы журнала.")
    content_type = request.headers.get("content-type", "").partition(";")[0].strip().lower()
    if content_type != "application/x-www-form-urlencoded":
        raise HTTPException(415, "Откройте форму в журнале.")
    data = bytearray()
    async for chunk in request.stream():
        if len(data) + len(chunk) > 4096:
            raise HTTPException(413, "Слишком большой запрос.")
        data.extend(chunk)
    try:
        pairs = parse_qsl(
            data.decode(), max_num_fields=len(expected), keep_blank_values=True, errors="strict"
        )
    except ValueError:
        raise HTTPException(400, "Некорректная форма.") from None
    if {key for key, _ in pairs} != expected:
        raise HTTPException(400, "Заполните все поля формы.")
    return dict(pairs)


class Access:
    def __init__(self, journal, templates):
        self.journal = journal
        self.templates = templates
        self.key = secrets.token_bytes(32)
        flag = os.environ.get("CDR_SECURE_COOKIE", "0")
        if flag not in ("0", "1"):
            raise ValueError("CDR_SECURE_COOKIE принимает 0 или 1.")
        self.secure = flag == "1"
        self.cookie = ("__Host-" if self.secure else "") + "calllog_session"
        self.nonce = self.cookie + "_login"
        # One Uvicorn worker. Bound both hashing memory and the number of failed attempts.
        self.slots = asyncio.Semaphore(2)
        self.attempts = {}

    def csrf(self, kind, value):
        return hmac.digest(self.key, (kind + ":" + value).encode(), "sha256").hex()

    def set_cookie(self, response, name, value, seconds):
        response.set_cookie(
            name, value, max_age=seconds, secure=self.secure, httponly=True, samesite="strict"
        )

    def login_page(self, error="", status=200):
        nonce = secrets.token_urlsafe(32)
        html = self.templates.get_template("login.html").render(
            zone=self.journal.zone.key, user=None, error=error, csrf=self.csrf("login", nonce)
        )
        response = HTMLResponse(html, status_code=status, headers=HEADERS)
        self.set_cookie(response, self.nonce, nonce, 900)
        return response

    def reserve(self, username):
        now = time.monotonic()
        self.attempts = {k: v for k, v in self.attempts.items() if v[0] > now - 60}
        if len(self.attempts) >= 30 or sum(v[1] == username for v in self.attempts.values()) >= 5:
            return None
        ticket = object()
        self.attempts[ticket] = (now, username)
        return ticket

    async def login(self, request):
        if request.scope["state"]["user"] or self.journal.demo:
            return redirect("/")
        if request.method != "POST":
            return self.login_page()
        form = await form_fields(request, {"username", "password", "csrf"})
        nonce = request.cookies.get(self.nonce)
        if not nonce or not secrets.compare_digest(self.csrf("login", nonce).encode(), form["csrf"].encode()):
            return self.login_page("Форма устарела. Введите данные ещё раз.", 403)
        username = form["username"].strip()
        ticket = self.reserve(username.lower())
        if ticket is None:
            response = self.login_page("Слишком много попыток. Повторите вход через минуту.", 429)
            response.headers["Retry-After"] = "60"
            return response
        async with self.slots:
            token = await run_in_threadpool(auth.login, self.journal.db, username, form["password"])
        if not token:
            return self.login_page("Неверный логин или пароль.", 401)
        self.attempts.pop(ticket, None)
        response = redirect("/")
        self.set_cookie(response, self.cookie, token, auth.SESSION_SECONDS)
        self.set_cookie(response, self.nonce, "", 0)
        return response

    async def logout(self, request):
        form = await form_fields(request, {"csrf"})
        if not secrets.compare_digest(request.state.csrf.encode(), form["csrf"].encode()):
            raise HTTPException(403, "Обновите страницу и повторите выход.")
        await run_in_threadpool(auth.logout, self.journal.db, request.cookies.get(self.cookie))
        response = redirect("/login")
        self.set_cookie(response, self.cookie, "", 0)
        return response


class SessionGate:
    def __init__(self, app, access):
        self.app = app
        self.access = access

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or scope["path"] in ("/style.css", "/healthz"):
            return await self.app(scope, receive, send)
        state = scope.setdefault("state", {})
        state.update(user=None, csrf=None)
        if self.access.journal.demo:
            # Only the ephemeral CLI demo exposes synthetic data. Never accept uploads here.
            if scope["method"] not in {"GET", "HEAD"} or scope["path"] == "/import":
                return await PlainTextResponse(
                    "Учебный журнал доступен только для чтения.", 403, headers=HEADERS
                )(scope, receive, send)
        else:
            token = Request(scope).cookies.get(self.access.cookie)
            user = await run_in_threadpool(auth.current_user, self.access.journal.db, token)
            if user:
                state.update(user=user, csrf=self.access.csrf("session", token))
            elif scope["path"] != "/login":
                response = (
                    redirect("/login")
                    if scope["method"] in {"GET", "HEAD"}
                    else PlainTextResponse("Требуется вход в журнал.", 401, headers=HEADERS)
                )
                return await response(scope, receive, send)
        await self.app(scope, receive, send)


async def health(request):
    return PlainTextResponse("ok", headers=HEADERS)
