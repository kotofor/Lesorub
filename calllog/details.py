"""Build a call card from one stored record. Missing measurements stay missing."""

import json
from datetime import datetime

from .cisco import cause_label, codec_label, ip_label, termination_label
from .formats import cmr_name, redact_fields
from .quality import LEVELS, grades, loss_label, loss_percent, report_grade

EMPTY = "—"


def source_values(raw):
    try:
        values = json.loads(raw or "{}")
    except ValueError, RecursionError:
        return {}
    if not isinstance(values, dict):
        return {}
    return {name: "" if value is None else str(value) for name, value in redact_fields(values).items()}


def disconnect_time(value, zone):
    if not value.isascii() or not value.isdecimal() or len(value) > 12:
        return None
    try:
        return datetime.fromtimestamp(int(value), zone) if int(value) else None
    except ValueError, OSError, OverflowError:
        return None


def measured(value, unit=""):
    return value + unit if value and value != "0" else EMPTY


def endpoint(fields, side):
    def field(name):
        return fields.get(side + name, "")

    address = ip_label(field("Ipv4v6Addr"))
    ipv4 = ip_label(field("IpAddr"))
    if address == EMPTY:
        address = ipv4
    elif ipv4 not in (EMPTY, address):
        address = f"{address} · {ipv4} (IpAddr)"
    return {
        "Устройство": field("DeviceName") or EMPTY,
        "IP-адрес устройства": address,
        "Узел CUCM": measured(field("NodeId")),
        "Аудиокодек": codec_label(field("MediaCap_payloadCapability")),
        "Звук в одном пакете": measured(field("MediaCap_maxFramesPerPacket"), " мс"),
        "Полоса аудио": measured(field("MediaCap_Bandwidth"), " кбит/с"),
        "IP-адрес медиапотока": ip_label(field("MediaTransportAddress_IP")),
        "Порт медиапотока": measured(field("MediaTransportAddress_Port")),
        "Видеокодек": codec_label(field("VideoCap_Codec")),
        "Причина завершения": cause_label(field("Cause_value")),
        "Инициатор завершения": termination_label(field("CallTerminationOnBehalfOf")),
        "ID участка вызова": fields.get("origLegCallIdentifier" if side == "orig" else "destLegIdentifier")
        or EMPTY,
    }


def report_details(row, zone):
    raw = source_values(row["source_fields"])
    fields = {cmr_name(k): v.strip() for k, v in raw.items()}
    lost, received = row["lost"], row["received"]
    percent = loss_percent(lost, received)
    jitter, latency = row["jitter"], row["latency"]
    return {
        "level": LEVELS[report_grade(lost, received, jitter, latency)],
        "colors": [LEVELS[g].key for g in grades(percent, jitter, latency)],
        "side": {
            "orig": "Вызывающая сторона",
            "dest": "Принимающая сторона",
            "unknown": "Сторона не определена",
        }[row["side"]],
        "number": fields.get("directorynum") or fields.get("directorynumber"),
        "device": fields.get("devicename"),
        "reported": disconnect_time(str(row["reported"]), zone),
        "lost": lost,
        "ratio": loss_label(percent),
        "received": received,
        "sent": row["sent"],
        "jitter": row["jitter"],
        "latency": row["latency"],
        "leg": row["leg"],
        "filename": row["source_file"],
        "fields": sorted(raw.items()),
    }


def call_details(row, zone, reports=()):
    fields = source_values(row["source_fields"])
    origin = endpoint(fields, "orig")
    destination = endpoint(fields, "dest")
    endpoints = [
        (name, value, destination[name])
        for name, value in origin.items()
        if value != EMPTY or destination[name] != EMPTY
    ]
    metadata = [
        ("Источник", row["collection"]),
        ("Имя файла", row["source_file"]),
        ("Кластер", fields.get("globalCallId_ClusterID")),
        ("ID Call Manager", fields.get("globalCallID_callManagerId")),
        ("ID вызова", fields.get("globalCallID_callId")),
        ("globalCallID", fields.get("globalCallID")),
        ("pkid", fields.get("pkid")),
    ]
    parties = [
        ("Кто звонил", row["caller"], "callingPartyNumberPartition"),
        ("Набранный номер", row["original"], "originalCalledPartyNumberPartition"),
        ("Конечный номер", row["destination"], "finalCalledPartyNumberPartition"),
        ("Последняя переадресация с номера", row["redirect"], "lastRedirectDnPartition"),
    ]
    quality = [
        ("Получено пакетов", "numberPacketsReceived", ""),
        ("Отправлено пакетов", "numberPacketsSent", ""),
        ("Потеряно пакетов", "numberPacketsLost", ""),
        ("Джиттер", "jitter", " мс"),
        ("Задержка", "latency", " мс"),
        ("Метрики голоса", "varVQMetrics", ""),
    ]
    return {
        "cmrs": [report_details(report, zone) for report in reports],
        "started": datetime.fromtimestamp(row["started"], zone),
        "connected": datetime.fromtimestamp(row["connected"], zone) if row["connected"] else None,
        "ended": disconnect_time(fields.get("dateTimeDisconnect", ""), zone),
        "parties": [(name, number, fields.get(key)) for name, number, key in parties],
        "endpoints": endpoints,
        "has_codec": origin["Аудиокодек"] != EMPTY or destination["Аудиокодек"] != EMPTY,
        "quality": [(name, fields[key] + unit) for name, key, unit in quality if fields.get(key)],
        "metadata": [(name, value) for name, value in metadata if value],
        "fields": sorted(fields.items(), key=lambda item: (not item[1], item[0].casefold())),
    }
