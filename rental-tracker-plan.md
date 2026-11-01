# Rental Tracker — Android (Termux) + Telegram bot

Track new rental homes on **ikwilhuren.nu** for the Utrecht and Amsterdam areas,
and get a Telegram push within ~15 minutes of a listing going live.

- **Status:** implemented (see `huurtracker.py`, `run.sh`, `tests/`)
- **Runner:** Termux on an Android phone
- **Notifications:** Telegram bot
- **Rent filter:** EUR 800 < rent < EUR 1.300 (56 homes currently match)

---

## 1. Decisions locked

| Decision | Value |
|---|---|
| Runner | Termux on Android, `tmux` session, auto-restarts on boot |
| Notifications | Telegram bot (`sendPhoto` + inline button -> listing) |
| Feeds | `ikwilhuren.nu/aanbod/utrecht` + `/aanbod/amsterdam` + `/aanbod/rotterdam` (10 km radius each) |
| Rent filter | EUR 800 < rent < EUR 1.300 -> currently 56 matching homes |
| Availability | both `Direct beschikbaar` and `Beschikbaar vanaf ...` |
| Interval | 15 min base, **live-adjustable** via `/interval` |
| Off hours | 18:00 -> 07:00 -> **no checks at all** (agencies publish nothing then) |
| Dependencies | Python **stdlib only** (no pip, nothing to break on Termux) |

---

## 2. Source site facts (verified against the live site)

Everything below was tested with live requests while writing this plan.

### 2.1 Feed URLs

```
https://ikwilhuren.nu/aanbod/utrecht      -> 139 listings, 14 pages
https://ikwilhuren.nu/aanbod/amsterdam    -> 267 listings, 27 pages
```

### 2.2 The `sort` parameter is a trap - drop it

The original URL `https://ikwilhuren.nu/aanbod/?sort=aanbodDESC` is **not** what
we want. The site ignores `sort` on gemeente URLs and silently returns a
different order. The bare `/aanbod/<slug>` is already sorted **newest-published-first**,
which is exactly what a tracker needs.

Verified: with the bare gemeente URL the cards carry
`Sinds 0.816... dagen online`, `1.816...`, `2.816...` in ascending order.
With `?sort=aanbodDESC` those badges are absent - a different ordering entirely.

### 2.3 `/aanbod/<slug>` is a 10 km radius search, not a municipality filter

The card shows `postcode + city - XKm.`, so each gemeente slug searches a radius
around that place. Actual coverage of the feeds:

| Feed | Cities covered |
|---|---|
| `/aanbod/utrecht` | Utrecht (0-6 km, 128), Nieuwegein (7-9 km, 9), De Meern (1), Ijsselstein (1) |
| `/aanbod/amsterdam` | Amsterdam (1-7 km, 245), Diemen (6), Amstelveen (3), Ouderkerk a/d Amstel (1) |

### 2.4 Per-card fields (no extra requests needed)

| Field | Where it lives in the HTML |
|---|---|
| Object URL / ID | `<a class="stretched-link" href="/object/<slug>-<hash>/">` |
| Title | text of that anchor, e.g. `Appartement Rachmaninoffplantsoen 112` |
| Address | `<span>3533JZ Utrecht - 1Km.</span>` |
| Availability | after `<i class="fal fa-calendar ...">`: `Direct beschikbaar` or `Beschikbaar vanaf 01-12-2026` |
| Price | `EUR 1.680,- /mnd` |
| Surface | `68 m<sup>2</sup>` |
| Bedrooms | `2  slaapkamers` |
| Image | `src='//d.static.nbo.nl/media/.../768x510/thumb.jpg'` (prefix `https:`) |
| Publish age | `<span title="Sinds 0.81634259259259 dagen online">Nieuw</span>` |

### 2.5 Publication timestamp

The `Sinds X dagen online` badge gives `published_at = now - X * 86400`.
It is only present on listings published in the last ~7 days, which makes it a
clean "is this new" signal. Store it so the notification can show freshness.

### 2.6 Other verified details

- **Dutch prices use a dot as thousands separator**: `EUR 1.680,-` is 1680 euros.
  `float("1.680")` -> `1.68`, which would make *every* listing look like it costs
  under EUR 800. Strip `.` and `,` before converting.
- **Out-of-range pages return HTTP 302 back to page 1**, not 404. Detect
  "page contains no cards" and stop paginating.
- `robots.txt` is `User-agent: * / Disallow:` - crawling is allowed.
- No public JSON API exists. `map.js` and `main.js` contain no object-list endpoint.
- `sitemap.xml` redirects to `/login`.

### 2.7 Price distribution (full scan, all pages, both feeds)

| | Total | Min | p25 | Median | p75 | Max |
|---|---|---|---|---|---|---|
| Utrecht | 139 | EUR 944 | EUR 1.445 | EUR 1.667 | EUR 1.813 | EUR 2.892 |
| Amsterdam | 267 | EUR 960 | EUR 1.540 | EUR 1.877 | EUR 2.222 | EUR 3.704 |

