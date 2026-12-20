import csv
import hashlib
import io
import json
import re
from collections import Counter
from datetime import datetime
from typing import NamedTuple


class InvalidCDR(ValueError):
    pass


class CallRecord(NamedTuple):
    record_key: str
    started: int
    caller: str
    original: str
    destination: str
    connected: int
    duration: int
    redirect: str
    has_connect_field: bool
    source_fields: str

    @property
    def core(self):
        return (self.started, self.caller, self.original, self.destination, self.connected, self.duration)


class CmrRecord(NamedTuple):
    record_key: str
    source_fields: str


def encode(row):
    return json.dumps(row, ensure_ascii=False, separators=(",", ":"), sort_keys=True)


PRIVATE_FIELDS = {"authorizationcodevalue", "authorizationcode", "clientmattercode", "password", "pin"}


def redact_fields(row):
    """Keep billing secrets out of new source JSON and legacy web views."""
    return {
        key: "Скрыто" if value and re.sub(r"[\s_-]", "", key.casefold()) in PRIVATE_FIELDS else value
        for key, value in row.items()
    }


REQUIRED = {
    "cdrRecordType",
    "dateTimeOrigination",
    "callingPartyNumber",
    "originalCalledPartyNumber",
    "finalCalledPartyNumber",
    "dateTimeConnect",
    "duration",
}


def number_field(row, field, maximum):
    return unsigned_number(row[field], field, maximum)


def unsigned_number(value, field, maximum):
    if not value.isascii() or not value.isdecimal() or len(value) > 12 or int(value) > maximum:
        raise InvalidCDR(f"некорректное значение поля {field}")
    return int(value)


def parse_native(rows, collection):
    # Native CUCM files include a type row. Also accept header-only CSV exports.
    counts = Counter()
    for index, row in enumerate(rows):
        record_type = row["cdrRecordType"]
        if index == 0 and record_type.strip().upper() in {"INTEGER", "INT"}:
            continue
        if record_type == "0":
            continue
        if record_type != "1":
            raise InvalidCDR("неизвестный тип записи")
        pkid = row.get("pkid", "").strip().lower()
        key = "pkid:" + pkid if pkid else archive_key("native", collection, row, counts)
        yield cdr_values(row, key)


def cdr_values(row, key):
    started = number_field(row, "dateTimeOrigination", 253402214399)
    if started == 0:
        raise InvalidCDR("пустое время начала вызова")
    return CallRecord(
        key,
        started,
        row["callingPartyNumber"],
        row["originalCalledPartyNumber"],
        row["finalCalledPartyNumber"],
        number_field(row, "dateTimeConnect", 253402214399),
        number_field(row, "duration", 2147483647),
        row.get("lastRedirectDn", ""),
        True,
        encode(redact_fields(row)),
    )


def cmr_name(name):
    normalized = name.casefold().replace("_", "")
    return "cdrrecordtype" if normalized == "cmrrecordtype" else normalized


CMR_REQUIRED = ("cdrRecordType", "globalCallID_callManagerId", "globalCallID_callId")
CMR_ID_FIELDS = {cmr_name(key) for key in CMR_REQUIRED[1:]}
CMR_COUNTERS = {
    "numberpacketssent",
    "numberoctetssent",
    "numberpacketsreceived",
    "numberoctetsreceived",
    "numberpacketslost",
    "jitter",
    "latency",
    "duration",
}
CMR_VIDEO_COUNTERS = {
    "videoduration",
    "numbervideopacketssent",
    "numbervideooctetssent",
    "numbervideopacketsreceived",
    "numbervideooctetsreceived",
    "numbervideopacketslost",
    "videoaveragejitter",
    "videoroundtriptime",
}
CMR_COUNTERS.update(key + suffix for key in CMR_VIDEO_COUNTERS for suffix in ("", "channel2"))
CMR_MARKERS = (
    CMR_ID_FIELDS | {"datetimestamp", "varvqmetrics", "callidentifier"} | (CMR_COUNTERS - {"duration"})
)

# Some exports wrap a CiscoTxVM="..." or CiscoRxVM="..." string in CSV quotes
# without doubling the embedded pair. Keep strict CSV handling everywhere else.
_NESTED_METRICS = re.compile(
    r'(^|,)"(CiscoTxVM|CiscoRxVM|(?:var)?VQMetrics)="([ \t]*[\w.-]+=[^"\r\n]*)""(?=,|[\r\n]|$)', re.IGNORECASE
)


