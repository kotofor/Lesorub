import argparse
import asyncio
import getpass
import logging
import os
import re
import shutil
import sqlite3
import sys
import tempfile
import threading
import tomllib
from contextlib import asynccontextmanager
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from .auth import add_user, change_password, delete_user, list_users
from .collector import Scan, SftpSource, scan
from .store import DEFAULT_COLLECTION, import_file, initialize

SAMPLE = Path(__file__).resolve().parent.parent / "examples" / "cdr_Demo_01_202611240900_1"
SAMPLE_CMR = SAMPLE.with_name("cmr_Demo_01_202611240900_1")
LOG = logging.getLogger("calllog")


def data_path(variable, filename):
    configured = os.environ.get(variable)
    if configured:
        return Path(configured).expanduser()
    # Keep existing databases and inboxes together, even across a project rename.
    share = Path.home() / ".local/share"
    root = share / "cucm-calllog"
    try:
        root.lstat()
    except FileNotFoundError:
        root = share / "lesorub"
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    if root.is_symlink() or root.stat().st_uid != os.getuid() or root.stat().st_mode & 0o077:
        raise ValueError(f"Доступ к {root} должен быть только у владельца приложения (0700).")
    return root / filename


def build_app(db, zone, pattern, inbox=None, remote=None, interval=30, *, demo=False):
    from .web import Journal, create_app

    if demo and (inbox is not None or remote is not None):
        raise ValueError("В деморежиме сбор файлов недоступен.")
    journal = Journal(db, zone, pattern, demo=demo)

    def collect(stop):
        while not stop.is_set():
            try:
                report = scan(db, inbox, remote, stop=stop)
                journal.scan_errors = bool(report.errors)
                if report.added or report.cmr_added:
                    LOG.info("Добавлено вызовов: %d. Записей CMR: %d", report.added, report.cmr_added)
            except Exception:
                # A failed poll must not disable later imports or hide stale data.
                journal.scan_errors = True
                LOG.exception("Ошибка цикла импорта")
            stop.wait(interval)

    @asynccontextmanager
    async def lifespan(app):
        stop = threading.Event()
        async with asyncio.TaskGroup() as tasks:
            if inbox is not None:
                tasks.create_task(asyncio.to_thread(collect, stop), name="cdr-collector")
            try:
                yield
            finally:
                stop.set()

    return create_app(journal, lifespan=lifespan)


def serve(db, zone, pattern, port, inbox=None, remote=None, interval=30, *, host="127.0.0.1", demo=False):
    try:
        import uvicorn

        app = build_app(db, zone, pattern, inbox, remote, interval, demo=demo)
    except ModuleNotFoundError as exc:
        raise ValueError(
            f"Модуль {exc.name} не найден. Используйте .venv/bin/python вместо системного Python. "
            "Для установки зависимостей выполните uv sync --locked."
        ) from exc

    # Query strings contain phone numbers. Keep the listener private and access logging disabled.
    uvicorn.run(
        app,
        host=host,
        port=port,
        workers=1,
        lifespan="on",
        ws="none",
        access_log=False,
        server_header=False,
        proxy_headers=False,
        limit_concurrency=64,
        timeout_keep_alive=5,
        timeout_graceful_shutdown=15,
    )


def manage_users(db, args):
    if args.action == "list-users":
        for name in list_users(db):
            print(name)
    elif args.action == "delete-user":
        delete_user(db, args.login)
        print("Пользователь удалён. Сеансы завершены.")
    else:
        if not sys.stdin.isatty():
            raise ValueError("Для ввода пароля нужен интерактивный терминал.")
        password = getpass.getpass("Пароль (15–256 символов): ")
        if password != getpass.getpass("Повторите пароль: "):
            raise ValueError("Пароли не совпадают.")
        if args.action == "add-user":
            add_user(db, args.login, password)
            print("Пользователь создан.")
        else:
            change_password(db, args.login, password)
            print("Пароль изменён. Сеансы завершены.")


