#!/usr/bin/env python3
"""huurtracker - track new rental homes on ikwilhuren.nu and push them to Telegram.

Python standard library only, so it runs on Termux without any pip install
(nothing to break when Termux updates its packages).

Usage:
    python3 huurtracker.py setup        # ask for the bot token, auto-detect the chat id
    python3 huurtracker.py run          # start the scheduler loop
    python3 huurtracker.py check        # one scan right now, print the result
    python3 huurtracker.py status       # print the current status
    python3 huurtracker.py --selftest   # validate the parser against the live site

Files (next to this script, or in $HUURTRACKER_HOME):
    config.json   settings + telegram credentials (chmod 600)
    state.db      sqlite: every listing we have ever seen
    log.txt       rotating log
"""

from __future__ import annotations

import argparse
import gzip
import html as html_lib
import json
import logging
import logging.handlers
import math
import os
import re
import sqlite3
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta
from pathlib import Path

# --------------------------------------------------------------------------- paths

BASE_DIR = Path(os.environ.get("HUURTRACKER_HOME") or Path(__file__).resolve().parent)
CONFIG_PATH = BASE_DIR / "config.json"
STATE_PATH = BASE_DIR / "state.db"
LOG_PATH = BASE_DIR / "log.txt"
TOKEN_PATH = BASE_DIR / "token.secret"

# when the token comes from token.secret it is never written back to config.json
_TOKEN_SOURCE = {"file": False}

# --------------------------------------------------------------------------- constants

SITE = os.environ.get("HUURTRACKER_SITE", "https://ikwilhuren.nu")
TELEGRAM_API = os.environ.get("HUURTRACKER_TELEGRAM_API", "https://api.telegram.org")
UA = (
    "Mozilla/5.0 (Linux; Android 13; Mobile) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0.0.0 Mobile Safari/537.36"
)

TICK_SECONDS = 10          # scheduler tick
COMMAND_POLL_SECONDS = 30  # how often we ask Telegram for new commands
REQUEST_DELAY = 0.3        # courtesy delay between site requests
TELEGRAM_SLEEP = 1.2       # pause between sends (per-chat rate limit)
CATCHUP_MAX_PAGES = 30     # plan 6.5: catch-up scan is capped
SEED_MAX_PAGES = 60        # hard cap for the one-off full scan
NOTIFY_BATCH = 5           # listings per photo/caption batch
CAPTION_LIMIT = 1024       # Telegram's photo caption limit

DEFAULT_CONFIG = {
    "bot_token": "",
    "chat_id": None,
    "gemeenten": ["utrecht", "amsterdam", "rotterdam"],
    "price_min": 800,
    "price_max": 1300,
    "only_direct_available": False,
    "interval_minutes": 15,
    "quiet_hours": {
        "enabled": True,
        "start": "18:00",
        "end": "07:00",
    },
    "quiet_mute": False,
    "pages": 3,
    "paused": False,
    "scrape_off": False,
    "heartbeat": True,
    "heartbeat_hour": 8,
    "keep_days": 30,
}

log = logging.getLogger("huurtracker")


# --------------------------------------------------------------------------- logging

def setup_logging(verbose: bool = False) -> None:
    """Log to stdout and to a rotating log.txt next to the script."""
    BASE_DIR.mkdir(parents=True, exist_ok=True)
    handlers = [logging.StreamHandler(sys.stdout)]
    try:
        handlers.append(
            logging.handlers.RotatingFileHandler(
                LOG_PATH, maxBytes=2 * 1024 * 1024, backupCount=2, encoding="utf-8"
            )
        )
    except OSError as exc:  # pragma: no cover - read only fs
        print(f"could not open {LOG_PATH}: {exc}", file=sys.stderr)
    logging.basicConfig(
        level=logging.DEBUG if verbose else logging.INFO,
        format="%(asctime)s %(levelname)-7s %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
        handlers=handlers,
    )


# --------------------------------------------------------------------------- config

def read_token_file():
    """Read the bot token from token.secret (optional alternative to config.json)."""
    try:
        token = TOKEN_PATH.read_text(encoding="utf-8").strip()
    except OSError:
        return None
    return token or None


def load_config() -> dict:
    """Read config.json, falling back to the defaults for missing keys."""
    cfg = json.loads(json.dumps(DEFAULT_CONFIG))  # deep copy
    try:
        raw = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
    except FileNotFoundError:
        raw = {}
    except (OSError, ValueError) as exc:
        log.warning("config.json unreadable (%s) - using defaults", exc)
        raw = {}
    if not isinstance(raw, dict):
        log.warning("config.json is not an object - using defaults")
        raw = {}
    cfg.update(raw)
    quiet = dict(DEFAULT_CONFIG["quiet_hours"])
    quiet.update(raw.get("quiet_hours") or {})
    cfg["quiet_hours"] = quiet
    _TOKEN_SOURCE["file"] = False
    if not (cfg.get("bot_token") or "").strip():
        token = read_token_file()
        if token:
            cfg["bot_token"] = token
            _TOKEN_SOURCE["file"] = True
    return cfg