def cmr_lines(stream):
    for line in stream:
        yield _NESTED_METRICS.sub(r'\1"\2=""\3"""', line)


def cmr_fields(row, columns):
    """Validate CMR numbers while keeping original names and values for source_fields."""
    for key, name in columns.items():
        value = row[name].strip()
        if not value and key not in CMR_ID_FIELDS:
            continue
        if key in CMR_ID_FIELDS or key in {
            "callidentifier",
            "origlegcallidentifier",
            "nodeid",
            "datetimestamp",
        }:
            maximum = 253402214399 if key == "datetimestamp" else 4294967295
            number = unsigned_number(value, name, maximum)
            if not number and key in CMR_ID_FIELDS:
                raise InvalidCDR(f"требуется положительное значение поля {name}")
            value = str(number)
        elif key in CMR_COUNTERS:
            # Received packets include duplicates, so RTP loss may be negative.
            loss = key.removesuffix("channel2") in {"numberpacketslost", "numbervideopacketslost"}
            if not re.fullmatch(r"-?[0-9]{1,19}" if loss else r"[0-9]{1,19}", value):
                raise InvalidCDR(f"некорректное значение поля {name}")
            number = int(value)
            if not -(2**63) <= number < 2**63:
                raise InvalidCDR(f"значение поля {name} вне диапазона")
            value = str(number)
        yield key, value


def parse_cmr(rows, columns):
    for index, row in enumerate(rows):
        record_type = row[columns["cdrrecordtype"]].strip()
        if index == 0 and record_type.upper() in {"INTEGER", "INT"}:
            if not all(
                row[columns[k]].strip().upper() in {"INTEGER", "INT", "BIGINT"} for k in CMR_ID_FIELDS
            ):
                raise InvalidCDR("некорректная строка типов CMR")
            continue
        if record_type != "2":
            raise InvalidCDR("для CMR требуется cdrRecordType=2")
        fields = dict(cmr_fields(row, columns))
        pkid = fields.get("pkid", "").lower()
        if pkid:
            key = "cmr-pkid:" + pkid
        else:
            key = "cmr:" + hashlib.sha256(encode(fields).encode("utf-8")).hexdigest()
        yield CmrRecord(key, encode(redact_fields(row)))


REPORT_FIELDS = {
    "Дата и время вызова",
    "Кто звонил",
    "originalCalledPartyNumber",
    "finalCalledPartyNumber",
    "lastRedirectDn",
    "Продолжительность",
}
SHEET_FIELDS = (REQUIRED - {"cdrRecordType"}) | {"dateTimeDisconnect", "lastRedirectDn"}


def archive_key(kind, collection, row, counts):
    # A flat report can contain several indistinguishable legs, even at the same second.
    payload = encode([kind, collection, row]).encode("utf-8")
    digest = hashlib.sha256(payload).hexdigest()
    counts[digest] += 1
    prefix = "native" if kind == "native" else "archive"
    return f"{prefix}:{digest}:{counts[digest]}"


def report_rows(rows, collection, zone):
    counts = Counter()
    for row in rows:
        try:
            local = datetime.strptime(row["Дата и время вызова"], "%Y-%m-%d %H:%M:%S")
            started = int(local.replace(tzinfo=zone).timestamp())
        except (ValueError, OverflowError, OSError) as exc:
            raise InvalidCDR("некорректное время начала вызова") from exc
        if not 0 < started <= 253402214399:
            raise InvalidCDR("некорректное время начала вызова")
        duration = re.fullmatch(r"([0-9]{1,8}):([0-5][0-9]):([0-5][0-9])", row["Продолжительность"])
        if not duration:
            raise InvalidCDR("ожидается продолжительность Ч:ММ:СС")
        h, m, s = map(int, duration.groups())
        yield CallRecord(
            archive_key("report", collection, row, counts),
            started,
            row["Кто звонил"],
            row["originalCalledPartyNumber"],
            row["finalCalledPartyNumber"],
            0,
            h * 3600 + m * 60 + s,
            row["lastRedirectDn"],
            False,
            encode(redact_fields(row)),
        )


