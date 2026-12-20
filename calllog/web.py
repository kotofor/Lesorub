from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from functools import partial
from pathlib import Path
from re import Pattern
from tempfile import SpooledTemporaryFile
from urllib.parse import urlencode
from zoneinfo import ZoneInfo

from jinja2 import Environment, FileSystemLoader, StrictUndefined, select_autoescape
from starlette.applications import Starlette
from starlette.concurrency import run_in_threadpool
from starlette.exceptions import HTTPException
from starlette.middleware import Middleware
from starlette.requests import Request
from starlette.responses import HTMLResponse, PlainTextResponse, Response, StreamingResponse
from starlette.routing import Route

from .access import HEADERS, Access, SessionGate, health
from .details import call_details
from .diagnostics import reports_for_call
from .excel import write_workbook
from .hosts import host_middleware
from .presentation import call_direction, call_status
from .quality import LEVELS, METRICS, quality_filters, warnings
from .store import DEFAULT_COLLECTION, PAGE_SIZE, connection, get_call, select_calls
from .uploads import MAX_FILES, MAX_MIB, import_overview, receive_files

ASSETS = Path(__file__).with_name("assets")
TEMPLATES = Environment(
    loader=FileSystemLoader(ASSETS),
    autoescape=select_autoescape(["html"]),
    undefined=StrictUndefined,
    trim_blocks=True,
    lstrip_blocks=True,
)
CSS = (ASSETS / "style.css").read_bytes()
DIRECTIONS = {"all": "Все направления", "in": "Входящие", "out": "Исходящие"}


def date_bound(value, zone, *, inclusive_end=False):
    if not value:
        return None
    try:
        day = date.fromisoformat(value)
        if day.isoformat() != value:
            raise ValueError
        if inclusive_end:
            day += timedelta(days=1)
        return int(datetime.combine(day, time.min, zone).timestamp())
    except ValueError, OverflowError, OSError:
        raise ValueError("Укажите корректные даты в календаре.") from None


def duration_text(seconds):
    hours, remainder = divmod(seconds, 3600)
    minutes, seconds = divmod(remainder, 60)
    if hours:
        return f"{hours}:{minutes:02d}:{seconds:02d}"
    return f"{minutes}:{seconds:02d}"


def read_filters(request):
    if request.scope["query_string"].count(b"&") >= 14:
        raise HTTPException(400, "Слишком много параметров.")
    args = request.query_params
    if len(args.multi_items()) != len(args):
        raise HTTPException(400, "Параметры запроса не должны повторяться.")
    number = args.get("number", "").strip()
    return {
        "number": number,
        "direction": args.get("direction", "all") if number else "all",
        "since": args.get("since", ""),
        "until": args.get("until", ""),
        "collection": args.get("collection", ""),
        "quality": args.get("quality", ""),
        **{m.name: args.get(m.name, "").strip() for m in METRICS},
        "cmr": "1" if args.get("cmr") == "1" else "",
    }


def page_number(raw):
    if not raw.isascii() or not raw.isdigit() or len(raw) > 10 or int(raw) < 1:
        raise ValueError("Некорректный номер страницы.")
    return int(raw)


def query_string(filters, page=1, overview=False):
    params = {name: value for name, value in filters.items() if value}
    if params.get("direction") == "all":
        del params["direction"]
    if page > 1:
        params["page"] = page
    if overview:
        params["overview"] = "1"
    return "?" + urlencode(params) if params else ""


class ExcelDownload(StreamingResponse):
    media_type = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"

    def __init__(self, stream, headers):
        self.stream = stream
        headers["Content-Length"] = str(stream.seek(0, 2))
        stream.seek(0)
        super().__init__(iter(partial(stream.read, 128 * 1024), b""), headers=headers)

    async def __call__(self, scope, receive, send):
        # Close the private temporary file even if the client cancels the download.
        with self.stream:
            await super().__call__(scope, receive, send)


