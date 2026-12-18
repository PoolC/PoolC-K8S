import importlib.util
import json
import threading
import time
import unittest
from unittest.mock import MagicMock
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import urlopen

spec = importlib.util.spec_from_file_location(
    "collector", Path(__file__).parents[1] / "manifests" / "collector.py")
c = importlib.util.module_from_spec(spec)
spec.loader.exec_module(c)


def station_page(macs):
    return ('<form name="macauth_pcinfo_fm"><table>' + ''.join(
        f'<tr id="mac_row_{i}"><td name="pcmac">{mac}</td>'
        '<td>90 %(-52 dBm)</td><td>01:00:00</td><td>private hostname</td></tr>'
        for i, mac in enumerate(macs)) + '</table></form>')


class RouterStub(BaseHTTPRequestHandler):
    mode = "ok"
    requests = []

    def log_message(self, *_args):
        pass

    def do_GET(self):
        self.__class__.requests.append(dict(self.headers))
        if self.mode == "auth":
            self.send_error(401)
            return
        if self.mode == "redirect":
            self.send_response(302)
            self.send_header("Location", "/login")
            self.end_headers()
            return
        if self.mode == "partial" and "65536" in self.path:
            self.send_error(502)
            return
        self.send_response(200)
        self.end_headers()
        macs = ["AA-BB-CC-DD-EE-01"]
        if "65536" in self.path:
            macs += ["AA-BB-CC-DD-EE-02"]
        self.wfile.write(station_page(macs).encode())


class CollectorTests(unittest.TestCase):
    def test_publisher_sends_only_aggregate_and_reads_rotated_key(self):
        publisher = c.Publisher("https://api.poolc.org/kubernetes/occupancy", "/unused")
        publisher.key_file = MagicMock()
        publisher.key_file.read_text.side_effect = ["first-key\n", "rotated-key"]
        publisher.opener = MagicMock()
        publisher.opener.open.return_value.__enter__.return_value.status = 204
        sample = {"status": "ok", "observedAt": "2026-12-18T06:00:00+00:00",
                  "countedDevices": 0, "bands": {}, "error": "private-error"}
        publisher.publish(sample)
        publisher.publish(sample)
        calls = publisher.opener.open.call_args_list
        self.assertEqual(calls[0].args[0].get_header("X-api-key"), "first-key")
        self.assertEqual(calls[1].args[0].get_header("X-api-key"), "rotated-key")
        self.assertEqual(json.loads(calls[0].args[0].data), {
            "status": "ok", "observedAt": sample["observedAt"], "countedDevices": 0})

    def test_publisher_rejects_insecure_endpoints_and_redacts_failures(self):
        for endpoint in ("http://api.poolc.org/", "https://user:secret@api.poolc.org/"):
            with self.subTest(endpoint=endpoint), self.assertRaises(ValueError):
                c.Publisher(endpoint, "/unused")
        publisher = c.Publisher("https://api.poolc.org/kubernetes/occupancy", "/unused")
        publisher.key_file = MagicMock()
        publisher.key_file.read_text.return_value = "secret"
        publisher.opener = MagicMock()
        publisher.opener.open.side_effect = c.URLError("private-error-secret")
        with self.assertRaisesRegex(c.CollectionError, "^publish_unreachable$"):
            publisher.publish({"status": "unknown", "observedAt": None, "countedDevices": None})

    def test_station_dedup_and_normalization(self):
        self.assertEqual(c.parse_stations(station_page([
            "aa-bb-cc-dd-ee-ff", "AA:BB:CC:DD:EE:FF"])), {"AA:BB:CC:DD:EE:FF"})

    def test_valid_empty_list_is_zero(self):
        self.assertEqual(c.parse_stations(station_page([])), set())

    def test_login_and_broken_station_are_not_zero(self):
        for page in ('<form name="login_fm"></form>',
                     '<form name="macauth_pcinfo_fm">',
                     station_page(["not-a-mac"]),
                     '<form name="macauth_pcinfo_fm"><tr id="mac_row_0">'):
            with self.subTest(page=page), self.assertRaises(c.CollectionError):
                c.parse_stations(page)

    def test_cookie_free_collection_and_failure_handling(self):
        server = ThreadingHTTPServer(("127.0.0.1", 0), RouterStub)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        base = f"http://127.0.0.1:{server.server_port}"
        router = c.Router(base, "test", "test", ["AA:BB:CC:DD:EE:01"])
        try:
            RouterStub.mode, RouterStub.requests = "ok", []
            for _ in range(2):
                sample = router.collect()
                self.assertEqual(sample["connectedDevices"], 2)
                self.assertEqual(sample["countedDevices"], 1)
                self.assertEqual(sample["bands"], {"2.4GHz": 1, "5GHz": 2})
            for headers in RouterStub.requests:
                self.assertNotIn("Cookie", headers)
                self.assertEqual(headers["Referer"], base + "/login/login.cgi")
                self.assertTrue(headers["Authorization"].startswith("Basic "))
            for mode, error in (("auth", "authentication_failed"),
                                ("redirect", "unexpected_redirect"),
                                ("partial", "router_http_error")):
                RouterStub.mode = mode
                with self.subTest(mode=mode), self.assertRaisesRegex(c.CollectionError, error):
                    router.collect()
        finally:
            RouterStub.mode = "ok"
            server.shutdown()
            server.server_close()

    def test_failure_and_stale_data_are_unknown(self):
        state = c.State(max_age=1)
        state.update(sample={"connectedDevices": 2})
        self.assertEqual(state.snapshot()["status"], "ok")
        state.last_success = time.monotonic() - 2
        self.assertIsNone(state.snapshot()["connectedDevices"])
        self.assertEqual(state.snapshot()["error"], "stale")
        state.update(error="router_unreachable")
        self.assertEqual(state.snapshot()["status"], "unknown")

    def test_failed_collection_api_and_metrics(self):
        state = c.State()
        state.update(error="authentication_failed")
        server = ThreadingHTTPServer(("127.0.0.1", 0), c.handler_for(state))
        threading.Thread(target=server.serve_forever, daemon=True).start()
        base = f"http://127.0.0.1:{server.server_port}"
        try:
            with self.assertRaises(HTTPError) as caught:
                urlopen(base + "/occupancy")
            self.assertEqual(caught.exception.code, 503)
            self.assertIsNone(json.load(caught.exception)["connectedDevices"])
            caught.exception.close()
            with urlopen(base + "/metrics") as response:
                metrics = response.read().decode()
            self.assertIn("poolc_wifi_collection_success 0", metrics)
            self.assertNotIn("poolc_wifi_connected_devices", metrics)
            with urlopen(base + "/healthz") as response:
                self.assertEqual(response.status, 200)
        finally:
            server.shutdown()
            server.server_close()


if __name__ == "__main__":
    unittest.main()
