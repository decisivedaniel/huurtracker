"""Offline tests for the parser, the price handling and the scheduler helpers.

No network needed: the card markup comes from the fixture in helpers.py.
"""

import time
import unittest
from datetime import datetime, timedelta

from helpers import TempHome, import_tracker, make_listing, render_card


class ParserTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.home = TempHome()
        cls.tracker = import_tracker(cls.home)

    @classmethod
    def tearDownClass(cls):
        cls.home.cleanup()

    # -- prices ------------------------------------------------------------
    def test_dutch_thousands_separator(self):
        # 'EUR 1.680,-' is 1680 euros, float('1.680') would be 1.68
        self.assertEqual(self.tracker.parse_price("EUR 1.680,-"), 1680.0)
        self.assertEqual(self.tracker.parse_price("€ 3.704,- /mnd"), 3704.0)
        self.assertEqual(self.tracker.parse_price("€ 987,- /mnd"), 987.0)
        self.assertEqual(self.tracker.parse_price("1.250"), 1250.0)

    def test_price_with_decimals(self):
        self.assertEqual(self.tracker.parse_price("1.680,50"), 1680.5)
        self.assertEqual(self.tracker.parse_price("1680,50"), 1680.5)

    def test_price_without_numbers(self):
        self.assertIsNone(self.tracker.parse_price("op aanvraag"))
        self.assertIsNone(self.tracker.parse_price(""))

    def test_price_formatting(self):
        self.assertEqual(self.tracker.fmt_price(1680), "1.680")
        self.assertEqual(self.tracker.fmt_price(987), "987")

    # -- cards -------------------------------------------------------------
    def test_card_parsing(self):
        html = render_card(make_listing("utrecht-1", "Appartement Straat 1", "1.680",
                                        days=0.85, available="Beschikbaar vanaf 01-12-2026"))
        cards = self.tracker.parse_cards(html, time.time())
        self.assertEqual(len(cards), 1)
        card = cards[0]
        self.assertEqual(card["object_id"], "utrecht-1")
        self.assertEqual(card["url"], "https://ikwilhuren.nu/object/utrecht-1/")
        self.assertEqual(card["title"], "Appartement Straat 1")
        self.assertEqual(card["price"], 1680.0)
        self.assertEqual(card["postcode"], "3533JZ")
        self.assertEqual(card["city"], "Utrecht")
        self.assertEqual(card["surface"], 70.0)
        self.assertEqual(card["bedrooms"], 2)
        self.assertEqual(card["available"], "Beschikbaar vanaf 01-12-2026")
        self.assertFalse(card["available_direct"])
        self.assertTrue(card["image"].startswith("https://ikwilhuren.nu/media/"))

    def test_direct_available(self):
        html = render_card(make_listing("u-2", "Appartement Straat 2", "900",
                                        available="Direct beschikbaar"))
        card = self.tracker.parse_cards(html, time.time())[0]
        self.assertTrue(card["available_direct"])
        self.assertEqual(card["price"], 900.0)

    def test_published_at(self):
        now = time.time()
        html = render_card(make_listing("u-3", "Appartement Straat 3", "900", days=2.0))
        card = self.tracker.parse_cards(html, now)[0]
        self.assertAlmostEqual(card["published_at"], now - 2 * 86400, delta=1)

    def test_page_without_cards(self):
        self.assertEqual(self.tracker.parse_cards("<html><body></body></html>", time.time()), [])

    # -- filters -----------------------------------------------------------
    def test_price_filter_is_strict(self):
        cfg = {"price_min": 800, "price_max": 1300}
        self.assertTrue(self.tracker.matches_filter(cfg, {"price": 800.01}))
        self.assertFalse(self.tracker.matches_filter(cfg, {"price": 800.0}))
        self.assertFalse(self.tracker.matches_filter(cfg, {"price": 1300.0}))
        self.assertTrue(self.tracker.matches_filter(cfg, {"price": 1299.99}))
        self.assertFalse(self.tracker.matches_filter(cfg, {"price": None}))

    def test_direct_only_filter(self):
        cfg = {"price_min": 800, "price_max": 1300, "only_direct_available": True}
        self.assertTrue(self.tracker.matches_filter(cfg, {"price": 1000, "available_direct": True}))
        self.assertFalse(self.tracker.matches_filter(cfg, {"price": 1000, "available_direct": False}))

    # -- quiet hours -------------------------------------------------------
    def _at(self, hour, minute):
        now = time.time()
        return datetime.fromtimestamp(now).replace(
            hour=hour, minute=minute, second=0, microsecond=0).timestamp()

    def test_quiet_window_wraps_midnight(self):
        window = {"enabled": True, "start": "23:00", "end": "07:00"}
        self.assertTrue(self.tracker.in_quiet_window(window, self._at(23, 30)))
        self.assertTrue(self.tracker.in_quiet_window(window, self._at(0, 30)))
        self.assertTrue(self.tracker.in_quiet_window(window, self._at(6, 59)))
        self.assertFalse(self.tracker.in_quiet_window(window, self._at(7, 0)))
        self.assertFalse(self.tracker.in_quiet_window(window, self._at(12, 0)))

    def test_quiet_window_without_wrap(self):
        window = {"enabled": True, "start": "01:00", "end": "05:00"}
        self.assertTrue(self.tracker.in_quiet_window(window, self._at(2, 0)))
        self.assertFalse(self.tracker.in_quiet_window(window, self._at(23, 0)))

    def test_quiet_window_disabled(self):
        window = {"enabled": False, "start": "23:00", "end": "07:00"}
        self.assertFalse(self.tracker.in_quiet_window(window, self._at(23, 30)))

    def test_off_hours_skip_scanning_completely(self):
        cfg = {"interval_minutes": 15,
               "quiet_hours": {"enabled": True, "start": "18:00", "end": "07:00"}}
        self.assertTrue(self.tracker.should_scan(cfg, self._at(12, 0)))
        self.assertFalse(self.tracker.should_scan(cfg, self._at(18, 0)))
        self.assertFalse(self.tracker.should_scan(cfg, self._at(23, 30)))
        self.assertFalse(self.tracker.should_scan(cfg, self._at(6, 59)))
        self.assertTrue(self.tracker.should_scan(cfg, self._at(7, 0)))
        self.assertEqual(self.tracker.effective_interval(cfg, self._at(23, 30)), 15)

    def test_off_hours_end_and_active_time(self):
        quiet = {"enabled": True, "start": "18:00", "end": "07:00"}
        cfg = {"quiet_hours": quiet}
        evening = self._at(17, 0)
        ends = datetime.fromtimestamp(self.tracker.quiet_window_end(quiet, evening + 3600))
        self.assertEqual(ends.hour, 7)
        self.assertEqual(ends.date(), datetime.fromtimestamp(evening).date() + timedelta(days=1))
        # 17:00 -> 07:00 next day: only the hour before 18:00 counts
        self.assertEqual(self.tracker.active_seconds(cfg, evening, evening + 14 * 3600), 3600)
        quiet["enabled"] = False
        self.assertEqual(self.tracker.active_seconds(cfg, evening, evening + 14 * 3600), 14 * 3600)

    # -- command parsing ---------------------------------------------------
    def test_parse_interval(self):
        self.assertEqual(self.tracker.parse_interval("30"), 30)
        self.assertEqual(self.tracker.parse_interval("2h"), 120)
        self.assertEqual(self.tracker.parse_interval("45m"), 45)
        self.assertEqual(self.tracker.parse_interval("1h30m"), 90)
        self.assertIsNone(self.tracker.parse_interval("soon"))

    def test_parse_price_range(self):
        self.assertEqual(self.tracker.parse_price_range("800-1500"), (800, 1500))
        self.assertEqual(self.tracker.parse_price_range("800 - 1500"), (800, 1500))
        self.assertEqual(self.tracker.parse_price_range("1500-800"), (800, 1500))
        self.assertEqual(self.tracker.parse_price_range("off"), (None, None))

    def test_parse_quiet_window(self):
        self.assertEqual(self.tracker.parse_quiet_window("22:00-06:00"), ("22:00", "06:00"))
        self.assertIsNone(self.tracker.parse_quiet_window("22:00"))

    def test_parse_hhmm(self):
        self.assertEqual(self.tracker.parse_hhmm("23:00"), 23 * 60)
        self.assertEqual(self.tracker.parse_hhmm("7:05"), 7 * 60 + 5)
        self.assertIsNone(self.tracker.parse_hhmm("25:00"))
        self.assertIsNone(self.tracker.parse_hhmm("nonsense"))


if __name__ == "__main__":
    unittest.main(verbosity=2)
