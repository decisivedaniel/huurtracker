# Huurtracker

Tracks new rental homes on **ikwilhuren.nu** (Utrecht + Amsterdam area) and pushes
them to a Telegram bot within ~15 minutes of a listing going live.

- Python **standard library only** - nothing to `pip install`, nothing to break when
  Termux updates its packages.
- Runs on **Termux** (Android) in a `tmux` session, restarts after a reboot.
- Every setting is **live adjustable from Telegram**, no restart needed.

The full design is in [rental-tracker-plan.md](rental-tracker-plan.md).

```
huurtracker.py      scraper + telegram + scheduler + commands (stdlib only)
run.sh              boots the loop (and restarts it if it dies)
config.json         settings + telegram credentials (chmod 600, never commit)
token.secret        optional: the bot token in its own file (chmod 600)
state.db            sqlite: every listing that was ever seen
log.txt             rotating log
tests/              offline test suite + mock listing site and mock telegram
```

## Setup on the phone (Termux)

1. Install **Termux** + **Termux:Boot** from **F-Droid** - not the Play Store
   (that build is deprecated; refuse the `0.122` update it pushes).
2. `pkg install python tmux`
3. Telegram -> **@BotFather** -> `/newbot` -> copy the token.
4. Message the new bot (press Start) - that is how it learns your chat id.
5. Copy this project to `~/huurtracker` and run:

   ```sh
   cd ~/huurtracker
   python3 huurtracker.py setup          # paste the token, it finds the chat id
   ```

   The token can also live in its own file instead of `config.json`:

   ```sh
   printf '%s' '123456:ABC-DEF...' > token.secret && chmod 600 token.secret
   python3 huurtracker.py setup --token-file token.secret
   ```

6. `python3 huurtracker.py run` - seeds the database and sends you a summary
   ("56 homes currently match EUR 800-EUR 1.300. I'll ping you on new ones.").
7. `tmux new -d -s tracker ./run.sh` then `termux-wake-lock`.
8. Autostart after a reboot:

   ```sh
   mkdir -p ~/.termux/boot
   cp termux-boot-start.sh ~/.termux/boot/start.sh
   chmod +x ~/.termux/boot/start.sh
   ```

9. Android -> Apps -> Termux -> **Battery: Unrestricted**.

## Commands

Every command is persisted to `config.json` and takes effect within ~30 seconds -
the scheduler re-reads the config on every tick.

| Command | Effect |
|---|---|
| `/status` | last check - next check - interval - match count - off-hours window |
| `/interval` | show the current interval |
| `/interval 30` - `/interval 2h` | set the base interval (1-1440 min), live |
| `/interval off` | stop scraping (and the alerts with it) |
| `/quiet` | show the off-hours window (default 18:00-07:00) |
| `/quiet 22:00-06:00` | set the off-hours window |
| `/quiet off` | check day and night |
| `/price 800-1500` | change the rent filter, live |
| `/price off` | no rent filter |
| `/mutenight on\|off` | silence the alerts at night (default: they still fire) |
| `/run` | force an immediate check |
| `/list` | the last 10 homes that matched |
| `/pause` / `/resume` | stop / start everything |
| `/start` - `/help` | welcome and command list |

A notification looks like this:

```
[photo of the house]
Appartement Rachmaninoffplantsoen 112
3533JZ Utrecht
EUR 1.680/mnd - 80 m2 - 2 slaapkamers
Beschikbaar vanaf 01-12-2026
Geplaatst ~2 dagen geleden
[ Bekijk woning ]        <- inline button to the listing
```

When several homes appear in one cycle they are combined into a single photo
message with one button per home.

## How it works

```
loop, 10-second tick:
    cfg = load_config()                     # re-read every tick -> instant command effect
    if cfg.paused or cfg.scrape_off:        sleep; continue
    if in_quiet_window(cfg, now):           sleep; continue   # off hours: no checks
    eff = effective_interval(cfg, now)
    if now >= last_run + eff:               run_once(cfg); last_run = now
    if now >= last_poll + 30s:               handle_commands(cfg); last_poll = now
```

- **Feeds:** `ikwilhuren.nu/aanbod/utrecht`, `/aanbod/amsterdam` and
  `/aanbod/rotterdam` (a 10 km radius each). The bare gemeente url is already
  sorted newest-first - the `sort` parameter changes the order and must not be used.
- **Scan:** 3 pages per feed per cycle (30 newest), 9 requests per cycle.
- **Catch-up:** after a reboot or sleep gap the scan grows to
  `missed_cycles x pages` (capped at configurable 5 pages per feed), so nothing is missed.
- **First run** seeds the database silently and sends one summary instead of 56
  notifications.
- **Delivery is the commit:** a listing is only marked as seen *after* Telegram
  accepted it. A Telegram outage means the listing is retried on the next cycle,
  never silently swallowed.
- **Off hours** (18:00 -> 07:00 by default) skip *all* scanning, because the
  agencies publish no new homes then. After 07:00 the tracker resumes with a
  normal check; the overnight gap does not trigger a huge catch-up scan.

Request volume: ~36 requests/hour while checking, roughly 470 a day.

### How much data is stored

The site publishes roughly **8 new homes a day**, so the database is not a problem -
but it does not need to keep everything either:

| Row | Content | Size | Kept |
|---|---|---|---|
| matching home | id, title, price, url, address, photo, availability | ~530 bytes | forever (this is the history behind `/list`) |
| non-matching home | id + timestamps only | ~120 bytes | `keep_days` (default 30) |

Only the id is needed to recognise a home that was already seen, so the details of
the non-matching homes are not stored at all. Their rows are dropped once a day
after `keep_days` - by then the home has fallen out of the newest-30 window and
would never be scanned again.

That keeps `state.db` at roughly **60-130 KB** instead of growing without bound.
Set `"keep_days": 0` in `config.json` to keep the id rows forever.

## Tests

The test suite is offline: it runs against a mock listing site and a mock
Telegram API, so it never touches the real ones.

```sh
sh tests/run_tests.sh          # unit + integration tests, then the live check
python3 -m unittest discover -s tests -t tests -v
python3 huurtracker.py --selftest   # validate the parser against the live site
```

| File | What it covers |
|---|---|
| `tests/test_parser.py` | price parsing (Dutch `1.680`), card parsing, filters, quiet hours |
| `tests/test_tracker.py` | state store, config handling, every telegram command, setup |
| `tests/test_e2e.py` | seeding, new-listing detection, price filter, telegram outage, muting |
| `tests/test_loop.py` | the real `huurtracker.py run` loop and the cli modes |

## Troubleshooting

| Symptom | Fix |
|---|---|
| No notifications | `/status` - check the state, the interval and the rent filter |
| Nothing is checked at night | intended: the off-hours window (18:00-07:00) skips all scans |
| The tracker stopped after a reboot | install Termux:Boot and `~/.termux/boot/start.sh` |
| Telegram says "bot is blocked" | unblock the bot, the tracker retries on the next cycle |
| The price filter looks wrong | Dutch prices use a dot: `EUR 1.680,-` is 1680 euros |
