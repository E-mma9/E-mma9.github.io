#!/usr/bin/env python3
"""Mocked tests for the GoatCounter sync. No network and no real token."""

from __future__ import annotations

import io
import json
import os
import threading
import unittest
import urllib.error
from email.message import EmailMessage
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import fetch


class Response:
    def __init__(self, status: int, body: bytes, headers: EmailMessage):
        self.status = status
        self.headers = headers
        self._body = body

    def read(self) -> bytes:
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


def headers(**values: str) -> EmailMessage:
    message = EmailMessage()
    for key, value in values.items():
        message[key] = value
    return message


def http_error(url: str, status: int, body: bytes, hdrs: EmailMessage | None = None):
    return urllib.error.HTTPError(url, status, "error", hdrs or headers(), io.BytesIO(body))


class FetchTests(unittest.TestCase):
    def setUp(self):
        self._urlopen = fetch.urlopen
        self._sleep = fetch.sleep
        self._api = fetch.API
        self._token = os.environ.get("GOATCOUNTER_TOKEN")
        self.delays: list[float] = []
        fetch.sleep = self.delays.append
        os.environ["GOATCOUNTER_TOKEN"] = "test-token-value"

    def tearDown(self):
        fetch.urlopen = self._urlopen
        fetch.sleep = self._sleep
        fetch.API = self._api
        if self._token is None:
            os.environ.pop("GOATCOUNTER_TOKEN", None)
        else:
            os.environ["GOATCOUNTER_TOKEN"] = self._token

    def test_dry_run_does_not_call_the_network_or_print_the_token(self):
        def explode(*args, **kwargs):
            raise AssertionError("dry-run contacted the network")

        fetch.urlopen = explode
        with io.StringIO() as stdout, redirect_stdout(stdout):
            code = fetch.main(["--dry-run"])
            text = stdout.getvalue()
        self.assertEqual(code, 0)
        self.assertIn("GOATCOUNTER_TOKEN length=16", text)
        self.assertNotIn("test-token-value", text)
        self.assertIn("analytics.json not modified", text)

    def test_missing_token_names_the_secret_and_permission(self):
        os.environ.pop("GOATCOUNTER_TOKEN")
        fetch.urlopen = lambda *args, **kwargs: (_ for _ in ()).throw(AssertionError("called"))
        with io.StringIO() as stderr, redirect_stderr(stderr):
            code = fetch.main([], out_path=Path("/tmp/should-not-be-written.json"))
            text = stderr.getvalue()
        self.assertEqual(code, 1)
        self.assertIn("GOATCOUNTER_TOKEN", text)
        self.assertIn("Read statistics", text)

    def test_401_does_not_retry_or_replace_the_file(self):
        calls = self.install(lambda request, timeout=60: http_error(
            request.full_url, 401, b'{"error":"unknown token"}',
        ))
        path, original = self.sentinel()
        with io.StringIO() as stderr, redirect_stderr(stderr):
            code = fetch.main([], out_path=path)
            text = stderr.getvalue()
        self.assertEqual(code, 1)
        self.assertEqual(len(calls), 1)
        self.assertEqual(path.read_text(), original)
        self.assertIn("GOATCOUNTER_TOKEN", text)
        self.assertIn("Read statistics", text)
        self.assertIn("401", text)
        self.assertNotIn("test-token-value", text)
        self.assertFalse(path.with_suffix(".json.tmp").exists())

    def test_403_names_read_statistics_and_does_not_retry(self):
        calls = self.install(lambda request, timeout=60: http_error(
            request.full_url, 403, b'{"error":"requires \'stats\' permissions"}',
        ))
        path, original = self.sentinel()
        with io.StringIO() as stderr, redirect_stderr(stderr):
            code = fetch.main([], out_path=path)
            text = stderr.getvalue()
        self.assertEqual(code, 1)
        self.assertEqual(len(calls), 1)
        self.assertEqual(path.read_text(), original)
        self.assertIn("403", text)
        self.assertIn("Read statistics", text)

    def test_token_without_stats_permission_does_not_fetch_stats(self):
        calls = self.install(self.router(permissions=2))
        path, original = self.sentinel()
        with io.StringIO() as stderr, redirect_stderr(stderr):
            code = fetch.main([], out_path=path)
            text = stderr.getvalue()
        self.assertEqual(code, 1)
        self.assertEqual(calls, ["/me"])
        self.assertEqual(path.read_text(), original)
        self.assertIn("Read statistics", text)

    def test_404_is_retried_and_then_the_file_is_replaced(self):
        misses = {"n": 0}

        def fake(request, timeout=60):
            path = urllib_path(request)
            if path == "/me" and misses["n"] < 2:
                misses["n"] += 1
                raise http_error(request.full_url, 404, b'{"error":"not found"}')
            return self.router()(request, timeout)

        calls = self.install(fake)
        path, original = self.sentinel()
        code = fetch.main([], out_path=path)
        self.assertEqual(code, 0)
        self.assertGreaterEqual(calls.count("/me"), 3)
        self.assertNotEqual(path.read_text(), original)
        saved = json.loads(path.read_text())
        self.assertEqual(set(saved["ranges"]), {"7d", "30d", "12m"})
        self.assertIn("generated_at", saved)
        self.assertEqual(self.delays[:2], [1.0, 2.0])
        self.assertFalse(path.with_suffix(".json.tmp").exists())

    def test_exhausted_404_keeps_the_previous_file(self):
        calls = self.install(lambda request, timeout=60: http_error(
            request.full_url, 404, b'{"error":"not found"}',
        ))
        path, original = self.sentinel()
        with io.StringIO() as stderr, redirect_stderr(stderr):
            code = fetch.main([], out_path=path)
            text = stderr.getvalue()
        self.assertEqual(code, 1)
        self.assertEqual(len(calls), fetch.MAX_ATTEMPTS)
        self.assertEqual(path.read_text(), original)
        self.assertIn("not modified", text)
        self.assertIn("404", text)

    def test_429_honors_retry_after(self):
        state = {"n": 0}

        def fake(request, timeout=60):
            state["n"] += 1
            if urllib_path(request) == "/me" and state["n"] == 1:
                raise http_error(
                    request.full_url,
                    429,
                    b'{"error":"rate limited exceeded"}',
                    headers(**{"Retry-After": "2", "Content-Type": "application/json"}),
                )
            return self.router()(request, timeout)

        self.install(fake)
        path, _original = self.sentinel()
        code = fetch.main([], out_path=path)
        self.assertEqual(code, 0)
        self.assertEqual(self.delays[0], 2.0)
        self.assertIn("total", json.loads(path.read_text())["ranges"]["7d"])

    def test_400_is_not_retried(self):
        calls = self.install(lambda request, timeout=60: http_error(
            request.full_url, 400, b'{"error":"bad request"}',
        ))
        path, original = self.sentinel()
        with io.StringIO() as stderr, redirect_stderr(stderr):
            code = fetch.main([], out_path=path)
        self.assertEqual(code, 1)
        self.assertEqual(len(calls), 1)
        self.assertEqual(path.read_text(), original)

    def test_redirect_is_not_followed(self):
        seen: list[str] = []

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                seen.append(self.path)
                self.send_response(303)
                self.send_header("Location", "/user/new")
                self.send_header("Content-Type", "application/json")
                self.send_header("Connection", "close")
                self.end_headers()
                self.close_connection = True
                self.wfile.write(b'{"error":"go away"}')

            def log_message(self, format, *args):
                return

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        fetch.API = f"http://127.0.0.1:{server.server_address[1]}/api/v0"
        fetch.urlopen = self._urlopen
        try:
            with io.StringIO() as stderr, redirect_stderr(stderr):
                with self.assertRaises(fetch.GoatCounterError) as caught:
                    fetch.get("/me", "test-token-value")
                text = str(caught.exception)
            self.assertIn("303", text)
            self.assertEqual(seen, ["/api/v0/me"])
            self.assertNotIn("test-token-value", text)
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=2)

    def install(self, fake) -> list[str]:
        calls: list[str] = []

        def wrapped(request, timeout=60):
            calls.append(urllib_path(request))
            self.assertTrue(request.get_header("Authorization", "").startswith("Bearer "))
            self.assertNotIn("test-token-value", request.full_url)
            result = fake(request, timeout)
            if isinstance(result, urllib.error.HTTPError):
                raise result
            return result

        fetch.urlopen = wrapped
        return calls

    def router(self, permissions: int = fetch.STATS_PERMISSION):
        def fake(request, timeout=60):
            path = urllib_path(request)
            if path == "/me":
                body = json.dumps({
                    "token": {"name": "ci", "permissions": permissions},
                    "user": {"email": "person@example.com"},
                }).encode()
            elif path == "/stats/total":
                body = json.dumps({
                    "total": 4,
                    "total_utc": 4,
                    "stats": [{"day": "2026-12-06", "daily": 4}],
                }).encode()
            elif path == "/stats/hits":
                body = json.dumps({
                    "hits": [{
                        "path": "/",
                        "title": "Home",
                        "count": 4,
                        "event": False,
                        "stats": [{"day": "2026-12-06", "daily": 4}],
                    }],
                    "more": False,
                }).encode()
            elif path.startswith("/stats/"):
                body = json.dumps({
                    "stats": [{"name": "desktop", "count": 4, "id": "desktop"}],
                    "more": False,
                }).encode()
            else:
                raise AssertionError(path)
            return Response(200, body, headers())

        return fake

    def sentinel(self) -> tuple[Path, str]:
        directory = Path(self.id().split(".")[-1])
        root = Path("/tmp/analytics-fetch-tests")
        root.mkdir(exist_ok=True)
        path = root / directory / "analytics.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        original = '{"keep":true}\n'
        path.write_text(original)
        return path, original


def urllib_path(request) -> str:
    from urllib.parse import urlparse
    return urlparse(request.full_url).path.removeprefix("/api/v0")


class redirect_stdout:
    def __init__(self, buffer):
        self.buffer = buffer
        self._previous = None

    def __enter__(self):
        self._previous = sys_stdout()
        os.sys.stdout = self.buffer
        return self.buffer

    def __exit__(self, *args):
        os.sys.stdout = self._previous


class redirect_stderr:
    def __init__(self, buffer):
        self.buffer = buffer
        self._previous = None

    def __enter__(self):
        self._previous = sys_stderr()
        os.sys.stderr = self.buffer
        return self.buffer

    def __exit__(self, *args):
        os.sys.stderr = self._previous


def sys_stdout():
    return os.sys.stdout


def sys_stderr():
    return os.sys.stderr


if __name__ == "__main__":
    unittest.main()
