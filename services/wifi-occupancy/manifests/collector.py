"""Aggregate ipTIME station counts. No station identifiers leave this process."""

import argparse
import base64
import json
import logging
import os
import re
import threading
import time
from datetime import datetime, timezone
from html.parser import HTMLParser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode, urlsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener


MAC = re.compile(r"[0-9A-Fa-f]{2}(?:[:-][0-9A-Fa-f]{2}){5}")
BANDS = {"2.4GHz": 0, "5GHz": 65536}
MAX_BYTES = 2 * 1024 * 1024


class CollectionError(Exception):
    pass


class StationParser(HTMLParser):
    def __init__(self):
        super().__init__()
        self.valid_form = False
        self.closed_form = False
        self.in_form = False
        self.station_row = False
        self.row_mac = None
        self.cell = None
        self.macs = set()
        self.invalid = False

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == "form":
            self.in_form = attrs.get("name") == "macauth_pcinfo_fm"
            self.valid_form |= self.in_form
        if self.in_form and tag == "tr":
            self.station_row = attrs.get("id", "").startswith("mac_row_")
            self.row_mac = None
        if self.station_row and tag == "td" and attrs.get("name") == "pcmac":
            self.cell = ""

    def handle_data(self, data):
        if self.cell is not None:
            self.cell += data

    def handle_endtag(self, tag):
        if tag == "td" and self.cell is not None:
            value = self.cell.strip()
            if MAC.fullmatch(value):
                self.row_mac = value.replace("-", ":").upper()
            else:
                self.invalid = True
            self.cell = None
        if tag == "tr" and self.station_row:
            if self.row_mac is None:
                self.invalid = True
            else:
                self.macs.add(self.row_mac)
            self.station_row = False
        if tag == "form":
            if self.in_form:
                self.closed_form = True
            self.in_form = False


def parse_stations(html):
    parser = StationParser()
    parser.feed(html)
    parser.close()
    if (not parser.valid_form or not parser.closed_form or parser.invalid
            or parser.station_row or parser.cell is not None):
        raise CollectionError("unexpected_router_response")
    return parser.macs


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        # Never forward router credentials to a login page or another origin.
        raise CollectionError("unexpected_redirect")


class Router:
    def __init__(self, base_url, username, password, excluded=()):
        parts = urlsplit(base_url)
        if (parts.scheme not in ("http", "https") or not parts.hostname
                or parts.username or parts.password or parts.query or parts.fragment
                or parts.path not in ("", "/")):
            raise ValueError("ROUTER_URL must be an origin without credentials")
        if not username or not password or ":" in username:
            raise ValueError("Router credentials are required")
        self.base = base_url.rstrip("/")
        self.headers = {
            "Authorization": "Basic " + base64.b64encode(
                (username + ":" + password).encode("utf-8")
            ).decode("ascii"),
            # Firmware 14.16.6 rejects requests without a same-origin Referer.
            "Referer": self.base + "/login/login.cgi",
        }
        self.excluded = set()
        for value in excluded:
            if not MAC.fullmatch(value):
                raise ValueError("Invalid excluded MAC address")
            self.excluded.add(value.replace("-", ":").upper())

    def collect(self):
        # Fresh, proxy-free, cookie-free client on every sample: no login session.
        opener = build_opener(ProxyHandler({}), NoRedirect())
        stations = {}
        try:
            for band, index in BANDS.items():
                query = urlencode({"tmenu": "iframe", "smenu": "macauth_pcinfo_status",
                                   "bssidx": index})
                req = Request(self.base + "/cgi-bin/timepro.cgi?" + query,
                              headers=self.headers)
                with opener.open(req, timeout=10) as response:
                    body = response.read(MAX_BYTES + 1)
                    if len(body) > MAX_BYTES:
                        raise CollectionError("response_too_large")
                    charset = response.headers.get_content_charset() or "utf-8"
                    stations[band] = parse_stations(body.decode(charset, "replace"))
        except HTTPError as exc:
            reason = "authentication_failed" if exc.code in (401, 403) else "router_http_error"
            exc.close()
            raise CollectionError(reason) from None
        except (URLError, OSError, LookupError, ValueError):
            raise CollectionError("router_unreachable") from None
        all_stations = set().union(*stations.values())
        return {
            "connectedDevices": len(all_stations),
            "excludedDevices": len(all_stations & self.excluded),
            "countedDevices": len(all_stations - self.excluded),
            "bands": {band: len(macs) for band, macs in stations.items()},
        }


