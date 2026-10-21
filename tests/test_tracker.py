"""Tests for the state store, the config handling and the telegram commands."""

import json
import os
import time
import unittest

from helpers import MockTelegram, TempHome, import_tracker, make_listing


class StoreTests(unittest.TestCase):
    def setUp(self):
        self.home = TempHome()
        self.tracker = import_tracker(self.home)
        self.store = self.tracker.Store()

    def tearDown(self):
        self.store.close()
        self.home.cleanup()

    def test_upsert_and_count(self):
        item = make_listing("u-1", "Appartement Straat 1", "1.050")
        item["price"] = 1050.0
        item["published_at"] = time.time()
        self.store.upsert(item, notified=1, matched=1)
        self.assertEqual(self.store.count_matched(800, 1300), 1)
        self.assertEqual(self.store.count_matched(800, 1000), 0)
        self.assertEqual(len(self.store.known_ids()), 1)

    def test_upsert_does_not_reset_first_seen(self):
        item = make_listing("u-1", "Appartement Straat 1", "1.050")
        item["price"] = 1050.0
        item["first_seen"] = 1000.0
        self.store.upsert(item, notified=0, matched=1)
        item2 = dict(item, price=900.0)
        self.store.upsert(item2, notified=1, matched=1)
        row = self.store.conn.execute("SELECT * FROM seen WHERE object_id = 'u-1'").fetchone()
        self.assertEqual(row["first_seen"], 1000.0)
        self.assertEqual(row["notified"], 1)
        self.assertEqual(row["price"], 900.0)

    def test_meta(self):
        self.assertEqual(self.store.meta_int("checks"), 0)
        self.store.bump("checks")
        self.store.bump("checks", 4)
        self.assertEqual(self.store.meta_int("checks"), 5)
        self.store.meta_set("checks", "9")
        self.assertEqual(self.store.meta_int("checks"), 9)

    def test_recent_matches(self):
        for i in range(12):
            item = make_listing(f"u-{i}", f"Appartement {i}", "1.050")
            item["price"] = 1050.0
            item["first_seen"] = time.time() - i
            self.store.upsert(item, notified=1, matched=1)
        rows = self.store.recent_matches(10)
        self.assertEqual(len(rows), 10)

    def test_id_only_rows_keep_no_details(self):
        item = make_listing("u-1", "Appartement Straat 1", "1.050")
        item["price"] = 1050.0
        self.store.upsert(item, notified=0, matched=0, details=False)
        row = self.store.conn.execute("SELECT * FROM seen WHERE object_id = 'u-1'").fetchone()
        self.assertIsNotNone(row["object_id"])
        self.assertIsNone(row["title"])
        self.assertIsNone(row["url"])
        self.assertIsNone(row["image"])
        self.assertIsNone(row["price"])
        # the id is enough for the dedup
        self.assertIn("u-1", self.store.known_ids())

    def test_details_are_filled_in_later(self):
        item = make_listing("u-1", "Appartement Straat 1", "1.050")
        item["price"] = 1050.0
        self.store.upsert(item, notified=0, matched=0, details=False)
        self.store.upsert(item, notified=1, matched=1)
        row = self.store.conn.execute("SELECT * FROM seen WHERE object_id = 'u-1'").fetchone()
        self.assertEqual(row["title"], "Appartement Straat 1")
        self.assertEqual(row["price"], 1050.0)
        self.assertEqual(row["notified"], 1)

    def test_prune_drops_old_id_only_rows_but_keeps_the_matches(self):
        old = time.time() - 60 * 86400
        keep = make_listing("u-old", "Appartement Oud", "1.050")
        keep["price"] = 1050.0
        keep["first_seen"] = old
        self.store.upsert(keep, notified=0, matched=0, details=False)
        match = make_listing("u-match", "Appartement Match", "1.050")
        match["price"] = 1050.0
        match["first_seen"] = old
        self.store.upsert(match, notified=1, matched=1)
        fresh = make_listing("u-fresh", "Appartement Nieuw", "1.050")
        fresh["price"] = 1050.0
        fresh["first_seen"] = time.time()
        self.store.upsert(fresh, notified=0, matched=0, details=False)

        removed = self.store.prune(30)
        self.assertEqual(removed, 1)
        self.assertNotIn("u-old", self.store.known_ids())
        self.assertIn("u-match", self.store.known_ids())
        self.assertIn("u-fresh", self.store.known_ids())

    def test_prune_can_be_switched_off(self):
        item = make_listing("u-1", "Appartement Straat 1", "1.050")
        item["price"] = 1050.0
        item["first_seen"] = time.time() - 400 * 86400
        self.store.upsert(item, notified=0, matched=0, details=False)
        self.assertEqual(self.store.prune(0), 0)
        self.assertIn("u-1", self.store.known_ids())


