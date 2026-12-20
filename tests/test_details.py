import json
import re
import tempfile
import unittest
from html import unescape
from pathlib import Path
from urllib.parse import parse_qs, urlsplit
from zoneinfo import ZoneInfo

from starlette.testclient import TestClient

from calllog.__main__ import SAMPLE, build_app
from calllog.store import connection, import_file, initialize


class CallDetailsTest(unittest.TestCase):
    def setUp(self):
        root = self.enterContext(tempfile.TemporaryDirectory())
        self.db = Path(root) / "calls.db"
        initialize(self.db)
        import_file(self.db, SAMPLE, collection="Тест & архив")
        app = build_app(self.db, ZoneInfo("Europe/Moscow"), re.compile("[0-9]{4}"))
        self.client = self.enterContext(TestClient(app, base_url="http://localhost"))

    def test_details_preserve_page_filters_overview_and_position(self):
        with connection(self.db) as conn, conn:
            conn.executemany(
                """INSERT INTO calls(record_key, started, caller, original, destination, connected,
                                     duration, collection)
                   VALUES (?,1795510800,'0102','1001','1001',0,0,'Тест & архив')""",
                [(str(i),) for i in range(50)],
            )
        filters = {
            "number": "1001",
            "direction": "in",
            "collection": "Тест & архив",
            "page": "2",
            "since": "2026-11-24",
            "until": "2026-11-24",
            "overview": "1",
        }
        listing = self.client.get("/", params=filters)
        links = re.findall(r'href="(/calls/[^"]+)"', listing.text)
        self.assertEqual(len(links), 5)
        link = unescape(next(item for item in links if item.startswith("/calls/2?")))
        detail = self.client.get(link)
        self.assertEqual(detail.status_code, 200)
        self.assertEqual(detail.headers["cache-control"], "no-store")
        self.assertIn("Вызов № 2", detail.text)
        self.assertIn("11:15:03", detail.text)
        self.assertIn("11:16:34", detail.text)
        self.assertIn("1:31", detail.text)
        self.assertIn("1100", detail.text)
        self.assertIn("1001", detail.text)
        self.assertIn("Тест &amp; архив", detail.text)
        self.assertIn(SAMPLE.name, detail.text)
        back = urlsplit(unescape(re.search(r'href="([^"]+)">← К журналу', detail.text)[1]))
        self.assertEqual((back.path, back.fragment), ("/", "call-2"))
        self.assertEqual(parse_qs(back.query), {k: [v] for k, v in filters.items()})
        self.assertIn('id="call-2"', self.client.get("/?" + back.query).text)

    def test_endpoint_fields_are_decoded_escaped_and_preserved(self):
        fields = {
            "origDeviceName": "<script>alert(1)</script>",
            "origIpAddr": "-1140719424",
            "destIpv4v6Addr": "2001:db8::1",
            "origMediaCap_payloadCapability": "4",
            "origMediaCap_maxFramesPerPacket": "20",
            "destMediaCap_payloadCapability": "6",
            "destMediaCap_Bandwidth": "64",
            "origMediaTransportAddress_Port": "24576",
            "destCause_value": "1174405137",
            "destCallTerminationOnBehalfOf": "10",
            "callingPartyNumberPartition": "Office",
            "globalCallID_callId": "123456",
            "authorizationCodeValue": "private-value",
            "<foreign>": "пробный код",
        }
        with connection(self.db) as conn, conn:
            conn.execute("UPDATE calls SET source_fields=? WHERE id=1", (json.dumps(fields),))
        html = self.client.get("/calls/1").text
        for expected in (
            "G.711 μ-law",
            "G.722",
            "20 мс",
            "64 кбит/с",
            "192.0.2.188",
            "2001:db8::1",
            "24576",
            "SIP 486",
            "Перевод вызова (10)",
            "Раздел · Office",
            "123456",
            "origMediaCap_payloadCapability",
            "&lt;script&gt;",
            "&lt;foreign&gt;",
            "пробный код",
            "Скрыто",
            "нет измерений",
        ):
            self.assertIn(expected, html)
        self.assertNotIn("<script>", html)
        self.assertNotIn("private-value", html)

    def test_sparse_legacy_record_does_not_invent_times_or_quality(self):
        with connection(self.db) as conn, conn:
            conn.execute("UPDATE calls SET has_connect_field=0,source_fields=NULL WHERE id=3")
            conn.execute("UPDATE calls SET source_fields='broken' WHERE id=4")
            conn.execute(
                """UPDATE calls SET source_fields='{"jitter":"0","numberPacketsLost":"3"}' WHERE id=5"""
            )
        html = self.client.get("/calls/3").text
        self.assertIn("Ответ неизвестен", html)
        self.assertIn("нет измерений", html)
        self.assertIn("аудиокодек не указан", html)
        self.assertEqual(html.count("<time "), 1)
        self.assertNotIn("1970", html)
        self.assertIn("исходные поля недоступны", self.client.get("/calls/4").text)
        metrics = self.client.get("/calls/5").text
        self.assertIn("Джиттер</dt><dd>0 мс", metrics)
        self.assertIn("Потеряно пакетов</dt><dd>3", metrics)

    def test_missing_and_invalid_records(self):
        for key in ("0", "-1", "11", "str", "9" * 19, "1" * 5000):
            with self.subTest(key=key[:20]):
                response = self.client.get("/calls/" + key)
                self.assertEqual(response.status_code, 404)
                self.assertEqual(response.headers["cache-control"], "no-store")
        self.assertEqual(self.client.post("/calls/1").status_code, 405)
