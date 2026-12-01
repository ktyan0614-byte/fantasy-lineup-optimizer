import datetime as dt
import shutil
import tempfile
import unittest

from lineupbot import safety
from lineupbot.safety import Store

T0 = dt.datetime(2026, 1, 15, 20, 0, tzinfo=dt.timezone.utc)


class SafetyTest(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.d, True)
        self.s = Store(self.d)

    def test_breaker_is_a_rolling_24h_window(self):
        self.s.record_drop(T0, "t", "A", "1")
        self.s.record_drop(T0 + dt.timedelta(hours=1), "t", "B", "2")
        self.assertEqual(self.s.drop_quota_left(T0 + dt.timedelta(hours=2)), 0)
        self.assertEqual(self.s.drop_quota_left(T0 + dt.timedelta(hours=24, minutes=1)), 1)
        self.assertEqual(self.s.drop_quota_left(T0 + dt.timedelta(hours=25, minutes=1)), 2)

    def test_pause_file(self):
        self.assertFalse(self.s.paused())
        self.s.set_paused(True)
        self.assertTrue(self.s.paused())
        self.s.set_paused(False)
        self.assertFalse(self.s.paused())

    def test_events_are_capped(self):
        old = safety.EVENTS_MAX
        safety.EVENTS_MAX = 5
        try:
            for i in range(12):
                self.s.log("t", f"m{i}")
            ev = self.s.events()
            self.assertEqual(len(ev), 5)
            self.assertEqual(ev[0]["message"], "m11")
        finally:
            safety.EVENTS_MAX = old

    def test_atomic_write_leaves_no_tmp(self):
        self.s.write_json("x.json", {"a": 1})
        self.assertEqual(self.s.read_json("x.json", None), {"a": 1})
        import os
        self.assertFalse(os.path.exists(self.s.path("x.json.tmp")))


if __name__ == "__main__":
    unittest.main()