class ConfigTests(unittest.TestCase):
    def setUp(self):
        self.home = TempHome()
        self.tracker = import_tracker(self.home)

    def tearDown(self):
        self.home.cleanup()

    def test_defaults_for_missing_keys(self):
        (self.home.path / "config.json").write_text(json.dumps({"bot_token": "x"}), encoding="utf-8")
        cfg = self.tracker.load_config()
        self.assertEqual(cfg["interval_minutes"], 15)
        self.assertEqual(cfg["quiet_hours"]["interval_minutes"], 60)
        self.assertEqual(cfg["gemeenten"], ["utrecht", "amsterdam"])

    def test_broken_config_falls_back(self):
        (self.home.path / "config.json").write_text("{not json", encoding="utf-8")
        cfg = self.tracker.load_config()
        self.assertEqual(cfg["interval_minutes"], 15)

    def test_save_is_private(self):
        cfg = self.tracker.load_config()
        cfg["bot_token"] = "secret"
        self.tracker.save_config(cfg)
        mode = oct(os.stat(self.home.path / "config.json").st_mode)[-3:]
        self.assertEqual(mode, "600")
        self.assertEqual(self.home.read_config()["bot_token"], "secret")


class CommandTests(unittest.TestCase):
    def setUp(self):
        self.home = TempHome()
        self.telegram = MockTelegram()
        self.tracker = import_tracker(self.home, telegram=self.telegram.base_url)
        self.store = self.tracker.Store()
        self.cfg = self.tracker.load_config()

    def tearDown(self):
        self.store.close()
        self.telegram.stop()
        self.home.cleanup()

    def command(self, text):
        reply, changed = self.tracker.handle_command(self.cfg, text, 42, self.store)
        if changed:
            self.tracker.save_config(self.cfg)
        return reply

    def test_status(self):
        reply = self.command("/status")
        self.assertIn("Tracker status", reply)
        self.assertIn("Interval now", reply)
        self.assertIn("Rent filter", reply)

    def test_start(self):
        self.assertIn("Huurtracker is running", self.command("/start"))

    def test_help(self):
        self.assertIn("/status", self.command("/help"))

    def test_interval(self):
        self.command("/interval 30")
        self.assertEqual(self.cfg["interval_minutes"], 30)
        self.command("/interval 2h")
        self.assertEqual(self.cfg["interval_minutes"], 120)
        self.command("/interval")
        self.assertIn("Interval", self.command("/interval"))

    def test_interval_limits(self):
        self.command("/interval 5000")
        self.assertEqual(self.cfg["interval_minutes"], 15)
        self.assertIn("Usage", self.command("/interval nope"))

    def test_interval_off_and_resume(self):
        self.command("/interval off")
        self.assertTrue(self.cfg["scrape_off"])
        self.command("/resume")
        self.assertFalse(self.cfg["scrape_off"])
        self.assertFalse(self.cfg["paused"])

    def test_pause_and_resume(self):
        self.command("/pause")
        self.assertTrue(self.cfg["paused"])
        self.command("/resume")
        self.assertFalse(self.cfg["paused"])

    def test_quiet(self):
        self.command("/quiet 22:00-06:00")
        self.assertEqual(self.cfg["quiet_hours"]["start"], "22:00")
        self.assertEqual(self.cfg["quiet_hours"]["end"], "06:00")
        self.assertTrue(self.cfg["quiet_hours"]["enabled"])
        self.command("/quiet off")
        self.assertFalse(self.cfg["quiet_hours"]["enabled"])
        self.assertIn("Quiet window", self.command("/quiet"))

    def test_quietinterval(self):
        self.command("/quietinterval 45")
        self.assertEqual(self.cfg["quiet_hours"]["interval_minutes"], 45)

    def test_price(self):
        self.command("/price 900-1400")
        self.assertEqual(self.cfg["price_min"], 900)
        self.assertEqual(self.cfg["price_max"], 1400)
        self.command("/price off")
        self.assertIsNone(self.cfg["price_min"])
        self.assertIsNone(self.cfg["price_max"])

    def test_mutenight(self):
        self.command("/mutenight on")
        self.assertTrue(self.cfg["quiet_mute"])
        self.command("/mutenight off")
        self.assertFalse(self.cfg["quiet_mute"])

    def test_list(self):
        self.assertIn("No homes", self.command("/list"))
        item = make_listing("u-1", "Appartement Straat 1", "1.050")
        item["price"] = 1050.0
        self.store.upsert(item, notified=1, matched=1)
        reply = self.command("/list")
        self.assertIn("Appartement Straat 1", reply)
        self.assertIn("1.050", reply)

    def test_unknown_command(self):
        self.assertIn("Unknown command", self.command("/bogus"))

    def test_plain_text_is_ignored(self):
        reply, _ = self.tracker.handle_command(self.cfg, "hello there", 42, self.store)
        self.assertIsNone(reply)

    def test_commands_are_persisted(self):
        self.command("/interval 45")
        self.command("/price 900-1400")
        saved = self.home.read_config()
        self.assertEqual(saved["interval_minutes"], 45)
        self.assertEqual(saved["price_min"], 900)
        self.assertEqual(saved["price_max"], 1400)

    def test_command_poll(self):
        self.telegram.updates.append({"update_id": 9, "message": {"message_id": 2, "text": "/status",
                                                                  "chat": {"id": 42}}})
        self.tracker.poll_commands(self.cfg, self.store)
        texts = [fields["text"] for method, fields in self.telegram.calls if method == "sendMessage"]
        self.assertTrue(any("Tracker status" in text for text in texts), texts)
        self.assertEqual(self.store.meta_int("tg_offset"), 10)


