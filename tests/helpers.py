"""Shared test helpers: mock listing site, mock Telegram API, temp home.

The mocks make it possible to test the whole tracker - scraping, detection,
notifications and the scheduler - without touching the real ikwilhuren.nu or
Telegram servers.
"""

import json
import os
import shutil
import sys
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

DEFAULT_CONFIG = {
    "bot_token": "123:ABC",
    "chat_id": 42,
    "gemeenten": ["utrecht", "amsterdam"],
    "price_min": 800,
    "price_max": 1300,
    "interval_minutes": 15,
    "quiet_hours": {"enabled": True, "start": "23:00", "end": "07:00", "interval_minutes": 60},
    "pages": 3,
}


# --------------------------------------------------------------------------- fixtures

def make_listing(oid, title, price, postcode="3533JZ", city="Utrecht", km=1, days=0.5,
                 available="Direct beschikbaar", surface=70, bedrooms=2):
    """One listing in the shape the mock site renders it."""
    return {
        "id": oid, "object_id": oid, "title": title, "price": price, "postcode": postcode,
        "city": city, "km": km, "days": days, "available": available, "surface": surface,
        "bedrooms": bedrooms,
    }


def render_card(listing):
    """A card with the same markup as the real site."""
    return f"""
    <div class="card card-woning shadow-sm rounded-5">
        <div class="card-img-top">
            <div class="badges"><span class="badge bg-white"><span class="status-dot"></span>Te huur</span></div>
            <div class="ratio"><picture><img loading="lazy"
                 srcset="/media/aa/aa/394x262/thumb.jpg 420w"
                 src='//d.static.nbo.nl/media/aa/aa/768x510/thumb.jpg'
                 alt="{listing['title']}" class="d-block" style="object-fit: cover;" /></picture></div>
        </div>
        <div class="card-body d-flex flex-column">
            <span class="card-title h5 text-secondary mb-0">
                <a class="stretched-link" href="/object/{listing['id']}/" >
                    {listing['title']}
                </a>
            </span>
            <span>{listing['postcode']} {listing['city']} - {listing['km']}Km.</span>
            <span class="small">
                <span class="d-flex gap-1">
                    <span><i class="fal fa-calendar text-success fa-fw"></i></span>
                    {listing['available']}
                </span>
                <span class="d-flex gap-1"><span><i class="far fa-solid fa-heart"></i></span>Direct inschrijven</span>
                <span title="Sinds {listing['days']} dagen online">Nieuw</span>
            </span>
            <div class="pt-4 dotted-spans mt-auto">
                <span class="fw-bold">EUR {listing['price']},- /mnd</span>
                <span>{listing['surface']} m<sup>2</sup></span>
                <span>{listing['bedrooms']} slaapkamers</span>
            </div>
        </div>
    </div>
    """


# --------------------------------------------------------------------------- mock site

class MockSite:
    """Serves ikwilhuren.nu-like feed pages."""

    def __init__(self):
        self.listings = {}
        self.requests = []
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):
                outer.requests.append(self.path)
                path = urlparse(self.path).path
                query = parse_qs(urlparse(self.path).query)
                page = int(query.get("page", ["1"])[0])
                gemeente = path.rstrip("/").split("/")[-1] or "utrecht"
                items = outer.listings.get(gemeente, [])
                chunk = items[(page - 1) * 10:page * 10]
                body = ("<html><body>" + "".join(render_card(i) for i in chunk)
                        + "</body></html>").encode()
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        self.server = HTTPServer(("127.0.0.1", 0), Handler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    @property
    def base_url(self):
        return f"http://127.0.0.1:{self.server.server_port}"

    def stop(self):
        self.server.shutdown()
        self.server.server_close()


# --------------------------------------------------------------------------- mock telegram

class MockTelegram:
    """Records every call the tracker makes to the bot api."""

    def __init__(self):
        self.calls = []
        self.updates = []
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def _send(self, payload):
                body = json.dumps(payload).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_POST(self):
                length = int(self.headers.get("Content-Length") or 0)
                raw = self.rfile.read(length).decode("utf-8", "replace")
                fields = {k: v[0] for k, v in parse_qs(raw).items()}
                method = self.path.rsplit("/", 1)[-1]
                outer.calls.append((method, fields))
                if method == "getMe":
                    return self._send({"ok": True, "result": {"username": "mockbot"}})
                if method == "getUpdates":
                    result = list(outer.updates)
                    outer.updates.clear()
                    return self._send({"ok": True, "result": result})
                return self._send({"ok": True, "result": {"message_id": len(outer.calls)}})

        self.server = HTTPServer(("127.0.0.1", 0), Handler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    @property
    def base_url(self):
        return f"http://127.0.0.1:{self.server.server_port}"

    def methods(self):
        return [call[0] for call in self.calls]

    def of(self, method):
        return [fields for name, fields in self.calls if name == method]

    def stop(self):
        self.server.shutdown()
        self.server.server_close()


# --------------------------------------------------------------------------- temp home

class TempHome:
    """A throw away $HUURTRACKER_HOME with a config file."""

    def __init__(self, config=None):
        self.path = Path(tempfile.mkdtemp(prefix="huurtracker-test-"))
        self.config = dict(DEFAULT_CONFIG)
        if config:
            self.config.update(config)
        (self.path / "config.json").write_text(json.dumps(self.config, indent=2), encoding="utf-8")

    def env(self, site=None, telegram=None):
        env = dict(os.environ)
        env["HUURTRACKER_HOME"] = str(self.path)
        if site:
            env["HUURTRACKER_SITE"] = site
        if telegram:
            env["HUURTRACKER_TELEGRAM_API"] = telegram
        return env

    def read_config(self):
        return json.loads((self.path / "config.json").read_text(encoding="utf-8"))

    def cleanup(self):
        shutil.rmtree(self.path, ignore_errors=True)


def import_tracker(home: TempHome, site=None, telegram=None):
    """Import huurtracker with the environment pointed at the mocks."""
    os.environ["HUURTRACKER_HOME"] = str(home.path)
    if site:
        os.environ["HUURTRACKER_SITE"] = site
    else:
        os.environ.pop("HUURTRACKER_SITE", None)
    if telegram:
        os.environ["HUURTRACKER_TELEGRAM_API"] = telegram
    else:
        os.environ.pop("HUURTRACKER_TELEGRAM_API", None)
    for name in list(sys.modules):
        if name == "huurtracker":
            del sys.modules[name]
    import huurtracker  # noqa: E402  (path is set up above)
    return huurtracker
