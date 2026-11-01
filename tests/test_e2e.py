"""End to end tests: the mock site, the mock telegram and the real tracker code.

These cover the detection logic: seeding, new listings, the price filter, a
telegram outage and the quiet hours.
"""

import time
import unittest

from helpers import MockSite, MockTelegram, TempHome, import_tracker, make_listing


class DetectionTests(unittest.TestCase):
    def setUp(self):
        self.site = MockSite()
        self.telegram = MockTelegram()
        self.home = TempHome()
        self.tracker = import_tracker(self.home, site=self.site.base_url,
                                      telegram=self.telegram.base_url)
        self.store = self.tracker.Store()
        self.cfg = self.tracker.load_config()
        self.site.listings["utrecht"] = [
            make_listing("utrecht-1", "Appartement Straat 1", "1.050"),
            make_listing("utrecht-2", "Appartement Straat 2", "2.500"),
            make_listing("utrecht-3", "Appartement Straat 3", "980"),
        ]
        self.site.listings["amsterdam"] = [
            make_listing("ams-1", "Appartement Laan 1", "1.200", "1086VA", "Amsterdam", 3),
            make_listing("ams-2", "Appartement Laan 2", "1.500", "1086VA", "Amsterdam", 3),
        ]

    def tearDown(self):
        self.store.close()
        self.telegram.stop()
        self.site.stop()
        self.home.cleanup()

    def test_first_run_seeds_without_notifying(self):
        result = self.tracker.run_cycle(self.cfg, self.store)
        self.assertTrue(result["seeded"])
        self.assertEqual(result["scanned"], 5)
        self.assertEqual(result["matches"], 3)
        self.assertEqual(self.telegram.methods(), ["sendMessage"])
        self.assertIn("homes currently match", self.telegram.of("sendMessage")[0]["text"])
        rows = self.store.conn.execute("SELECT COUNT(*) FROM seen").fetchone()[0]
        self.assertEqual(rows, 5)
        self.assertEqual(self.store.meta_int("new_matches"), 0)

    def test_second_run_is_silent(self):
        self.tracker.run_cycle(self.cfg, self.store)
        self.telegram.calls.clear()
        result = self.tracker.run_cycle(self.cfg, self.store)
        self.assertEqual(result["new"], 0)
        self.assertEqual(result["sent"], 0)
        self.assertEqual(self.telegram.calls, [])

    def test_new_listing_is_notified(self):
        self.tracker.run_cycle(self.cfg, self.store)
        self.site.listings["utrecht"].insert(
            0, make_listing("utrecht-4", "Appartement Nieuwstraat 4", "1.100", days=0.1))
        self.telegram.calls.clear()
        result = self.tracker.run_cycle(self.cfg, self.store)
        self.assertEqual(result["new"], 1)
        self.assertEqual(result["sent"], 1)
        photos = self.telegram.of("sendPhoto")
        self.assertEqual(len(photos), 1)
        caption = photos[0]["caption"]
        self.assertIn("Appartement Nieuwstraat 4", caption)
        self.assertIn("1.100", caption)
        self.assertIn("3533JZ Utrecht", caption)
        self.assertIn("Geplaatst vandaag", caption)
        markup = photos[0]["reply_markup"]
        self.assertIn("/object/utrecht-4/", markup)
        row = self.store.conn.execute(
            "SELECT * FROM seen WHERE object_id = 'utrecht-4'").fetchone()
        self.assertEqual(row["notified"], 1)
        self.assertEqual(row["matched"], 1)

    def test_listing_outside_the_price_filter_is_remembered_but_not_sent(self):
        self.tracker.run_cycle(self.cfg, self.store)
        self.site.listings["amsterdam"].insert(
            0, make_listing("ams-3", "Duur Appartement 3", "2.900", "1086VA", "Amsterdam", 3))
        self.telegram.calls.clear()
        result = self.tracker.run_cycle(self.cfg, self.store)
        self.assertEqual(result["new"], 0)
        self.assertEqual(self.telegram.calls, [])
        row = self.store.conn.execute("SELECT * FROM seen WHERE object_id = 'ams-3'").fetchone()
        self.assertIsNotNone(row)
        self.assertEqual(row["notified"], 0)
        self.assertEqual(row["matched"], 0)

    def test_telegram_outage_does_not_swallow_a_listing(self):
        self.tracker.run_cycle(self.cfg, self.store)
        self.site.listings["amsterdam"].insert(
            0, make_listing("ams-4", "Appartement Laan 4", "1.050", "1086VA", "Amsterdam", 3))

        broken = lambda *a, **k: (_ for _ in ()).throw(RuntimeError("telegram is down"))
        originals = (self.tracker.tg_send_photo, self.tracker.tg_send_photo_file,
                     self.tracker.tg_send_text)
        self.tracker.tg_send_photo = broken
        self.tracker.tg_send_photo_file = broken
        self.tracker.tg_send_text = broken
        try:
            result = self.tracker.run_cycle(self.cfg, self.store)
        finally:
            (self.tracker.tg_send_photo, self.tracker.tg_send_photo_file,
             self.tracker.tg_send_text) = originals
        self.assertEqual(result["sent"], 0)
        row = self.store.conn.execute("SELECT * FROM seen WHERE object_id = 'ams-4'").fetchone()
        self.assertTrue(row is None or row["notified"] == 0)

        # telegram is back: the listing is delivered now
        self.telegram.calls.clear()
        result = self.tracker.run_cycle(self.cfg, self.store)
        self.assertEqual(result["sent"], 1)
        self.assertEqual(self.telegram.of("sendPhoto")[0]["caption"].count("Appartement Laan 4"), 1)

    def test_quiet_mute_silences_the_alerts(self):
        self.tracker.run_cycle(self.cfg, self.store)
        self.site.listings["utrecht"].insert(
            0, make_listing("utrecht-5", "Appartement Nachtstraat 5", "1.050"))
        self.cfg["quiet_mute"] = True
        original = self.tracker.in_quiet_window
        self.tracker.in_quiet_window = lambda quiet, ts=None: True
        self.telegram.calls.clear()
        try:
            result = self.tracker.run_cycle(self.cfg, self.store)
        finally:
            self.tracker.in_quiet_window = original
        self.assertEqual(result["sent"], 0)
        self.assertEqual(self.telegram.calls, [])

    def test_catchup_scans_more_pages_after_a_gap(self):
        self.tracker.run_cycle(self.cfg, self.store)
        self.cfg["quiet_hours"]["enabled"] = False
        self.store.meta_set("last_success", time.time() - 3 * 15 * 60 - 60)
        pages = self.tracker.decide_pages(self.cfg, self.store, time.time())
        self.assertGreater(pages, self.cfg["pages"])
        self.store.meta_set("last_success", time.time() - 60)
        pages = self.tracker.decide_pages(self.cfg, self.store, time.time())
        self.assertEqual(pages, self.cfg["pages"])

    def test_pagination_stops_on_an_empty_page(self):
        self.site.listings["utrecht"] = [
            make_listing(f"u-{i}", f"Appartement {i}", "1.050") for i in range(25)
        ]
        listings = self.tracker.scan_feed("utrecht", 5, time.time())
        self.assertEqual(len(listings), 25)

    def test_only_the_matching_homes_keep_their_details(self):
        self.tracker.run_cycle(self.cfg, self.store)
        matched = self.store.conn.execute(
            "SELECT COUNT(*) FROM seen WHERE title IS NOT NULL").fetchone()[0]
        total = self.store.conn.execute("SELECT COUNT(*) FROM seen").fetchone()[0]
        self.assertEqual(matched, 3)
        self.assertEqual(total, 5)
        # /list still works, it only needs the matching rows
        rows = self.store.recent_matches(10)
        self.assertEqual(len(rows), 3)

    def test_old_rows_are_pruned(self):
        self.tracker.run_cycle(self.cfg, self.store)
        self.store.meta_set("last_prune_date", "")
        self.cfg["keep_days"] = 30
        # pretend everything was seen long ago
        self.store.conn.execute("UPDATE seen SET first_seen = ?", (time.time() - 90 * 86400,))
        self.store.conn.commit()
        self.tracker.prune_if_due(self.cfg, self.store, time.time())
        left = self.store.conn.execute("SELECT COUNT(*) FROM seen").fetchone()[0]
        matched = self.store.conn.execute("SELECT COUNT(*) FROM seen WHERE matched = 1").fetchone()[0]
        self.assertEqual(left, matched)
        self.assertEqual(matched, 3)


if __name__ == "__main__":
    unittest.main(verbosity=2)
