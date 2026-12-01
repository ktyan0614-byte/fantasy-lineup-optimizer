import datetime as dt
import shutil
import tempfile
import unittest

from lineupbot import scenarios
from lineupbot.safety import Store

T0 = dt.datetime(2026, 1, 15, 20, 0, tzinfo=dt.timezone.utc)


class ScenarioCase(unittest.TestCase):
    def load(self, name):
        self.dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.dir, True)
        self.ad = scenarios.build(name, self.dir)
        self.store = Store(self.dir)
        return self.ad, self.store


def outcomes(res, kind=None):
    return [c["outcome"] for c in res["cards"] if kind is None or c["kind"] == kind]