def save_config(cfg: dict) -> None:
    """Write config.json atomically with 0600 permissions (it holds a bot token)."""
    stored = dict(cfg)
    if _TOKEN_SOURCE["file"]:
        # the secret stays in token.secret, config.json only holds the settings
        stored["bot_token"] = ""
    tmp = CONFIG_PATH.with_name(CONFIG_PATH.name + ".tmp")
    tmp.write_text(json.dumps(stored, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    os.chmod(tmp, 0o600)
    tmp.replace(CONFIG_PATH)
    os.chmod(CONFIG_PATH, 0o600)


# --------------------------------------------------------------------------- helpers

def strip_tags(text: str) -> str:
    """Remove html tags and unescape entities."""
    text = re.sub(r"<[^>]+>", " ", text)
    return html_lib.unescape(text)


def clean(text: str) -> str:
    """Collapse whitespace."""
    return re.sub(r"\s+", " ", strip_tags(text)).strip()


def parse_price(text: str):
    """Parse a Dutch formatted price.

    Dutch prices use a dot as thousands separator: 'EUR 1.680,-' is 1680 euros.
    float('1.680') -> 1.68, which would make every listing look cheap, so the
    separators are stripped before converting.
    """
    if not text:
        return None
    match = re.search(r"(\d[\d.\s]*(?:,\d+)?)", str(text))
    if not match:
        return None
    raw = match.group(1).strip().replace("\u00a0", "").replace(" ", "")
    if "," in raw:
        head, _, tail = raw.partition(",")
        if "." in head:
            # 1.680,50 -> European notation
            raw = head.replace(".", "") + "." + tail
        elif tail.isdigit() and len(tail) in (1, 2) and head.isdigit():
            raw = f"{head}.{tail}"          # 1680,50 -> 1680.50
        else:
            raw = head + tail               # 1,680 -> 1680
    else:
        raw = raw.replace(".", "")          # 1.680 -> 1680
    try:
        return float(raw)
    except ValueError:
        return None


def fmt_price(price) -> str:
    """Dutch style thousands separator: 1680 -> '1.680'."""
    if price is None:
        return "?"
    return f"{int(round(price)):,}".replace(",", ".")


def parse_hhmm(text):
    """'23:00' -> 1380 (minutes since midnight), or None when unparseable."""
    match = re.match(r"^\s*(\d{1,2})\s*:\s*(\d{2})\s*$", str(text or ""))
    if not match:
        return None
    hours, minutes = int(match.group(1)), int(match.group(2))
    if 0 <= hours <= 23 and 0 <= minutes <= 59:
        return hours * 60 + minutes
    return None


def in_quiet_window(quiet_hours: dict, ts: float = None) -> bool:
    """True when ts falls inside the night window (which may wrap midnight)."""
    if not quiet_hours or not quiet_hours.get("enabled", True):
        return False
    start = parse_hhmm(quiet_hours.get("start"))
    end = parse_hhmm(quiet_hours.get("end"))
    if start is None or end is None or start == end:
        return False
    moment = datetime.fromtimestamp(ts if ts is not None else time.time())
    current = moment.hour * 60 + moment.minute
    if start < end:
        return start <= current < end
    return current >= start or current < end


def effective_interval(cfg: dict, ts: float = None) -> int:
    """The check interval in minutes. Off-hours are handled by the scheduler."""
    base = int(cfg.get("interval_minutes") or 15)
    return base if base > 0 else 15


def should_scan(cfg: dict, ts: float = None) -> bool:
    """Off hours are not checked at all: no new homes are posted then."""
    return not in_quiet_window(cfg.get("quiet_hours") or {}, ts)


def quiet_window_end(quiet_hours: dict, ts: float) -> float:
    """Timestamp at which the quiet window around ts ends."""
    start = parse_hhmm(quiet_hours.get("start"))
    end = parse_hhmm(quiet_hours.get("end"))
    if start is None or end is None or start == end:
        return ts
    moment = datetime.fromtimestamp(ts)
    current = moment.hour * 60 + moment.minute
    end_moment = moment.replace(hour=end // 60, minute=end % 60, second=0, microsecond=0)
    if start < end:
        if start <= current < end:
            return end_moment.timestamp()
        return (end_moment + timedelta(days=1)).timestamp()
    if current < end:
        return end_moment.timestamp()
    return (end_moment + timedelta(days=1)).timestamp()


def active_seconds(cfg: dict, start: float, end: float) -> float:
    """Seconds between start and end, excluding the off-hours windows."""
    if end <= start:
        return 0.0
    quiet = cfg.get("quiet_hours") or {}
    start_min = parse_hhmm(quiet.get("start"))
    end_min = parse_hhmm(quiet.get("end"))
    if (not quiet.get("enabled", True) or start_min is None
            or end_min is None or start_min == end_min):
        return end - start

    total = end - start
    day = datetime.fromtimestamp(start).date()
    last_day = datetime.fromtimestamp(end).date()
    while day <= last_day:
        midnight = datetime(day.year, day.month, day.day).timestamp()
        if start_min < end_min:
            windows = [(midnight + start_min * 60, midnight + end_min * 60)]
        else:
            windows = [
                (midnight + start_min * 60, midnight + 86400),
                (midnight, midnight + end_min * 60),
            ]
        for window_start, window_end in windows:
            overlap = min(end, window_end) - max(start, window_start)
            if overlap > 0:
                total -= overlap
        day += timedelta(days=1)
    return max(0.0, total)


def published_age_text(published_at, now: float) -> str:
    if not published_at:
        return ""
    days = (now - published_at) / 86400.0
    if days < 0.5:
        return "Geplaatst vandaag"
    if days < 1.5:
        return "Geplaatst ~1 dag geleden"
    return f"Geplaatst ~{int(round(days))} dagen geleden"


# --------------------------------------------------------------------------- scraping

CARD_MARKER = '<div class="card card-woning'


def parse_card(chunk: str, now: float):
    """Turn one card of html into a listing dict (or None when it is not a card)."""
    link = re.search(r'<a class="stretched-link"[^>]*href="(/object/[^"]+)"[^>]*>(.*?)</a>', chunk, re.S)
    if not link:
        link = re.search(r'<a class="stretched-link"[^>]*href="(/object/[^"]+)"', chunk)
        if not link:
            return None
        path, title = link.group(1), ""
    else:
        path, title = link.group(1), clean(link.group(2))
    if not title:
        title = clean(chunk)[:80]

    object_id = path.strip("/").split("/")[-1]
    url = SITE + path

    text = clean(chunk)
    postcode = city = ""
    place = re.search(r"(\d{4})\s?([A-Z]{2})\s+([^-\n]+?)\s*-\s*([\d.]+)\s*Km", text)
    if place:
        postcode = f"{place.group(1)}{place.group(2)}"
        city = place.group(3).strip()
    else:
        place = re.search(r"(\d{4})\s?([A-Z]{2})\s+([A-Za-z][\w.'-]*)", text)
        if place:
            postcode = f"{place.group(1)}{place.group(2)}"
            city = place.group(3).strip()

    price_match = re.search(r"(?:EUR|€)\s*([\d.,]+)", text, re.IGNORECASE)
    price = parse_price(price_match.group(1)) if price_match else None

    surface = None
    surface_match = re.search(r"([\d.,]+)\s*m\s*2", text)
    if surface_match:
        try:
            surface = float(surface_match.group(1).replace(".", "").replace(",", "."))
        except ValueError:
            surface = None

    bedrooms = None
    bedroom_match = re.search(r"(\d+)\s*slaapkamer", text)
    if bedroom_match:
        bedrooms = int(bedroom_match.group(1))

    available_text = ""
    avail_match = re.search(r"(Direct beschikbaar|Beschikbaar vanaf\s+[\d-]+)", text)
    if avail_match:
        available_text = avail_match.group(1)
    available_from = None
    if available_text.startswith("Beschikbaar vanaf"):
        available_from = available_text.replace("Beschikbaar vanaf", "").strip()

    image = None
    image_match = re.search(r"src=['\"]([^'\"]*/media/[^'\"]+)['\"]", chunk)
    if image_match:
        raw = image_match.group(1)
        if raw.startswith("//"):
            # //d.static.nbo.nl/media/... -> use the same path on the site host, that
            # one is always reachable (the media cdn does not resolve everywhere).
            image = SITE + "/" + raw.split("//", 1)[1].split("/", 1)[1]
        elif raw.startswith("/"):
            image = SITE + raw
        else:
            image = raw

    published_at = None
    age_match = re.search(r"Sinds ([\d.]+) dagen online", chunk)
    if age_match:
        try:
            published_at = now - float(age_match.group(1)) * 86400.0
        except ValueError:
            published_at = None

    return {
        "object_id": object_id,
        "url": url,
        "title": title,
        "postcode": postcode,
        "city": city,
        "price": price,
        "surface": surface,
        "bedrooms": bedrooms,
        "available": available_text,
        "available_from": available_from,
        "available_direct": available_text.startswith("Direct beschikbaar"),
        "image": image,
        "published_at": published_at,
    }


def parse_cards(page_html: str, now: float):
    """Parse every listing card on a feed page."""
    listings = []
    for chunk in page_html.split(CARD_MARKER)[1:]:
        item = parse_card(chunk, now)
        if item and item.get("price") is not None:
            listings.append(item)
    return listings


def http_get(url: str, timeout: int = 30, retries: int = 3):
    """GET a url, return (body_text, final_url). Retries a few times."""
    last_error = None
    for attempt in range(1, retries + 1):
        try:
            request = urllib.request.Request(
                url,
                headers={
                    "User-Agent": UA,
                    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
                    "Accept-Language": "nl-NL,nl;q=0.9,en;q=0.6",
                    "Connection": "close",
                },
            )
            with urllib.request.urlopen(request, timeout=timeout) as response:
                payload = response.read()
                if response.headers.get("Content-Encoding") == "gzip":
                    payload = gzip.decompress(payload)
                charset = response.headers.get_content_charset() or "utf-8"
                return payload.decode(charset, errors="replace"), response.geturl()
        except Exception as exc:  # noqa: BLE001 - network errors are all alike here
            last_error = exc
            if attempt < retries:
                time.sleep(1.5 * attempt)
    raise last_error


def feed_url(gemeente: str, page: int) -> str:
    """The bare gemeente url is already sorted newest-first - no sort parameter."""
    if page <= 1:
        return f"{SITE}/aanbod/{gemeente}"
    return f"{SITE}/aanbod/{gemeente}/?page={page}"


def last_page_number(page_html: str) -> int:
    """Highest page number in the pagination block."""
    numbers = [int(n) for n in re.findall(r'[?&]page=(\d+)', page_html)]
    return max(numbers) if numbers else 1


def scan_feed(gemeente: str, pages: int, now: float):
    """Scan up to `pages` pages of one feed. Stops on an empty page."""
    listings = []
    for page in range(1, pages + 1):
        url = feed_url(gemeente, page)
        try:
            body, final_url = http_get(url)
        except Exception as exc:  # noqa: BLE001
            log.warning("fetch %s failed: %s", url, exc)
            break
        if page > 1 and f"page={page}" not in final_url:
            # out of range pages redirect back to page 1
            log.info("%s redirected to %s - stopping pagination", url, final_url)
            break
        cards = parse_cards(body, now)
        if not cards:
            log.info("no cards on %s - stopping pagination", url)
            break
        listings.extend(cards)
        time.sleep(REQUEST_DELAY)
    return listings


def scan_feed_all(gemeente: str, now: float):
    """Full scan of one feed (used once, to seed the database)."""
    first_url = feed_url(gemeente, 1)
    try:
        body, _ = http_get(first_url)
    except Exception as exc:  # noqa: BLE001
        log.warning("fetch %s failed: %s", first_url, exc)
        return []
    total_pages = min(last_page_number(body), SEED_MAX_PAGES)
    log.info("%s: %s pages total", gemeente, total_pages)
    listings = list(parse_cards(body, now))
    time.sleep(REQUEST_DELAY)
    for page in range(2, total_pages + 1):
        url = feed_url(gemeente, page)
        try:
            body, final_url = http_get(url)
        except Exception as exc:  # noqa: BLE001
            log.warning("fetch %s failed: %s", url, exc)
            break
        if f"page={page}" not in final_url:
            break
        cards = parse_cards(body, now)
        if not cards:
            break
        listings.extend(cards)
        time.sleep(REQUEST_DELAY)
    return listings


# --------------------------------------------------------------------------- state

SCHEMA = """
CREATE TABLE IF NOT EXISTS seen (
    object_id    TEXT PRIMARY KEY,
    published_at REAL,
    first_seen   REAL,
    notified     INTEGER DEFAULT 0,
    matched      INTEGER DEFAULT 0,
    title        TEXT,
    price        REAL,
    url          TEXT,
    postcode     TEXT,
    city         TEXT,
    surface      REAL,
    bedrooms     INTEGER,
    available    TEXT,
    image        TEXT
);
CREATE TABLE IF NOT EXISTS meta (
    key   TEXT PRIMARY KEY,
    value TEXT
);
CREATE INDEX IF NOT EXISTS seen_prune ON seen (matched, first_seen);
"""


class Store:
    """Tiny sqlite wrapper for the seen-listings table and the meta table."""

    def __init__(self, path: Path = STATE_PATH):
        path.parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(str(path), timeout=30)
        self.conn.row_factory = sqlite3.Row
        self.conn.executescript(SCHEMA)
        self.conn.commit()

    # -- meta -----------------------------------------------------------------
    def meta_get(self, key: str, default=None):
        row = self.conn.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
        return row["value"] if row else default

    def meta_set(self, key: str, value) -> None:
        self.conn.execute(
            "INSERT INTO meta (key, value) VALUES (?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (key, str(value)),
        )
        self.conn.commit()

    def meta_int(self, key: str, default: int = 0) -> int:
        try:
            return int(float(self.meta_get(key, default)))
        except (TypeError, ValueError):
            return default

    def bump(self, key: str, amount: int = 1) -> None:
        self.meta_set(key, self.meta_int(key) + amount)

    # -- seen -----------------------------------------------------------------
    def known_ids(self):
        rows = self.conn.execute("SELECT object_id FROM seen").fetchall()
        return {row["object_id"] for row in rows}

    def upsert(self, item: dict, notified: int = 0, matched: int = 0, details: bool = True) -> None:
        """Remember a listing.

        `details=False` stores just the id (and the timestamps). That is all the
        dedup needs for a listing that does not match the filter, and it keeps
        the table small: a full row is ~530 bytes, an id-only row ~120.
        """
        self.conn.execute(
            "INSERT INTO seen (object_id, published_at, first_seen, notified, matched, title,"
            " price, url, postcode, city, surface, bedrooms, available, image)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)"
            " ON CONFLICT(object_id) DO UPDATE SET"
            " published_at = excluded.published_at,"
            " notified = max(seen.notified, excluded.notified),"
            " matched = excluded.matched,"
            " title = coalesce(excluded.title, seen.title),"
            " price = coalesce(excluded.price, seen.price),"
            " url = coalesce(excluded.url, seen.url),"
            " postcode = coalesce(excluded.postcode, seen.postcode),"
            " city = coalesce(excluded.city, seen.city),"
            " surface = coalesce(excluded.surface, seen.surface),"
            " bedrooms = coalesce(excluded.bedrooms, seen.bedrooms),"
            " available = coalesce(excluded.available, seen.available),"
            " image = coalesce(excluded.image, seen.image)",
            (
                item["object_id"],
                item.get("published_at"),
                item.get("first_seen") or time.time(),
                notified,
                matched,
                item.get("title") if details else None,
                item.get("price") if details else None,
                item.get("url") if details else None,
                item.get("postcode") if details else None,
                item.get("city") if details else None,
                item.get("surface") if details else None,
                item.get("bedrooms") if details else None,
                item.get("available") if details else None,
                item.get("image") if details else None,
            ),
        )
        self.conn.commit()

    def prune(self, keep_days: int) -> int:
        """Drop the id-only rows of listings that fell out of the scan window.

        A listing that is not in the newest pages anymore is never scanned
        again, so its dedup row is dead weight. Rows of listings that matched
        are kept: they are the history behind /list.
        """
        if keep_days <= 0:
            return 0
        cutoff = time.time() - keep_days * 86400
        cursor = self.conn.execute(
            "DELETE FROM seen WHERE matched = 0 AND first_seen < ?", (cutoff,)
        )
        self.conn.commit()
        return cursor.rowcount or 0

    def count_matched(self, price_min, price_max) -> int:
        query = "SELECT COUNT(*) FROM seen WHERE price IS NOT NULL"
        params = []
        if price_min is not None:
            query += " AND price > ?"
            params.append(price_min)
        if price_max is not None:
            query += " AND price < ?"
            params.append(price_max)
        row = self.conn.execute(query, params).fetchone()
        return int(row[0])

    def recent_matches(self, limit: int = 10):
        return self.conn.execute(
            "SELECT * FROM seen WHERE matched = 1 ORDER BY first_seen DESC LIMIT ?", (limit,)
        ).fetchall()

    def close(self) -> None:
        self.conn.close()


# --------------------------------------------------------------------------- telegram

class TelegramError(RuntimeError):
    pass


def tg_api(cfg: dict, method: str, payload: dict = None, timeout: int = 60, retries: int = 3):
    """Call a Telegram bot API method with a form encoded body."""
    token = (cfg.get("bot_token") or "").strip()
    if not token:
        raise TelegramError("no bot_token in config.json - run 'huurtracker.py setup'")
    url = f"{TELEGRAM_API}/bot{token}/{method}"
    body = urllib.parse.urlencode(payload or {}).encode()
    last_error = None
    for attempt in range(1, retries + 1):
        try:
            request = urllib.request.Request(
                url,
                data=body,
                headers={
                    "User-Agent": UA,
                    "Content-Type": "application/x-www-form-urlencoded",
                    "Connection": "close",
                },
            )
            with urllib.request.urlopen(request, timeout=timeout) as response:
                raw = response.read().decode("utf-8", "replace")
            result = json.loads(raw)
            if not result.get("ok"):
                raise TelegramError(f"{method}: {result.get('description')}")
            return result.get("result")
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", "replace")[:300]
            last_error = TelegramError(f"{method}: HTTP {exc.code} {detail}")
            if exc.code in (400, 401, 403, 404):
                break  # a bad request will not get better by retrying
        except TelegramError as exc:
            last_error = exc
            if "retry after" not in str(exc).lower():
                break
        except Exception as exc:  # noqa: BLE001
            last_error = exc
        if attempt < retries:
            time.sleep(2 * attempt)
    raise last_error


def encode_multipart(fields: dict, files: dict):
    """Build a multipart/form-data body (used to upload a photo as a file)."""
    boundary = "----huurtracker" + os.urandom(8).hex()
    chunks = bytearray()
    for name, value in fields.items():
        chunks += f"--{boundary}\r\n".encode()
        chunks += f'Content-Disposition: form-data; name="{name}"\r\n\r\n'.encode()
        chunks += f"{value}\r\n".encode()
    for name, (filename, content, content_type) in files.items():
        chunks += f"--{boundary}\r\n".encode()
        chunks += f'Content-Disposition: form-data; name="{name}"; filename="{filename}"\r\n'.encode()
        chunks += f"Content-Type: {content_type}\r\n\r\n".encode()
        chunks += content + b"\r\n"
    chunks += f"--{boundary}--\r\n".encode()
    return bytes(chunks), f"multipart/form-data; boundary={boundary}"


def tg_api_multipart(cfg: dict, method: str, fields: dict, files: dict, timeout: int = 90):
    """Call a Telegram method with a multipart body (file upload)."""
    token = (cfg.get("bot_token") or "").strip()
    if not token:
        raise TelegramError("no bot_token in config.json - run 'huurtracker.py setup'")
    body, content_type = encode_multipart(fields, files)
    request = urllib.request.Request(
        f"{TELEGRAM_API}/bot{token}/{method}",
        data=body,
        headers={"User-Agent": UA, "Content-Type": content_type, "Connection": "close"},
    )
    with urllib.request.urlopen(request, timeout=timeout) as response:
        result = json.loads(response.read().decode("utf-8", "replace"))
    if not result.get("ok"):
        raise TelegramError(f"{method}: {result.get('description')}")
    return result.get("result")


def tg_send_text(cfg: dict, chat_id, text: str) -> None:
    tg_api(
        cfg,
        "sendMessage",
        {
            "chat_id": chat_id,
            "text": text,
            "parse_mode": "HTML",
            "disable_web_page_preview": "true",
        },
    )


def tg_send_photo(cfg: dict, chat_id, photo_url: str, caption: str, reply_markup: dict) -> None:
    tg_api(
        cfg,
        "sendPhoto",
        {
            "chat_id": chat_id,
            "photo": photo_url,
            "caption": caption,
            "parse_mode": "HTML",
            "reply_markup": json.dumps(reply_markup),
        },
    )


def tg_send_photo_file(cfg: dict, chat_id, content: bytes, caption: str, reply_markup: dict) -> None:
    tg_api_multipart(
        cfg,
        "sendPhoto",
        {
            "chat_id": chat_id,
            "caption": caption,
            "parse_mode": "HTML",
            "reply_markup": json.dumps(reply_markup),
        },
        {"photo": ("woning.jpg", content, "image/jpeg")},
    )


def download_image(url: str, timeout: int = 30):
    request = urllib.request.Request(url, headers={"User-Agent": UA, "Connection": "close"})
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return response.read()


# --------------------------------------------------------------------------- notifications

def listing_lines(item: dict, now: float):
    """The caption lines of one listing (plan 4.1)."""
    lines = [f"<b>{html_lib.escape(item.get('title') or 'Woning')}</b>"]
    place = " ".join(part for part in (item.get("postcode"), item.get("city")) if part)
    if place:
        lines.append(html_lib.escape(place))
    facts = [f"EUR {fmt_price(item.get('price'))}/mnd"]
    if item.get("surface"):
        facts.append(f"{int(round(item['surface']))} m2")
    if item.get("bedrooms"):
        facts.append(f"{item['bedrooms']} slaapkamers")
    lines.append(html_lib.escape(" - ".join(facts)))
    if item.get("available"):
        lines.append(html_lib.escape(item["available"]))
    age = published_age_text(item.get("published_at"), now)
    if age:
        lines.append(age)
    return lines


def build_caption(items, now: float, header: str = "") -> str:
    lines = []
    if header:
        lines.append(f"<b>{html_lib.escape(header)}</b>")
    for item in items:
        lines.extend(listing_lines(item, now))
    return "\n".join(lines)


def build_batches(items, now: float):
    """Split new listings into caption-sized batches (Telegram caps captions at 1024)."""
    batches = []
    current = []
    for item in items:
        candidate = current + [item]
        header = f"{len(candidate)} nieuwe woning" + ("en" if len(candidate) > 1 else "")
        caption = build_caption(candidate, now, header if len(candidate) > 1 else "")
        if len(caption) > CAPTION_LIMIT and current:
            batches.append(current)
            current = [item]
        else:
            current = candidate
        if len(current) >= NOTIFY_BATCH:
            batches.append(current)
            current = []
    if current:
        batches.append(current)
    return batches


def build_keyboard(items) -> dict:
    """One inline button per listing, pointing at the listing page."""
    rows = []
    for index, item in enumerate(items, start=1):
        text = "Bekijk woning" if len(items) == 1 else f"Bekijk woning {index}"
        rows.append([{"text": text, "url": item["url"]}])
    return {"inline_keyboard": rows}


def send_batch(cfg: dict, items, now: float) -> None:
    """Send one batch: photo + combined caption + inline buttons."""
    chat_id = cfg.get("chat_id")
    header = f"{len(items)} nieuwe woning" + ("en" if len(items) > 1 else "")
    caption = build_caption(items, now, header if len(items) > 1 else "")
    keyboard = build_keyboard(items)
    photo_item = next((item for item in items if item.get("image")), None)

    if photo_item:
        try:
            tg_send_photo(cfg, chat_id, photo_item["image"], caption, keyboard)
            return
        except Exception as exc:  # noqa: BLE001
            log.warning("sendPhoto by url failed (%s) - retrying as upload", exc)
            try:
                content = download_image(photo_item["image"])
                tg_send_photo_file(cfg, chat_id, content, caption, keyboard)
                return
            except Exception as exc:  # noqa: BLE001
                log.warning("sendPhoto by upload failed (%s) - sending text", exc)
    # last resort: a plain message still gets the listing in front of the user
    tg_send_text(cfg, chat_id, caption)


def notify_new(cfg: dict, store: Store, items):
    """Send new listings. Returns the listings that were really delivered.

    A listing that could not be delivered stays unknown, so the next cycle
    tries again - a telegram outage must never swallow a listing.
    """
    if not items:
        return []
    now = time.time()
    delivered = []
    for batch in build_batches(items, now):
        try:
            send_batch(cfg, batch, now)
        except Exception as exc:  # noqa: BLE001
            log.error("could not send batch of %s listings: %s", len(batch), exc)
            continue
        delivered.extend(batch)
        log.info("sent %s new listing(s)", len(batch))
        time.sleep(TELEGRAM_SLEEP)
    return delivered


# --------------------------------------------------------------------------- scanning

def matches_filter(cfg: dict, item: dict) -> bool:
    """EUR price_min < rent < price_max (strict), plus the optional availability filter."""
    price = item.get("price")
    if price is None:
        return False
    price_min = cfg.get("price_min")
    price_max = cfg.get("price_max")
    if price_min is not None and price <= price_min:
        return False
    if price_max is not None and price >= price_max:
        return False
    if cfg.get("only_direct_available") and not item.get("available_direct"):
        return False
    return True


def seed_database(cfg: dict, store: Store):
    """First run: fill the database silently and report how many homes match."""
    now = time.time()
    listings = []
    for gemeente in cfg.get("gemeenten") or []:
        listings.extend(scan_feed_all(gemeente, now))
    matches = [item for item in listings if matches_filter(cfg, item)]
    for item in listings:
        item["first_seen"] = now
        matched = 1 if matches_filter(cfg, item) else 0
        # only the matching homes need their details, the rest just need an id
        store.upsert(item, notified=0, matched=matched, details=bool(matched))
    store.meta_set("seeded", 1)
    store.meta_set("last_run", now)
    store.meta_set("last_success", now)
    store.meta_set("last_match_count", len(matches))
    log.info("seeded %s listings, %s match the filter", len(listings), len(matches))
    return listings, matches


def decide_pages(cfg: dict, store: Store, now: float):
    """How many pages to scan: normally cfg['pages'], more after a gap (plan 6.5)."""
    base = max(1, int(cfg.get("pages") or 3))
    last_success = store.meta_int("last_success", 0)
    if not last_success:
        return base
    interval = effective_interval(cfg, now) * 60
    # the overnight gap is not a missed scan: only count hours we actually watch
    gap = active_seconds(cfg, last_success, now)
    if gap > interval:
        missed = math.ceil(gap / interval)
        pages = min(CATCHUP_MAX_PAGES, max(base, missed * base))
        log.info("catching up: %.0f min gap -> %s pages per feed", gap / 60, pages)
        return pages
    return base


def run_cycle(cfg: dict, store: Store, force: bool = False):
    """One full check of all configured feeds."""
    now = time.time()
    if not store.meta_get("seeded"):
        listings, matches = seed_database(cfg, store)
        summary = (
            f"{len(matches)} homes currently match EUR {fmt_price(cfg.get('price_min'))}"
            f"-EUR {fmt_price(cfg.get('price_max'))}. I'll ping you on new ones."
        )
        try:
            tg_send_text(cfg, cfg.get("chat_id"), summary)
        except Exception as exc:  # noqa: BLE001
            log.warning("could not send the seed summary: %s", exc)
        return {"seeded": True, "scanned": len(listings), "matches": len(matches), "new": 0}

    pages = decide_pages(cfg, store, now)
    listings = []
    for gemeente in cfg.get("gemeenten") or []:
        listings.extend(scan_feed(gemeente, pages, now))

    known = store.known_ids()
    new_matches = []
    for item in listings:
        item["first_seen"] = now
        if item["object_id"] in known:
            continue
        if matches_filter(cfg, item):
            new_matches.append(item)
        else:
            # remember the id (for the dedup), the details are not needed
            store.upsert(item, notified=0, matched=0, details=False)

    match_count = sum(1 for item in listings if matches_filter(cfg, item))
    store.meta_set("last_match_count", match_count)

    sent = 0
    # quiet_mute only silences the alerts, the checking keeps going
    muted = bool(cfg.get("quiet_mute")) and in_quiet_window(cfg.get("quiet_hours") or {}, now)
    if new_matches and not muted:
        delivered = notify_new(cfg, store, new_matches)
        sent = len(delivered)
        for item in delivered:
            store.upsert(item, notified=1, matched=1)
        if sent < len(new_matches):
            log.warning(
                "%s listing(s) could not be delivered - they are retried next cycle",
                len(new_matches) - sent,
            )
    else:
        for item in new_matches:
            store.upsert(item, notified=0, matched=1)
        if new_matches and muted:
            log.info("%s new listing(s) muted (quiet hours)", len(new_matches))

    store.bump("checks")
    store.bump("new_matches", sent)
    store.meta_set("last_run", now)
    store.meta_set("last_success", now)
    prune_if_due(cfg, store, now)
    log.info("check done: %s scanned, %s matching, %s new, %s sent", len(listings), match_count, len(new_matches), sent)
    return {"seeded": False, "scanned": len(listings), "matches": match_count, "new": len(new_matches), "sent": sent}


def prune_if_due(cfg: dict, store: Store, now: float) -> None:
    """Once a day drop the dedup rows that can no longer be needed."""
    keep_days = int(cfg.get("keep_days") or 0)
    if keep_days <= 0:
        return
    today = datetime.fromtimestamp(now).strftime("%Y-%m-%d")
    if store.meta_get("last_prune_date") == today:
        return
    removed = store.prune(keep_days)
    store.meta_set("last_prune_date", today)
    if removed:
        log.info("pruned %s old listing row(s) (kept %s days)", removed, keep_days)


def send_heartbeat(cfg: dict, store: Store, now: float) -> None:
    """One message per morning so a dead tracker is noticed (plan 10)."""
    if not cfg.get("heartbeat", True):
        return
    moment = datetime.fromtimestamp(now)
    if moment.hour < int(cfg.get("heartbeat_hour") or 8):
        return
    today = moment.strftime("%Y-%m-%d")
    if store.meta_get("last_heartbeat_date") == today:
        return
    checks = store.meta_int("checks")
    new_matches = store.meta_int("new_matches")
    try:
        tg_send_text(
            cfg,
            cfg.get("chat_id"),
            f"Tracker alive, {checks} checks, {new_matches} new matches.",
        )
        store.meta_set("last_heartbeat_date", today)
    except Exception as exc:  # noqa: BLE001
        log.warning("heartbeat failed: %s", exc)


# --------------------------------------------------------------------------- commands

def parse_interval(text: str):
    """'30', '2h', '1h30m' -> minutes."""
    text = text.strip().lower()
    if re.fullmatch(r"\d+", text):
        return int(text)
    match = re.fullmatch(r"(?:(\d+)h)?\s*(?:(\d+)m)?", text)
    if match and (match.group(1) or match.group(2)):
        return int(match.group(1) or 0) * 60 + int(match.group(2) or 0)
    return None


def parse_price_range(text: str):
    """'800-1500' -> (800, 1500). 'off' -> (None, None)."""
    text = text.strip().replace("\u2013", "-").replace(" ", "")
    if text.lower() in ("off", "none", "disable"):
        return None, None
    match = re.fullmatch(r"(\d+)?-(\d+)?", text)
    if not match or (not match.group(1) and not match.group(2)):
        return None
    low = int(match.group(1)) if match.group(1) else None
    high = int(match.group(2)) if match.group(2) else None
    if low is not None and high is not None and low > high:
        low, high = high, low
    return low, high


def parse_quiet_window(text: str):
    """'22:00-06:00' -> (start, end)."""
    text = text.strip().replace("\u2013", "-").replace(" ", "")
    match = re.fullmatch(r"(\d{1,2}:\d{2})-(\d{1,2}:\d{2})", text)
    if not match:
        return None
    start, end = match.group(1), match.group(2)
    if parse_hhmm(start) is None or parse_hhmm(end) is None:
        return None
    return start, end


def status_text(cfg: dict, store: Store, now: float) -> str:
    last_run = store.meta_int("last_run", 0)
    interval = effective_interval(cfg, now)
    quiet = cfg.get("quiet_hours") or {}
    off_hours = not should_scan(cfg, now)
    if off_hours:
        next_run = quiet_window_end(quiet, now)
    else:
        next_run = (last_run + interval * 60) if last_run else now
        if not should_scan(cfg, next_run):
            next_run = quiet_window_end(quiet, next_run)
    if last_run or off_hours:
        next_text = datetime.fromtimestamp(next_run).strftime("%H:%M")
        in_minutes = max(0, int((next_run - now) // 60))
        next_line = f"{next_text} (in {in_minutes} min)"
    else:
        next_line = "not scheduled yet"
    if last_run:
        age = int((now - last_run) // 60)
        last_line = f"{datetime.fromtimestamp(last_run).strftime('%H:%M')} ({age} min ago)"
    else:
        last_line = "never"
    window = (
        f"{quiet.get('start')}-{quiet.get('end')} (no checks)"
        if quiet.get("enabled", True)
        else "disabled"
    )
    tracked = store.count_matched(cfg.get("price_min"), cfg.get("price_max"))
    if cfg.get("paused"):
        state = "paused"
    elif cfg.get("scrape_off"):
        state = "scraping off"
    elif off_hours:
        state = "off hours"
    else:
        state = "running"
    return "\n".join(
        [
            "<b>Tracker status</b>",
            "",
            f"Last check: {last_line}",
            f"Next check: {next_line}",
            f"Interval now: {interval} min",
            f"Off hours: {window}"
            + (" (alerts muted)" if cfg.get("quiet_mute") else ""),
            f"Rent filter: EUR {fmt_price(cfg.get('price_min'))} - EUR {fmt_price(cfg.get('price_max'))}",
            f"Matching homes (last scan): {store.meta_int('last_match_count', 0)}",
            f"Tracked matches: {tracked}",
            f"Checks: {store.meta_int('checks')} | New since start: {store.meta_int('new_matches')}",
            f"State: {state}",
        ]
    )


def handle_command(cfg: dict, text: str, chat_id, store: Store):
    """Handle one incoming message. Returns (reply_text_or_None, config_changed)."""
    parts = text.strip().split()
    if not parts:
        return None, False
    raw_command = parts[0]
    is_command = raw_command.startswith("/")
    command = raw_command.lstrip("/").split("@")[0].lower()
    args = parts[1:]
    now = time.time()

    if command == "start":
        return (
            "<b>Huurtracker is running</b>\n\n"
            "I watch ikwilhuren.nu for new homes in "
            + ", ".join(cfg.get("gemeenten") or [])
            + f" between EUR {fmt_price(cfg.get('price_min'))} and EUR {fmt_price(cfg.get('price_max'))}.\n\n"
            "Commands: /status /interval /quiet /price /run /list /pause /resume\n"
            "Type /help for the details.",
            False,
        )

    if command == "help":
        return (
            "<b>Commands</b>\n"
            "/status - everything that is going on\n"
            "/interval - show the check interval\n"
            "/interval 30 - set it (1-1440 minutes, 2h works too)\n"
            "/interval off - stop checking\n"
            "/quiet - show the off-hours window (no checks then)\n"
            "/quiet 22:00-06:00 - set the off-hours window\n"
            "/quiet off - check day and night\n"
            "/price 800-1500 - change the rent filter\n"
            "/price off - no rent filter\n"
            "/mutenight on|off - silence alerts at night\n"
            "/run - check right now\n"
            "/list - the last homes that matched\n"
            "/pause - stop everything\n"
            "/resume - start again",
            False,
        )

    if command == "status":
        return status_text(cfg, store, now), False

    if command == "interval":
        if not args:
            return f"Interval: {int(cfg.get('interval_minutes') or 15)} min (checks every {effective_interval(cfg, now)} min right now)", False
        if args[0].lower() == "off":
            cfg["scrape_off"] = True
            return "Scraping is off. Use /resume to start again.", True
        minutes = parse_interval(args[0])
        if minutes is None or not (1 <= minutes <= 1440):
            return "Usage: /interval 30 | /interval 2h | /interval off", False
        cfg["interval_minutes"] = minutes
        if cfg.get("scrape_off"):
            cfg["scrape_off"] = False
        return f"Interval set to {minutes} min. Takes effect immediately.", True

    if command == "quiet":
        quiet = cfg.get("quiet_hours") or {}
        if not args:
            state = "on" if quiet.get("enabled", True) else "off"
            return (
                f"Off hours: {quiet.get('start')}-{quiet.get('end')} ({state}). "
                "No checks happen in this window.",
                False,
            )
        if args[0].lower() == "off":
            quiet["enabled"] = False
            cfg["quiet_hours"] = quiet
            return "Off hours off. Checks run every interval, day and night.", True
        window = parse_quiet_window(args[0])
        if window is None:
            return "Usage: /quiet 22:00-06:00 | /quiet off", False
        quiet["start"], quiet["end"] = window
        quiet["enabled"] = True
        cfg["quiet_hours"] = quiet
        return f"Off hours set to {window[0]}-{window[1]}. No checks in that window.", True

    if command == "price":
        if not args:
            return (
                f"Rent filter: EUR {fmt_price(cfg.get('price_min'))} - EUR {fmt_price(cfg.get('price_max'))}",
                False,
            )
        low, high = parse_price_range(args[0])
        if low is None and high is None and args[0].lower() not in ("off", "none", "disable"):
            return "Usage: /price 800-1500 | /price off", False
        cfg["price_min"] = low
        cfg["price_max"] = high
        return f"Rent filter set to {fmt_price(low)} - {fmt_price(high)}.", True

    if command == "mutenight":
        if not args:
            return f"Night alerts are {'muted' if cfg.get('quiet_mute') else 'sent'}.", False
        value = args[0].lower() in ("on", "true", "yes", "1")
        cfg["quiet_mute"] = value
        return f"Night alerts {'muted' if value else 'enabled'}.", True

    if command == "run":
        if cfg.get("paused"):
            return "The tracker is paused. Use /resume first.", False
        if cfg.get("scrape_off"):
            return "Scraping is off. Use /interval 15 to start again.", False
        try:
            result = run_cycle(cfg, store, force=True)
        except Exception as exc:  # noqa: BLE001
            log.exception("manual run failed")
            return f"The check failed: {exc}", False
        if result.get("seeded"):
            return (
                f"Done. {result['scanned']} homes scanned, {result['matches']} match the filter. "
                "Nothing new to report.",
                False,
            )
        return (
            f"Checked. {result['scanned']} homes scanned, {result['matches']} matching, "
            f"{result['new']} new, {result['sent']} sent.",
            False,
        )

    if command == "list":
        rows = store.recent_matches(10)
        if not rows:
            return "No homes found yet.", False
        lines = ["<b>Last homes that matched</b>", ""]
        for row in rows:
            place = " ".join(part for part in (row["postcode"], row["city"]) if part)
            title = html_lib.escape(row["title"] or "Woning")
            detail = f"EUR {fmt_price(row['price'])}/mnd"
            if place:
                detail += f" - {html_lib.escape(place)}"
            lines.append(f"• {title}")
            lines.append(f"  {detail}")
        return "\n".join(lines), False

    if command == "pause":
        cfg["paused"] = True
        return "Paused. Nothing is checked and no alerts are sent. Use /resume to start again.", True

    if command == "resume":
        cfg["paused"] = False
        cfg["scrape_off"] = False
        return "Running again.", True

    if is_command:
        return "Unknown command. Type /help for the list.", False
    return None, False


def poll_commands(cfg: dict, store: Store) -> None:
    """Fetch new commands from Telegram and act on them."""
    payload = {"timeout": 0, "allowed_updates": json.dumps(["message"])}
    offset = store.meta_get("tg_offset")
    if offset:
        payload["offset"] = int(offset)
    updates = tg_api(cfg, "getUpdates", payload, timeout=30) or []
    if not updates:
        return
    highest = None
    changed = False
    for update in updates:
        update_id = update.get("update_id")
        if update_id is not None:
            highest = update_id if highest is None else max(highest, update_id)
        message = update.get("message") or {}
        text = (message.get("text") or "").strip()
        chat = (message.get("chat") or {}).get("id")
        if not text or chat is None:
            continue
        if not cfg.get("chat_id"):
            cfg["chat_id"] = chat
            changed = True
        try:
            reply, config_changed = handle_command(cfg, text, chat, store)
            changed = changed or config_changed
            if reply:
                tg_send_text(cfg, chat, reply)
        except Exception as exc:  # noqa: BLE001
            log.exception("command %r failed", text)
            try:
                tg_send_text(cfg, chat, f"Something went wrong: {exc}")
            except Exception:  # noqa: BLE001
                pass
    if highest is not None:
        store.meta_set("tg_offset", highest + 1)
    if changed:
        save_config(cfg)


# --------------------------------------------------------------------------- modes

def cmd_setup(args) -> int:
    """Ask for the bot token, find the chat id through getUpdates, write config.json."""
    cfg = load_config()
    token = (args.token or "").strip()
    from_file = False
    if not token and args.token_file:
        token_path = Path(args.token_file).expanduser()
        if token_path.exists():
            token = token_path.read_text(encoding="utf-8").strip()
            from_file = True
    if not token and not from_file:
        token = (cfg.get("bot_token") or "").strip()
        from_file = _TOKEN_SOURCE["file"]
    if not token:
        token = read_token_file() or ""
        from_file = bool(token)
    if not token:
        if not sys.stdin.isatty():
            print("No token given. Usage: huurtracker.py setup <bot_token>", file=sys.stderr)
            return 2
        print("Paste the bot token from @BotFather (it looks like 123456:ABC-DEF...):")
        token = input("token: ").strip()
    if not token:
        print("No token given.", file=sys.stderr)
        return 2

    probe = dict(cfg)
    probe["bot_token"] = token
    try:
        me = tg_api(probe, "getMe", timeout=30)
    except Exception as exc:  # noqa: BLE001
        print(f"That token does not work: {exc}", file=sys.stderr)
        return 1
    print(f"Token ok, connected to @{me.get('username')}.")

    chat_id = cfg.get("chat_id")
    if not chat_id:
        print("Now open Telegram, start a chat with the bot and press Start.")
        deadline = time.time() + (args.timeout or 120)
        offset = None
        while time.time() < deadline:
            payload = {"timeout": 0, "allowed_updates": json.dumps(["message"])}
            if offset:
                payload["offset"] = offset
            try:
                updates = tg_api(probe, "getUpdates", payload, timeout=30) or []
            except Exception as exc:  # noqa: BLE001
                log.warning("getUpdates failed: %s", exc)
                time.sleep(3)
                continue
            for update in updates:
                offset = update.get("update_id", 0) + 1
                message = update.get("message") or {}
                chat = (message.get("chat") or {}).get("id")
                if chat is not None:
                    chat_id = chat
                    print(f"Found chat id {chat_id}.")
                    break
            if chat_id:
                break
            print("  still waiting for a message...", end="\r")
            time.sleep(3)
        if not chat_id:
            print("\nNo chat id found. Send /start to the bot and run setup again.", file=sys.stderr)
            return 1

    if from_file and TOKEN_PATH.exists():
        try:
            os.chmod(TOKEN_PATH, 0o600)
        except OSError:
            pass
    cfg["bot_token"] = token
    cfg["chat_id"] = int(chat_id)
    _TOKEN_SOURCE["file"] = from_file
    save_config(cfg)
    print(f"Saved {CONFIG_PATH} (chmod 600).")
    if from_file:
        print(f"The token stays in {TOKEN_PATH} and is not copied into config.json.")
    print("Start the tracker with:  python3 huurtracker.py run")
    return 0


def cmd_check(args) -> int:
    """One scan, printed to the terminal (no Telegram needed)."""
    cfg = load_config()
    now = time.time()
    pages = args.pages or max(1, int(cfg.get("pages") or 3))
    listings = []
    for gemeente in cfg.get("gemeenten") or []:
        listings.extend(scan_feed(gemeente, pages, now))
    matches = [item for item in listings if matches_filter(cfg, item)]
    print(f"scanned {len(listings)} listings over {len(cfg.get('gemeenten') or [])} feed(s), {len(matches)} match")
    for item in matches[:20]:
        age = published_age_text(item.get("published_at"), now)
        print(
            f"  EUR {fmt_price(item['price']):>7}  {item['postcode']} {item['city']:<12} "
            f"{item['title'][:40]:<42} {item['available'] or ''} {age}"
        )
    if len(matches) > 20:
        print(f"  ... and {len(matches) - 20} more")
    return 0


def cmd_status(args) -> int:
    cfg = load_config()
    store = Store()
    print(status_text(cfg, store, time.time()).replace("<b>", "").replace("</b>", ""))
    store.close()
    return 0


def cmd_run(args) -> int:
    """The scheduler loop."""
    cfg = load_config()
    if not cfg.get("bot_token"):
        print("No bot_token configured. Run:  python3 huurtracker.py setup", file=sys.stderr)
        return 2
    store = Store()
    log.info("huurtracker started (interval %s min)", cfg.get("interval_minutes"))
    last_poll = 0.0
    try:
        while True:
            cfg = load_config()  # re-read every tick: commands take effect at once
            now = time.time()
            if not cfg.get("paused") and not cfg.get("scrape_off") and should_scan(cfg, now):
                interval = effective_interval(cfg, now)
                last_run = store.meta_int("last_run", 0)
                if not last_run or now >= last_run + interval * 60:
                    # a failed check is retried after a minute, not on every tick
                    if now - store.meta_int("last_attempt", 0) >= 60:
                        store.meta_set("last_attempt", now)
                        try:
                            run_cycle(cfg, store)
                            send_heartbeat(cfg, store, time.time())
                        except Exception:  # noqa: BLE001
                            log.exception("check failed, will retry")
            if now - last_poll >= COMMAND_POLL_SECONDS:
                last_poll = now
                try:
                    poll_commands(cfg, store)
                except TelegramError as exc:
                    log.warning("telegram poll failed: %s", exc)
                except Exception:  # noqa: BLE001
                    log.exception("command poll failed")
            time.sleep(TICK_SECONDS)
    except KeyboardInterrupt:
        log.info("stopped")
    finally:
        store.close()
    return 0


def cmd_selftest(args) -> int:
    """Check the parser against the live site + a few offline assertions."""
    failures = []

    def check(name, condition, detail=""):
        status = "ok  " if condition else "FAIL"
        print(f"[{status}] {name}{(' - ' + detail) if detail else ''}")
        if not condition:
            failures.append(name)

    # --- offline ------------------------------------------------------------
    check("price 1.680 (dutch thousands separator)", parse_price("EUR 1.680,-") == 1680.0)
    check("price 987 (no separator)", parse_price("€ 987,- /mnd") == 987.0)
    check("price 3.704 (max of the amsterdam feed)", parse_price("€ 3.704,- /mnd") == 3704.0)
    check("price with decimals", parse_price("1.680,50") == 1680.5)
    check("price none", parse_price("no price") is None)
    now = time.time()
    midnight = datetime.fromtimestamp(now).replace(hour=23, minute=30, second=0, microsecond=0).timestamp()
    early = datetime.fromtimestamp(now).replace(hour=6, minute=30, second=0, microsecond=0).timestamp()
    noon = datetime.fromtimestamp(now).replace(hour=12, minute=0, second=0, microsecond=0).timestamp()
    check("quiet window catches 23:30", in_quiet_window({"enabled": True, "start": "23:00", "end": "07:00"}, midnight))
    check("quiet window catches 06:30", in_quiet_window({"enabled": True, "start": "23:00", "end": "07:00"}, early))
    check("quiet window ignores 12:00", not in_quiet_window({"enabled": True, "start": "23:00", "end": "07:00"}, noon))
    off_hours = {"enabled": True, "start": "18:00", "end": "07:00"}
    evening = datetime.fromtimestamp(now).replace(hour=17, minute=0, second=0, microsecond=0).timestamp()
    check("off hours skip the check", not should_scan({"quiet_hours": off_hours}, midnight))
    check("work hours are scanned", should_scan({"quiet_hours": off_hours}, noon))
    check("off-hours window ends at 07:00", datetime.fromtimestamp(quiet_window_end(off_hours, midnight)).hour == 7)
    check("overnight gap is not a missed scan", active_seconds({"quiet_hours": off_hours}, evening, evening + 14 * 3600) == 3600)
    check("filter is strict on both ends", not matches_filter({"price_min": 800, "price_max": 1300}, {"price": 800.0}))
    check("filter accepts 1299", matches_filter({"price_min": 800, "price_max": 1300}, {"price": 1299.0}))
    check("filter rejects 1300", not matches_filter({"price_min": 800, "price_max": 1300}, {"price": 1300.0}))
    check("interval parser 2h", parse_interval("2h") == 120)
    check("interval parser 45m", parse_interval("45m") == 45)
    check("price range parser", parse_price_range("800-1500") == (800, 1500))
    check("quiet window parser", parse_quiet_window("22:00-06:00") == ("22:00", "06:00"))

    # --- live ---------------------------------------------------------------
    print("\nlive check against ikwilhuren.nu:")
    total = 0
    for gemeente in ("utrecht", "amsterdam", "rotterdam"):
        try:
            body, _ = http_get(feed_url(gemeente, 1))
        except Exception as exc:  # noqa: BLE001
            check(f"fetch {gemeente}", False, str(exc))
            continue
        cards = parse_cards(body, time.time())
        check(f"{gemeente}: cards parsed", len(cards) > 0, f"{len(cards)} cards")
        if not cards:
            continue
        total += len(cards)
        sample = cards[0]
        check(f"{gemeente}: url looks right", sample["url"].startswith(SITE + "/object/"), sample["url"])
        check(f"{gemeente}: title found", bool(sample["title"]), sample["title"])
        check(f"{gemeente}: price parsed", sample["price"] is not None, str(sample["price"]))
        check(f"{gemeente}: image found", bool(sample.get("image")), str(sample.get("image")))
        check(f"{gemeente}: address found", bool(sample.get("postcode")), f"{sample.get('postcode')} {sample.get('city')}")
        prices = [item["price"] for item in cards]
        check(f"{gemeente}: prices are sane", all(500 <= p <= 6000 for p in prices), f"min {min(prices)} max {max(prices)}")
        for item in cards[:3]:
            print(
                f"    EUR {fmt_price(item['price']):>7}  {item['postcode']} {item['city']:<12} "
                f"{item['title'][:44]:<46} {item['available']}"
            )
    check("all feeds returned cards", total >= 3, f"{total} cards")

    print()
    if failures:
        print(f"FAILED: {len(failures)} check(s): {', '.join(failures)}")
        return 1
    print("all checks passed")
    return 0


# --------------------------------------------------------------------------- main

def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Track new rental homes on ikwilhuren.nu")
    parser.add_argument("mode", nargs="?", default="run",
                        choices=["run", "setup", "check", "status"],
                        help="run (default), setup, check or status")
    parser.add_argument("--token", help="bot token (setup only)")
    parser.add_argument("--token-file", help="file with the bot token (setup only)")
    parser.add_argument("--timeout", type=int, default=120, help="seconds to wait for a chat id (setup only)")
    parser.add_argument("--pages", type=int, default=0, help="pages per feed to scan (check only)")
    parser.add_argument("--selftest", action="store_true", help="validate the parser and exit")
    parser.add_argument("-v", "--verbose", action="store_true", help="debug logging")
    args = parser.parse_args(argv)

    setup_logging(args.verbose)

    if args.selftest:
        return cmd_selftest(args)
    if args.mode == "setup":
        return cmd_setup(args)
    if args.mode == "check":
        return cmd_check(args)
    if args.mode == "status":
        return cmd_status(args)
    return cmd_run(args)


if __name__ == "__main__":
    sys.exit(main())
