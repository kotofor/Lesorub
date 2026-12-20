"""Handle finished CUCM uploads outside the ASGI event loop."""

import secrets
import shutil
import sqlite3
import tempfile
from pathlib import Path

from starlette.concurrency import run_in_threadpool
from starlette.datastructures import UploadFile
from starlette.exceptions import HTTPException

from .store import DEFAULT_COLLECTION, FileChanged, InvalidCDR, connection, import_batch

MAX_FILES = 50
MAX_MIB = 64


def _process(db, collection, files):
    results = []
    with tempfile.TemporaryDirectory(prefix="cucm-upload-") as directory:
        for upload in files:
            # Never use a browser-supplied path for local writes.
            name = Path(upload.filename.replace("\\", "/")).name
            result = {"name": name, "error": "", "counts": None}
            results.append(result)
            if not name or name in {".", ".."} or any(ord(c) < 32 for c in name):
                result["error"] = "Некорректное имя файла."
                continue
            if name.lower().endswith((".part", ".tmp", ".partial", ".gz", ".zip", ".xlsx")):
                result["error"] = "Выберите готовую текстовую выгрузку CDR или CMR."
                continue
            path = Path(directory) / "data"
            try:
                with path.open("wb") as target:
                    shutil.copyfileobj(upload.file, target)
                result["counts"] = import_batch(
                    db, path, source=f"upload:///{name}", collection=collection, native_only=True
                )
            except InvalidCDR as exc:
                result["error"] = str(exc)
            except OSError, sqlite3.Error, FileChanged:
                result["error"] = "Файл не удалось обработать. Проверьте доступность базы и повторите импорт."
    return results


async def receive_files(request, db, token):
    if request.headers.get("sec-fetch-site", "same-origin") != "same-origin":
        raise HTTPException(403, "Загружайте файлы со страницы импорта журнала.")
    length = request.headers.get("content-length", "")
    if not length.isascii() or not length.isdigit() or len(length) > 12:
        raise HTTPException(411, "Для загрузки нужен размер запроса.")
    if int(length) > MAX_MIB * 1024**2:
        raise HTTPException(
            413, f"Размер запроса превышает {MAX_MIB} МБ. Разделите файлы на несколько загрузок."
        )
    if request.headers.get("content-type", "").split(";")[0].strip().lower() != "multipart/form-data":
        raise HTTPException(415, "Откройте форму импорта CDR и CMR.")
    async with request.form(max_files=MAX_FILES, max_fields=3, max_part_size=2048) as form:
        submitted = form.get("token")
        if not isinstance(submitted, str) or not secrets.compare_digest(submitted.encode(), token.encode()):
            raise HTTPException(403, "Обновите страницу импорта и повторите загрузку.")
        collection = form.get("collection", DEFAULT_COLLECTION)
        if not isinstance(collection, str) or len(collection) > 255 or any(ord(c) < 32 for c in collection):
            raise HTTPException(400, "Укажите корректное название источника.")
        collection = collection.strip() or DEFAULT_COLLECTION
        files = [f for f in form.getlist("files") if isinstance(f, UploadFile) and f.filename]
        if not files:
            raise HTTPException(400, "Выберите файлы CDR или CMR.")
        return collection, await run_in_threadpool(_process, db, collection, files)


def import_overview(db):
    with connection(db) as conn:
        conn.execute("BEGIN")
        names = [
            r[0]
            for r in conn.execute("SELECT collection FROM calls UNION SELECT collection FROM cmrs ORDER BY 1")
        ]
        sources = conn.execute("""
            SELECT collection, count(*) AS total, count(call_id) AS matched,
                   count(DISTINCT call_id) AS calls, sum(reason='ambiguous') AS ambiguous
            FROM cmrs GROUP BY collection ORDER BY collection
        """).fetchall()
    return names, sources