Match counts under various caps:

| Cap | Utrecht | Amsterdam | Total |
|---|---|---|---|
| EUR 1.000 | 4 | 1 | 5 |
| EUR 1.100 | 10 | 4 | 14 |
| EUR 1.200 | 18 | 13 | 31 |
| EUR 1.250 | 24 | 23 | 47 |
| EUR 1.300 | 27 | 29 | **56** <- chosen |
| EUR 1.400 | 34 | 50 | 84 |
| EUR 1.500 | 37 | 57 | 94 |

---

## 3. Config - `~/huurtracker/config.json` (chmod 600)

```json
{
  "bot_token": "123456:ABC...",
  "chat_id": 987654321,
  "gemeenten": ["utrecht", "amsterdam", "rotterdam"],
  "price_min": 800,
  "price_max": 1300,
  "only_direct_available": false,
  "interval_minutes": 15,
  "quiet_hours": { "enabled": true, "start": "18:00", "end": "07:00" },
  "quiet_mute": false,
  "pages": 3
}
```

---

## 4. Telegram commands

Every command persists to `config.json` and **takes effect within ~30 s** -
no Termux restart needed. The scheduler re-reads the config every tick.

| Command | Effect |
|---|---|
| `/status` | last check - next check - interval - live match count - off-hours window |
| `/interval 30` - `/interval 2h` | set base interval (1-1440 min), live |
| `/interval` | show current interval |
| `/interval off` | pause scraping (notifications stop too) |
| `/quiet` | show the off-hours window (default 18:00-07:00) |
| `/quiet 22:00-06:00` | set the off-hours window |
| `/quiet off` | check day and night |
| `/price 800-1500` | change the rent filter live |
| `/run` | force an immediate check |
| `/list` | last 10 homes found |
| `/pause` / `/resume` | stop / start everything |
| `/start` | welcome + status |

### 4.1 Notification format

```
[photo of the house]
Appartement Rachmaninoffplantsoen 112
3533JZ Utrecht
EUR 1.680/mnd - 80 m2 - 2 slaapkamers
Beschikbaar vanaf 01-12-2026
Geplaatst ~2 dagen geleden
[ Bekijk woning ]   <- inline button -> https://ikwilhuren.nu/object/...
```

Batch when several new homes appear in one cycle: one photo + a combined list
rather than N separate messages. Sleep ~1.2 s between sends to stay clear of
Telegram's per-chat rate limit.

---

## 5. Scheduler

```
loop, 10-second tick:
    cfg = load_config()                       # re-read every tick -> instant command effect
    if cfg.paused:                sleep; continue
    if in_quiet_window(cfg, now): sleep; continue   # off hours: no checks
    eff = effective_interval(cfg, now)
    if now >= last_run + eff:  run_once(cfg); last_run = now
    if now >= last_poll + 30s: handle_commands(cfg); last_poll = now
```

After the off-hours window ends the loop checks immediately and then returns to
the normal interval.

**Off hours**

- Window `18:00 -> 07:00` wraps midnight - handle explicitly:
  `in_quiet = start <= now < end` if `start < end`, else `now >= start or now < end`.
- Inside the window nothing is scanned at all: agencies publish no new homes
  after work hours.
- The overnight gap is excluded from the catch-up calculation, so the first
  morning check is a normal one rather than a 30-page sweep.
- Local time comes from the phone's clock (Termux inherits the Android system
  timezone) - no `tzdata` package needed.

---

## 6. New-listing detection

1. Scan pages 1-3 of all feeds per cycle (30 newest each).
2. Apply the price cap (and availability filter if enabled).
3. Diff the object IDs against `state.db`.
4. Unseen -> notify -> **then** mark as seen. A Telegram outage must never
   silently swallow a listing.
5. **Catch-up:** if the last successful run was more than one interval ago,
   scan `ceil(gap / interval)` pages (capped at 30), so a reboot or sleep gap
   hides nothing.
6. **First run seeds silently** - no flood of 56 notifications - then sends one
   summary: *"56 homes currently match EUR 800-EUR 1.300. I'll ping you on new ones."*
7. Store `published_at` from the site's badge so you can see how fresh a match is.

---

## 7. Files - `~/huurtracker/`

```
huurtracker.py   # scraper + telegram + scheduler + commands (stdlib only)
config.json      # chmod 600
token.secret     # optional, chmod 600: the bot token outside of config.json
state.db         # sqlite: seen(id, published_at, first_seen, notified) + details
run.sh           # boots the loop
log.txt
tests/           # offline test suite (mock site + mock telegram)
```

`state.db` schema:

```sql
CREATE TABLE seen (
  object_id    TEXT PRIMARY KEY,
  published_at REAL,
  first_seen   REAL,
  notified     INTEGER DEFAULT 0
);
```