class TokenFileTests(unittest.TestCase):
    def setUp(self):
        self.home = TempHome(config={"bot_token": ""})

    def tearDown(self):
        self.home.cleanup()

    def test_token_is_read_from_the_token_file(self):
        (self.home.path / "token.secret").write_text("123:ABC\n", encoding="utf-8")
        tracker = import_tracker(self.home)
        self.assertEqual(tracker.load_config()["bot_token"], "123:ABC")

    def test_the_token_file_is_not_copied_into_the_config(self):
        (self.home.path / "token.secret").write_text("123:ABC", encoding="utf-8")
        tracker = import_tracker(self.home)
        cfg = tracker.load_config()
        cfg["interval_minutes"] = 42
        tracker.save_config(cfg)
        saved = self.home.read_config()
        self.assertEqual(saved["bot_token"], "")
        self.assertEqual(saved["interval_minutes"], 42)
        # and it still works after a reload
        self.assertEqual(tracker.load_config()["bot_token"], "123:ABC")

    def test_the_config_token_wins(self):
        (self.home.path / "token.secret").write_text("123:ABC", encoding="utf-8")
        home = TempHome(config={"bot_token": "999:XYZ"})
        try:
            tracker = import_tracker(home)
            self.assertEqual(tracker.load_config()["bot_token"], "999:XYZ")
        finally:
            home.cleanup()


class SetupTests(unittest.TestCase):
    def setUp(self):
        self.home = TempHome(config={"chat_id": None})
        self.telegram = MockTelegram()

    def tearDown(self):
        self.telegram.stop()
        self.home.cleanup()

    def test_setup_writes_the_config(self):
        os.environ["HUURTRACKER_HOME"] = str(self.home.path)
        os.environ["HUURTRACKER_TELEGRAM_API"] = self.telegram.base_url
        os.environ.pop("HUURTRACKER_SITE", None)
        import sys
        for name in list(sys.modules):
            if name == "huurtracker":
                del sys.modules[name]
        import huurtracker

        self.telegram.updates.append({"update_id": 5, "message": {"message_id": 1, "text": "/start",
                                                                  "chat": {"id": 987654321}}})
        code = huurtracker.main(["setup", "--token", "123:ABC"])
        self.assertEqual(code, 0)
        config = self.home.read_config()
        self.assertEqual(config["bot_token"], "123:ABC")
        self.assertEqual(config["chat_id"], 987654321)
        mode = oct(os.stat(self.home.path / "config.json").st_mode)[-3:]
        self.assertEqual(mode, "600")


if __name__ == "__main__":
    unittest.main(verbosity=2)
