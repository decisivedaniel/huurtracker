"""Runs the real scheduler loop in a subprocess against the mock servers."""

import json
import subprocess
import sys
import time
import unittest

from helpers import REPO_ROOT, MockSite, MockTelegram, TempHome, make_listing


class LoopTests(unittest.TestCase):
    def setUp(self):
        self.site = MockSite()
        self.telegram = MockTelegram()
        # the loop must not depend on the wall clock: never run this test off hours
        self.home = TempHome({"quiet_hours": {"enabled": False}})
        self.site.listings["utrecht"] = [
            make_listing("u-1", "Appartement Straat 1", "1.050"),
        ]
        self.site.listings["amsterdam"] = []

    def tearDown(self):
        self.telegram.stop()
        self.site.stop()
        self.home.cleanup()

    def test_the_loop_runs_checks_and_polls_for_commands(self):
        env = self.home.env(site=self.site.base_url, telegram=self.telegram.base_url)
        proc = subprocess.Popen(
            [sys.executable, "huurtracker.py", "run"], cwd=str(REPO_ROOT), env=env,
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
        )
        try:
            time.sleep(20)
        finally:
            proc.terminate()
            try:
                output = proc.communicate(timeout=15)[0]
            except subprocess.TimeoutExpired:
                proc.kill()
                output = proc.communicate()[0]

        self.assertIn("seeded", output.lower())
        self.assertIn("getUpdates", self.telegram.methods())
        self.assertIn("sendMessage", self.telegram.methods())
        self.assertTrue((self.home.path / "state.db").exists())
        self.assertTrue((self.home.path / "log.txt").exists())

        # the loop must not send the same listing twice
        photos = self.telegram.of("sendPhoto")
        self.assertEqual(len(photos), 0)

        # the config on disk is still valid json
        json.loads((self.home.path / "config.json").read_text(encoding="utf-8"))


class CliTests(unittest.TestCase):
    def test_check_mode_prints_matches(self):
        site = MockSite()
        home = TempHome()
        try:
            site.listings["utrecht"] = [
                make_listing("u-1", "Appartement Straat 1", "1.050"),
                make_listing("u-2", "Appartement Straat 2", "2.500"),
            ]
            site.listings["amsterdam"] = []
            env = home.env(site=site.base_url)
            result = subprocess.run(
                [sys.executable, "huurtracker.py", "check"], cwd=str(REPO_ROOT), env=env,
                capture_output=True, text=True, timeout=120,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn("2 listings", result.stdout)
            self.assertIn("1 match", result.stdout)
            self.assertIn("Appartement Straat 1", result.stdout)
            self.assertNotIn("Appartement Straat 2", result.stdout)
        finally:
            site.stop()
            home.cleanup()

    def test_status_mode_runs(self):
        home = TempHome()
        try:
            env = home.env()
            result = subprocess.run(
                [sys.executable, "huurtracker.py", "status"], cwd=str(REPO_ROOT), env=env,
                capture_output=True, text=True, timeout=60,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn("Tracker status", result.stdout)
        finally:
            home.cleanup()


if __name__ == "__main__":
    unittest.main(verbosity=2)