---

## 8. Setup steps (only the user can do these)

1. Install **Termux** + **Termux:Boot** from **F-Droid** - *not* the Play Store
   (that build is deprecated; refuse the `0.122` update it pushes).
2. `pkg install python tmux`
3. Telegram -> **@BotFather** -> `/newbot` -> copy the token.
4. Message the new bot (press Start) - that is how it learns the chat ID.
5. `python3 huurtracker.py setup` -> paste the token -> it reads `getUpdates`
   and auto-detects the chat ID. The token can also live in `token.secret`
   (`python3 huurtracker.py setup --token-file token.secret`).
6. `python3 huurtracker.py run` -> seed + summary message.
7. `tmux new -d -s tracker ./run.sh` then `termux-wake-lock`.
8. Create `~/.termux/boot/start.sh` to autostart after reboot.
9. Android -> Apps -> Termux -> **Battery: Unrestricted**.

`~/.termux/boot/start.sh`:

```sh
#!/data/data/com.termux/files/usr/bin/sh
termux-wake-lock
tmux new-session -d -s tracker "$HOME/huurtracker/run.sh"
```

---

## 9. Request volume

2 feeds x 3 pages = 6 requests per cycle.

| Mode | Cycles/hour | Requests/hour |
|---|---|---|
| Day (15 min) | 4 | 24 |
| Night (60 min) | 1 | 6 |

Approx. **600 requests/day**, with a 0.3 s courtesy delay between requests.

---

## 10. Known weak spot

If the phone is off, or Android kills Termux, the tracker stops **silently**.

Cheapest fix with no extra service: a **daily heartbeat** - one Telegram message
each morning ("Tracker alive, 96 checks, 2 new matches"). It is a counter in
`state.db` plus one line in the loop. Include it unless the user opts out.

---

## 11. Alternatives considered and rejected

| Option | Why not |
|---|---|
| **GitHub Actions** | Every job bills as a full minute (rounded up) -> a 15-min cron = 2,880 jobs/mo vs. a 2,000 min free tier on private repos. `schedule:` is best-effort, not real-time ("every 5-15 min, sometimes"), and workflows auto-disable after 60 days of repo inactivity. Jitter is the wrong property for a tracker where homes vanish fast. |
| **Cloudflare Worker + Cron + KV** | Technically the best cloud option (free, no quota math, no auto-disable). Rejected only because the user chose "phone only, simplest". |
| **GitHub Actions as watchdog for the phone** | A nice upgrade, but it needs a shared heartbeat store (Upstash Redis) and a second account. Rejected for simplicity. |
| **ntfy / Pushover / Web Push** | Telegram chosen by the user; it handles photos + inline buttons well. |

---

## 12. Build checklist

- [x] `huurtracker.py` - card parser (incl. the Dutch price-format fix)
- [x] `huurtracker.py` - feed fetcher with pagination + stop-on-empty
- [x] `huurtracker.py` - SQLite state store, seed mode, catch-up page count
- [x] `huurtracker.py` - Telegram sender (photo + caption + inline button), batching, retry
- [x] `huurtracker.py` - command handler + live config reload
- [x] `huurtracker.py` - scheduler with quiet hours
- [x] `huurtracker.py setup` - token prompt, `getUpdates` chat-ID discovery
- [x] `huurtracker.py --selftest` - validate the parser against the live site
- [x] `run.sh` - the loop
- [x] `~/.termux/boot/start.sh` - autostart
- [x] `tests/` - offline test suite (mock site + mock telegram)

### 12.1 Deviations from the plan

| Plan | Implementation | Why |
|---|---|---|
| `seen(id, published_at, first_seen, notified)` | the same four columns plus title/price/url/postcode/city/surface/bedrooms/available/image and a `matched` flag | `/list` and `/status` need the details of a home, the plan only kept the id |
| every listing is stored with all its details | only the *matching* homes keep their details, the others keep the id alone (~120 vs ~530 bytes) and are pruned after `keep_days` (default 30) | the site publishes ~8 homes a day, the id is all the dedup needs, and a home that fell out of the newest-30 window is never scanned again |
| seed = pages 1-3 | seed = every page of both feeds (41 requests, one time) | the summary has to report the real number of matching homes (56), not only the newest 30 |
| catch-up = `ceil(gap / interval)` pages | `ceil(gap / interval) x pages` pages, capped at 30 | one cycle scans `pages` pages, so one missed cycle means `pages` missed pages |
| token in `config.json` | token in `config.json` **or** in `token.secret` | keeps the secret out of the file that is edited by the commands |
| - | `/mutenight on\|off` command | the planned `quiet_mute` flag had no way to be changed at runtime |
| - | daily heartbeat, `/status`, `/list` counters in `state.db` | plan section 10, implemented as described |
