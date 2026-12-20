"""One scale for per-device CMRs, the journal, search and export."""

import re
from typing import NamedTuple


class Metric(NamedTuple):
    name: str
    label: str
    unit: str
    warn: float
    poor: float

    def grade(self, value):
        if value is None:
            return 0
        if value >= self.poor:
            return 3
        return 2 if value >= self.warn else 1


# Operational thresholds, not a MOS estimate or a contractual SLA.
METRICS = (
    Metric("loss", "Потери", "%", 0.5, 1),
    Metric("jitter", "Джиттер", "мс", 20, 30),
    Metric("latency", "Задержка", "мс", 100, 150),
)


class Level(NamedTuple):
    key: str
    label: str


LEVELS = (
    Level("unknown", "Нет оценки"),
    Level("good", "Хорошее"),
    Level("warn", "Снижено"),
    Level("poor", "Плохое"),
)


def loss_percent(lost, received):
    if lost is None or received is None or lost < 0 or lost + received <= 0:
        return None
    return 100 * lost / (lost + received)


def loss_label(percent):
    if percent is None:
        return None
    return "< 0,01 %" if 0 < percent < 0.005 else f"{percent:.2f} %".replace(".", ",")


def grades(percent, jitter, latency):
    return [metric.grade(value) for metric, value in zip(METRICS, (percent, jitter, latency), strict=True)]


def report_grade(lost, received, jitter, latency):
    scores = grades(loss_percent(lost, received), jitter, latency)
    worst = max(scores)
    # A single bad reading warrants attention. Missing counters or a pair
    # of default zeros are insufficient to declare the connection good.
    if worst < 2 and (0 in scores or not (jitter or latency)):
        return 0
    return worst


def warnings(row):
    values = (row["loss"], row["jitter"], row["latency"])
    messages = []
    for metric, value in zip(METRICS, values, strict=True):
        if metric.grade(value) >= 2:
            text = loss_label(value) if metric.name == "loss" else f"{value} {metric.unit}"
            messages.append(f"{metric.label} {text}")
    return " · ".join(messages)


def quality_filters(filters):
    key = filters["quality"]
    level = None
    if key:
        level = next((i for i, item in enumerate(LEVELS) if item.key == key), None)
        if level is None:
            raise ValueError("Выберите качество связи из списка.")
    limits = {}
    for metric in METRICS:
        raw = filters[metric.name].strip().replace(",", ".")
        if not raw:
            continue
        if not re.fullmatch(r"[0-9]{1,9}(?:\.[0-9]{1,4})?", raw):
            raise ValueError(
                f"В поле «{metric.label}» укажите число от нуля, до четырёх знаков после запятой."
            )
        value = float(raw)
        if metric.name == "loss" and value > 100:
            raise ValueError("Укажите потери пакетов от 0 до 100 %.")
        limits[metric.name] = value
    return level, limits