def workbook_rows(raw, collection):
    try:
        from openpyxl import load_workbook
    except ImportError as exc:
        raise InvalidCDR("для импорта XLSX требуется пакет openpyxl") from exc
    book = load_workbook(raw, read_only=True, data_only=True, keep_links=False)
    matched = False
    counts = Counter()
    try:
        for sheet in book.worksheets:
            rows = sheet.values
            header = next(rows, ())
            if not SHEET_FIELDS.issubset(header):
                continue
            matched = True
            # Use original Cisco columns. Spreadsheet display columns are calculated copies.
            indices = {
                key: i
                for i, key in enumerate(header)
                if isinstance(key, str) and key.isascii() and key.isidentifier()
            }
            if any(header.count(key) > 1 for key in indices):
                raise InvalidCDR(f"{sheet.title}: повторяющиеся имена полей")
            for n, values in enumerate(rows, 2):
                row = {key: "" if values[i] is None else str(values[i]) for key, i in indices.items()}
                if not any(row.values()):
                    continue
                try:
                    key = archive_key("workbook", collection, row, counts)
                    yield cdr_values(row, key)
                except InvalidCDR as exc:
                    raise InvalidCDR(f"{sheet.title}, строка {n}: {exc}") from exc
    finally:
        book.close()
    if not matched:
        raise InvalidCDR("в книге нет листа с исходными полями CDR")


def csv_rows(reader, header):
    for fields in reader:
        if not fields:
            continue
        if len(fields) != len(header):
            raise InvalidCDR("число значений отличается от числа полей")
        if any("\0" in value for value in fields):
            raise InvalidCDR("нулевой байт в CSV")
        yield dict(zip(header, fields))


def parse_file(raw, name, collection, report_zone, native_only=False):
    if name.lower().endswith(".xlsx"):
        if native_only:
            raise InvalidCDR("ожидается исходная выгрузка CDR или CMR")
        try:
            yield from workbook_rows(raw, collection)
        except InvalidCDR:
            raise
        except Exception as exc:
            # A damaged workbook can fail during open or lazy sheet iteration.
            # Keep third-party ZIP, XML and workbook errors at the import boundary.
            raise InvalidCDR(f"не удалось прочитать XLSX ({type(exc).__name__})") from exc
        return
    reader = None
    offset = 0
    try:
        with io.TextIOWrapper(raw, encoding="utf-8-sig", newline="") as stream:
            first = stream.readline()
            report = REPORT_FIELDS.issubset(next(csv.reader([first], delimiter=";")))
            if report and native_only:
                raise InvalidCDR("ожидается исходная выгрузка CDR или CMR")
            stream.seek(0)
            reader = csv.reader(stream, delimiter=";" if report else ",", strict=True)
            header = next(reader, [])
            if not header:
                raise InvalidCDR("отсутствует заголовок CSV")
            if any("\0" in name for name in header):
                raise InvalidCDR("нулевой байт в заголовке CSV")
            if len(header) != len(set(header)):
                raise InvalidCDR("повторяющиеся имена полей")
            columns = {cmr_name(name): name for name in header}
            if not report and not REQUIRED.issubset(header) and CMR_MARKERS.intersection(columns):
                if len(columns) != len(header):
                    raise InvalidCDR("повторяющиеся имена полей CMR")
                missing = [key for key in CMR_REQUIRED if cmr_name(key) not in columns]
                if missing:
                    raise InvalidCDR("отсутствуют поля CMR " + ", ".join(missing))
                offset = reader.line_num
                reader = csv.reader(cmr_lines(stream), strict=True)
                yield from parse_cmr(csv_rows(reader, header), columns)
                return
            missing = (REPORT_FIELDS if report else REQUIRED).difference(header)
            if missing:
                raise InvalidCDR("отсутствуют поля " + ", ".join(sorted(missing)))
            rows = csv_rows(reader, header)
            if report:
                yield from report_rows(rows, collection, report_zone)
            else:
                yield from parse_native(rows, collection)
    except (InvalidCDR, csv.Error, UnicodeError) as exc:
        line = max(offset + reader.line_num, 1) if reader is not None else 1
        raise InvalidCDR(f"строка {line}: {exc}") from exc
