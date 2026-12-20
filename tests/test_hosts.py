import os
import unittest
from unittest.mock import patch

from starlette.applications import Starlette
from starlette.responses import PlainTextResponse
from starlette.routing import Route
from starlette.testclient import TestClient

from calllog.hosts import host_middleware


async def page(request):
    return PlainTextResponse("OK")


class HostTest(unittest.TestCase):
    def client(self, extra=""):
        with patch.dict(os.environ, CDR_ALLOWED_HOSTS=extra):
            app = Starlette(routes=[Route("/", page)], middleware=[host_middleware()])
        return self.enterContext(TestClient(app, base_url="http://localhost"))

    def test_local_names_and_ports(self):
        client = self.client()
        for host in ("127.0.0.1", "127.0.0.1:8082", "LOCALHOST:1", "localhost", "[::1]", "[::1]:65535"):
            with self.subTest(host=host):
                self.assertEqual(client.get("/", headers={"Host": host}).status_code, 200)

    def test_untrusted_or_malformed_authority(self):
        client = self.client()
        for host in (
            "testserver",
            "other.example:8082",
            "localhost.other.example",
            "localhost@other.example",
            "other.example:localhost",
            "127.0.0.1:0",
            "localhost:65536",
            "localhost:",
            "localhost:abc",
            "localhost:80:80",
            "::1",
            "[::1]other.example",
            "",
        ):
            with self.subTest(host=host):
                reply = client.get("/", headers={"Host": host, "X-Forwarded-Host": "localhost"})
                self.assertEqual(reply.status_code, 400)
                self.assertEqual(reply.headers["cache-control"], "no-store")
        repeated = [("Host", "localhost"), ("Host", "other.example")]
        self.assertEqual(client.get("/", headers=repeated).status_code, 400)

    def test_proxy_hostnames_are_exact_and_additive(self):
        client = self.client("Calls.Example.org, branch-2.example.org")
        for host in ("calls.example.org:443", "BRANCH-2.EXAMPLE.ORG", "127.0.0.1"):
            self.assertEqual(client.get("/", headers={"Host": host}).status_code, 200)
        for host in ("example.org", "www.calls.example.org", "calls.example.org.example"):
            self.assertEqual(client.get("/", headers={"Host": host}).status_code, 400)

    def test_invalid_configuration_prevents_startup(self):
        for raw in ("*", "*.example.org", "https://calls", "calls:443", "calls,,branch", "-bad", "a" * 64):
            with self.subTest(raw=raw), self.assertRaisesRegex(ValueError, "CDR_ALLOWED_HOSTS"):
                self.client(raw)
