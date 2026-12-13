import io
import json
import os
import threading
import unittest
from contextlib import redirect_stderr, redirect_stdout
from http.server import BaseHTTPRequestHandler, HTTPServer
from unittest.mock import patch
from urllib.error import URLError

from scripts.check_slo_freshness import PROBE_PATH, main


class ProbeHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        self.server.requests.append((self.path, self.headers.get("X-API-Key")))
        code, body, location = self.server.response
        self.send_response(code)
        if location is not None:
            self.send_header("Location", location)
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format, *args):
        pass


class SLOFreshnessCLITests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = HTTPServer(("127.0.0.1", 0), ProbeHandler)
        thread = threading.Thread(target=cls.server.serve_forever)
        thread.start()

        def stop_server():
            cls.server.shutdown()
            thread.join()
            cls.server.server_close()

        cls.addClassCleanup(stop_server)
        cls.base_url = f"http://127.0.0.1:{cls.server.server_port}"

    def setUp(self):
        self.server.requests = []

    def invoke(self, *, api_key="test-key"):
        stdout, stderr = io.StringIO(), io.StringIO()
        with (
            patch.dict(os.environ, {"API_KEY": api_key}, clear=True),
            redirect_stdout(stdout),
            redirect_stderr(stderr),
        ):
            code = main(["--base-url", self.base_url + "/prefix/", "--timeout", "2"])
        return code, stdout.getvalue().strip(), stderr.getvalue().strip()

    def test_slo_state_is_independent_of_monitor_freshness(self):
        self.server.response = (
            200, b'{"status":"fresh","last_slo_status":"critical"}', None
        )
        self.assertEqual(self.invoke(), (0, "fresh", ""))
        self.assertEqual(self.server.requests, [("/prefix" + PROBE_PATH, "test-key")])

    def test_unavailable_monitoring_has_distinct_exit_code(self):
        for status in ("stale", "no_checks"):
            with self.subTest(status=status):
                body = json.dumps({"status": status}).encode()
                self.server.response = (503, body, None)
                self.assertEqual(self.invoke(api_key=""), (1, status, ""))
        self.assertTrue(all(key is None for _, key in self.server.requests))

    def test_access_and_unexpected_response_failures(self):
        for code, body in (
            (401, b'{"status":"fresh"}'),
            (503, b"<html>proxy failure</html>"),
            (200, b'{"status":"stale"}'),
        ):
            with self.subTest(code=code, body=body):
                self.server.response = (code, body, None)
                exit_code, stdout, stderr = self.invoke()
                self.assertEqual(exit_code, 2)
                self.assertEqual(stdout, "")
                self.assertIn("probe_error", stderr)

    def test_redirect_is_rejected_without_forwarding_key(self):
        self.server.response = (302, b"", "/unexpected-target")
        self.assertEqual(self.invoke()[0], 2)
        self.assertEqual(self.server.requests, [("/prefix" + PROBE_PATH, "test-key")])

    def test_transport_failure_has_safe_diagnostic(self):
        with patch("scripts.check_slo_freshness.build_opener") as build:
            build.return_value.open.side_effect = URLError("sensitive details")
            self.assertEqual(self.invoke(), (2, "", "probe_error (request failed)"))