class State:
    def __init__(self, max_age=180):
        self.lock = threading.Lock()
        self.max_age = max_age
        self.last_success = None
        self.collected_at = None
        self.sample = None
        self.error = "starting"

    def update(self, sample=None, error=None):
        with self.lock:
            self.sample, self.error = sample, error
            if sample is not None:
                self.last_success = time.monotonic()
                self.collected_at = datetime.now(timezone.utc).isoformat()

    def snapshot(self):
        with self.lock:
            fresh = (self.sample is not None and self.last_success is not None
                     and time.monotonic() - self.last_success <= self.max_age)
            result = {
                "status": "ok" if fresh else "unknown",
                "observedAt": self.collected_at,
                "connectedDevices": None, "excludedDevices": None,
                "countedDevices": None, "bands": None,
                "error": None if fresh else (self.error or "stale"),
            }
            if fresh:
                result.update(self.sample)
            return result


class Publisher:
    """Send only the current aggregate; never follow a redirect with the API key."""

    def __init__(self, endpoint, key_file):
        parsed = urlsplit(endpoint)
        if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password:
            raise ValueError("PUBLISH_URL must use HTTPS without credentials")
        self.endpoint = endpoint
        self.key_file = Path(key_file)
        self.opener = build_opener(NoRedirect())

    def publish(self, sample):
        payload = {key: sample[key] for key in ("status", "observedAt", "countedDevices")}
        try:
            api_key = self.key_file.read_text().strip()
            if not api_key:
                raise ValueError("empty key")
            request = Request(self.endpoint, data=json.dumps(payload).encode(), method="POST",
                              headers={"Content-Type": "application/json", "X-API-KEY": api_key})
            with self.opener.open(request, timeout=10) as response:
                if response.status != 204:
                    raise CollectionError("publish_unexpected_status")
        except HTTPError as exc:
            exc.close()
            raise CollectionError("publish_http_error") from None
        except (OSError, URLError, ValueError):
            raise CollectionError("publish_unreachable") from None


def handler_for(state):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_args):
            pass

        def do_GET(self):
            sample = state.snapshot()
            healthy = sample["status"] == "ok"
            if self.path == "/healthz":
                code, body = 200, b"ok\n"
                content_type = "text/plain; charset=utf-8"
            elif self.path in ("/occupancy", "/readyz"):
                code = 200 if healthy else 503
                body = json.dumps(sample).encode()
                content_type = "application/json"
            elif self.path == "/metrics":
                lines = ["# TYPE poolc_wifi_collection_success gauge",
                         "poolc_wifi_collection_success " + str(int(healthy))]
                if healthy:
                    lines += ["# TYPE poolc_wifi_connected_devices gauge",
                              "poolc_wifi_connected_devices " + str(sample["connectedDevices"]),
                              "# TYPE poolc_wifi_counted_devices gauge",
                              "poolc_wifi_counted_devices " + str(sample["countedDevices"])]
                    for band, count in sample["bands"].items():
                        lines.append('poolc_wifi_band_devices{band="' + band + '"} ' + str(count))
                code, body = 200, ("\n".join(lines) + "\n").encode()
                content_type = "text/plain; version=0.0.4; charset=utf-8"
            else:
                code, body, content_type = 404, b"not found\n", "text/plain"
            self.send_response(code)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

    return Handler


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--once", action="store_true")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s")
    password = Path(os.environ["ROUTER_PASSWORD_FILE"]).read_text().rstrip("\r\n")
    router = Router(os.environ.get("ROUTER_URL", "http://192.168.0.1"),
                    os.environ.get("ROUTER_USERNAME", "admin"), password,
                    filter(None, os.environ.get("EXCLUDED_MACS", "").split(",")))
    interval = max(15, int(os.environ.get("POLL_INTERVAL_SECONDS", "60")))
    if args.once:
        try:
            print(json.dumps(router.collect()))
        except CollectionError as exc:
            print(json.dumps({"status": "unknown", "error": str(exc)}))
            raise SystemExit(1)
        return
    state = State(max_age=interval * 3)
    publisher = (Publisher(os.environ["PUBLISH_URL"], os.environ["PUBLISH_API_KEY_FILE"])
                 if os.environ.get("PUBLISH_URL") else None)

    def poll():
        while True:
            try:
                sample = router.collect()
                state.update(sample=sample)
                logging.info("collected connected=%d counted=%d",
                             sample["connectedDevices"], sample["countedDevices"])
            except CollectionError as exc:
                state.update(error=str(exc))
                logging.warning("collection_failed reason=%s", exc)
            if publisher:
                try:
                    publisher.publish(state.snapshot())
                except CollectionError as exc:
                    logging.warning("publication_failed reason=%s", exc)
            time.sleep(interval)

    threading.Thread(target=poll, daemon=True).start()
    server = ThreadingHTTPServer(("0.0.0.0", int(os.environ.get("PORT", "8080"))),
                                handler_for(state))
    server.serve_forever()


if __name__ == "__main__":
    main()
