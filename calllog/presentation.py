def call_status(row):
    if row["connected"] or (not row["has_connect_field"] and row["duration"]):
        return "", "С ответом"
    if row["has_connect_field"]:
        return "miss", "Без ответа"
    return "unknown", "Ответ неизвестен"


def call_direction(row, number, direction):
    outgoing = row["caller"] == number
    incoming = number in (row["original"], row["destination"], row["redirect"])
    if outgoing and incoming and direction == "all":
        return "↔", "Оба направления"
    if outgoing and direction != "in":
        return "↗", "Исходящий"
    return "↙", "Входящий"