def main():
    os.umask(0o077)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    parser = argparse.ArgumentParser(description="Lesorub — детализация вызовов Cisco Unified CM")
    with (Path(__file__).resolve().parent.parent / "pyproject.toml").open("rb") as metadata:
        version = tomllib.load(metadata)["project"]["version"]
    parser.add_argument("--version", action="version", version=f"Lesorub {version}", help="показать версию")
    sub = parser.add_subparsers(dest="action", required=True)
    for action, help_text, port in (
        ("serve", "журнал и автоматический импорт", 8080),
        ("demo", "журнал с учебными данными", 8081),
    ):
        command = sub.add_parser(action, help=help_text)
        command.add_argument("--port", type=int, default=port)
        if action == "serve":
            command.add_argument(
                "--host",
                choices=("127.0.0.1", "0.0.0.0"),
                default="127.0.0.1",
                help="0.0.0.0 только внутри изолированного контейнера",
            )
    for action, description in (
        ("add-user", "создать пользователя"),
        ("passwd", "сменить пароль и завершить сеансы"),
        ("delete-user", "удалить пользователя и завершить сеансы"),
    ):
        sub.add_parser(action, help=description).add_argument("login")
    sub.add_parser("list-users", help="список пользователей")
    sub.add_parser("scan", help="один проход по настроенным источникам")
    importer = sub.add_parser("import-file", help="импорт завершённых файлов CDR, CMR и архивных отчётов")
    importer.add_argument("files", type=Path, nargs="+")
    importer.add_argument("--collection", default=DEFAULT_COLLECTION, help="название источника в журнале")
    importer.add_argument(
        "--report-timezone", default="Europe/Moscow", help="часовой пояс дат старого отчёта"
    )
    args = parser.parse_args()
    if args.action in {"serve", "demo"} and not 0 <= args.port <= 65535:
        parser.error("Порт должен быть в диапазоне от 0 до 65535.")
    try:
        if args.action == "demo":
            with tempfile.TemporaryDirectory(prefix="lesorub-demo-") as tmp:
                db = Path(tmp) / "demo.sqlite3"
                initialize(db)
                import_file(db, SAMPLE)
                import_file(db, SAMPLE_CMR)
                serve(db, ZoneInfo("Europe/Moscow"), re.compile("[0-9]{4}"), args.port, demo=True)
            return 0
        host = os.environ.get("CDR_SFTP_HOST")
        if args.action in {"serve", "scan"} and host and not shutil.which("sftp"):
            raise ValueError(
                "Задан CDR_SFTP_HOST, но клиент sftp не найден. "
                "В Docker пересоберите образ с LESORUB_VARIANT=full. "
                "Для запуска без Docker установите клиент OpenSSH."
            )
        db = data_path("CDR_DB", "calls.sqlite3")
        initialize(db)
        if args.action in {"list-users", "add-user", "passwd", "delete-user"}:
            manage_users(db, args)
            return 0
        if args.action == "import-file":
            report = Scan()
            collection = args.collection.strip()
            if not collection:
                raise ValueError("укажите непустое название источника")
            report_zone = ZoneInfo(args.report_timezone)
            for path in args.files:
                if path.is_file():
                    report.load(db, path, collection=collection, report_zone=report_zone)
                else:
                    LOG.error("Файл не найден: %s", path)
                    report.errors += 1
        else:
            inbox = data_path("CDR_INBOX", "inbox")
            inbox.mkdir(mode=0o700, parents=True, exist_ok=True)
            remote = SftpSource(host, os.environ.get("CDR_SFTP_DIR", ".")) if host else None
            if args.action == "serve":
                interval = int(os.environ.get("CDR_INTERVAL", "30"))
                if not 1 <= interval <= threading.TIMEOUT_MAX:
                    raise ValueError("Укажите допустимое число секунд для CDR_INTERVAL")
                zone = ZoneInfo(os.environ.get("CDR_TIMEZONE", "Europe/Moscow"))
                pattern = re.compile(os.environ.get("CDR_INTERNAL_PATTERN", "[0-9]{4}"))
                serve(db, zone, pattern, args.port, inbox, remote, interval, host=args.host)
                return 0
            report = scan(db, inbox, remote)
        LOG.info(
            "Добавлено вызовов: %d. Записей CMR: %d. Ожидают завершения: %d. Ошибок: %d.",
            report.added,
            report.cmr_added,
            report.pending,
            report.errors,
        )
        return int(bool(report.errors or (args.action == "import-file" and report.pending)))
    except (ValueError, OSError, OverflowError, sqlite3.Error, re.PatternError, ZoneInfoNotFoundError) as exc:
        parser.exit(1, f"Ошибка: {exc}\n")


if __name__ == "__main__":
    raise SystemExit(main())