def collection_overview(conn, pattern, zone):
    groups = conn.execute("""
        SELECT collection, count(*) AS total, min(started) AS first, max(started) AS last
        FROM calls GROUP BY collection ORDER BY first
    """)
    for group in groups:
        name = group["collection"]
        dates = [datetime.fromtimestamp(group[k], zone).strftime("%d.%m.%Y") for k in ("first", "last")]
        period = dates[0] if dates[0] == dates[1] else " — ".join(dates)
        example = None
        for column in ("caller", "original", "destination", "redirect"):
            numbers = conn.execute(f"SELECT {column} FROM calls WHERE collection=?", (name,))
            example = next((r[0] for r in numbers if r[0] and pattern.fullmatch(r[0])), None)
            if example:
                break
        yield {
            "name": name,
            "period": period,
            "count": f"{group['total']:,}".replace(",", " "),
            "example": example,
        }


@dataclass
class Journal:
    db: Path
    zone: ZoneInfo
    pattern: Pattern[str]
    demo: bool = False
    scan_errors: bool = False

    async def upload(self, request: Request) -> HTMLResponse:
        collection = request.query_params.get("collection") or DEFAULT_COLLECTION
        results = []
        if request.method == "POST":
            collection, results = await receive_files(request, self.db, request.state.csrf)
        names, sources = await run_in_threadpool(import_overview, self.db)
        html = TEMPLATES.get_template("import.html").render(
            demo=self.demo,
            user=request.state.user,
            csrf=request.state.csrf,
            zone=self.zone.key,
            collection=collection,
            token=request.state.csrf,
            results=results,
            names=names,
            sources=sources,
            default=DEFAULT_COLLECTION,
            max_files=MAX_FILES,
            max_mib=MAX_MIB,
        )
        return HTMLResponse(html, headers=HEADERS)

    def selection(self, filters):
        number = filters["number"]
        if number and (len(number) > 64 or not self.pattern.fullmatch(number)):
            if self.pattern.pattern == "[0-9]{4}":
                raise ValueError("Введите четыре цифры внутреннего номера или оставьте поле пустым.")
            raise ValueError("Проверьте формат внутреннего номера или оставьте поле пустым.")
        if filters["direction"] not in DIRECTIONS:
            raise ValueError("Выберите направление из списка.")
        start = date_bound(filters["since"], self.zone)
        end = date_bound(filters["until"], self.zone, inclusive_end=True)
        if start is not None and end is not None and start >= end:
            raise ValueError("Начальная дата должна быть не позже конечной.")
        level, limits = quality_filters(filters)
        return select_calls(
            number,
            filters["direction"],
            start,
            end,
            filters["collection"] or None,
            cmr=bool(filters["cmr"]),
            level=level,
            limits=limits,
        )

    def export(self, request: Request) -> Response:
        filters = read_filters(request)
        try:
            selection = self.selection(filters)
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
        filename = datetime.now(self.zone).strftime("calls-%Y%m%d-%H%M%S.xlsx")
        headers = {**HEADERS, "Content-Disposition": f'attachment; filename="{filename}"'}
        if request.method == "HEAD":
            return Response(media_type=ExcelDownload.media_type, headers=headers)
        # ExcelDownload owns the stream after this handler returns.
        stream = SpooledTemporaryFile(max_size=4 * 1024 * 1024)  # noqa: SIM115
        try:
            with connection(self.db) as conn:
                # One ordered SELECT sees a consistent snapshot during concurrent imports.
                write_workbook(
                    stream,
                    selection.rows(conn),
                    self.zone,
                    filters["number"],
                    filters["direction"],
                    quality=True,
                )
            return ExcelDownload(stream, headers)
        except BaseException:
            stream.close()
            raise

    def detail(self, request: Request) -> HTMLResponse:
        key = request.path_params["call_id"]
        if not (key.isascii() and key.isdecimal() and len(key) <= 19 and 0 < int(key) < 2**63):
            raise HTTPException(404, "Запись вызова не найдена.")
        filters = read_filters(request)
        try:
            page = page_number(request.query_params.get("page", "1"))
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
        with connection(self.db) as conn:
            conn.execute("BEGIN")
            row = get_call(conn, int(key))
            reports = reports_for_call(conn, int(key))
            can_match = conn.execute("SELECT 1 FROM call_keys WHERE call_id=?", (int(key),)).fetchone()
        if row is None:
            raise HTTPException(404, "Запись вызова не найдена.")
        back_query = query_string(filters, page, request.query_params.get("overview") == "1")
        html = TEMPLATES.get_template("detail.html").render(
            row=row,
            can_match=bool(can_match),
            demo=self.demo,
            user=request.state.user,
            csrf=request.state.csrf,
            zone=self.zone.key,
            back_url=f"/{back_query}#call-{row['id']}",
            duration_text=duration_text,
            call_status=call_status,
            **call_details(row, self.zone, reports),
        )
        return HTMLResponse(html, headers=HEADERS)

    def index(self, request: Request) -> HTMLResponse:
        filters = read_filters(request)
        args = request.query_params
        total, page, rows = 0, 1, []
        error = ""
        overview = []
        with connection(self.db) as conn:
            conn.execute("BEGIN")
            last = conn.execute("SELECT max(imported_at) FROM imports").fetchone()[0]
            names = [r[0] for r in conn.execute("SELECT DISTINCT collection FROM calls ORDER BY collection")]
            has_reports = conn.execute("SELECT 1 FROM cmrs WHERE call_id IS NOT NULL LIMIT 1").fetchone()
            try:
                selection = self.selection(filters)
                total, page, rows = selection.page(conn, page_number(args.get("page", "1")))
            except ValueError as exc:
                error = str(exc)
            if names and args.get("overview") == "1":
                overview = list(collection_overview(conn, self.pattern, self.zone))

        def local_time(timestamp):
            return datetime.fromtimestamp(timestamp, self.zone)

        def page_url(target):
            return "/" + query_string(filters, target, bool(overview))

        html = TEMPLATES.get_template("journal.html").render(
            demo=self.demo,
            user=request.state.user,
            csrf=request.state.csrf,
            zone=self.zone.key,
            scan_errors=self.scan_errors,
            updated=local_time(last) if last is not None else None,
            names=names,
            directions=DIRECTIONS,
            filters=filters,
            show_quality=bool(
                has_reports or any(filters[k] for k in ("cmr", "quality", "loss", "jitter", "latency"))
            ),
            levels=LEVELS,
            metrics=METRICS,
            warnings=warnings,
            error=error,
            overview=overview,
            overview_url="/" + query_string(filters, page, not overview),
            export_url="/export.xlsx" + query_string(filters),
            detail_query=query_string(filters, page, bool(overview)),
            rows=rows,
            total=total,
            page=page,
            pages=(total + PAGE_SIZE - 1) // PAGE_SIZE,
            page_url=page_url,
            local_time=local_time,
            call_direction=call_direction,
            call_status=call_status,
            duration_text=duration_text,
        )
        return HTMLResponse(html, status_code=400 if error else 200, headers=HEADERS)


async def stylesheet(request: Request) -> Response:
    return Response(CSS, media_type="text/css", headers=HEADERS)


async def http_error(request: Request, exc: HTTPException) -> Response:
    return PlainTextResponse(
        exc.detail, status_code=exc.status_code, headers={**HEADERS, **(exc.headers or {})}
    )


def create_app(journal: Journal, lifespan=None) -> Starlette:
    # Sync handlers run in Starlette's bounded worker pool, each with its own SQLite connection.
    access = Access(journal, TEMPLATES)
    return Starlette(
        middleware=[host_middleware(), Middleware(SessionGate, access=access)],
        routes=[
            Route("/healthz", health),
            Route("/login", access.login, methods=["GET", "POST"]),
            Route("/logout", access.logout, methods=["POST"]),
            Route("/", journal.index),
            Route("/import", journal.upload, methods=["GET", "POST"]),
            Route("/export.xlsx", journal.export),
            Route("/calls/{call_id}", journal.detail),
            Route("/style.css", stylesheet),
        ],
        lifespan=lifespan,
        exception_handlers={HTTPException: http_error},
    )
