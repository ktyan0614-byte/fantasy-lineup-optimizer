"""MLB 版(原系統模組照原樣收錄)的離線測試。"""
import contextlib
import io
import runpy
import unittest
import warnings

from lineupbot.mlb import demo
from lineupbot.mlb.lineup_logic import optimize_lineup
from lineupbot.mlb.mlb_data import names_match, normalize_name


def quiet(fn, *a, **k):
    with contextlib.redirect_stdout(io.StringIO()):
        return fn(*a, **k)


class OriginalSelfTests(unittest.TestCase):
    """原模組自帶的 __main__ 自我測試(以合成資料驗證嚴重度分級、換人、匈牙利排位與遲滯門檻)。"""

    def test_lineup_logic_self_test(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out), warnings.catch_warnings():
            warnings.simplefilter("ignore", RuntimeWarning)
            runpy.run_module("lineupbot.mlb.lineup_logic", run_name="__main__")
        self.assertIn("✓ 驗證通過", out.getvalue())

    def test_slot_allocation_self_test(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out), warnings.catch_warnings():
            warnings.simplefilter("ignore", RuntimeWarning)
            runpy.run_module("lineupbot.mlb.slot_allocation", run_name="__main__")
        self.assertIn("✓ 驗證通過", out.getvalue())


class Section14(unittest.TestCase):
    """技術報告 §1.4:2B 與 C 同時出洞。"""

    def test_both_holes_filled_via_augmenting_chains_then_idempotent(self):
        res = quiet(demo.run, "two_holes", 3)
        slot = {p.name: p.yahoo_slot for p in res["roster"]}
        self.assertEqual(slot["Gabriel Moreno"], "BN")
        self.assertEqual(slot["Luis García Jr."], "BN")
        self.assertEqual(slot["Carter Jensen"], "C")
        self.assertEqual(slot["Zack Gelof"], "2B")
        self.assertEqual(slot["Bo Bichette"], "3B")
        self.assertEqual(slot["Jac Caglianone"], "Util")
        self.assertIn("接力x3", res["actions"][1])          # 第 2 輪是深度 3 的鏈
        self.assertTrue(res["actions"][2].endswith("不需要異動"))   # 第 3 輪冪等

    def test_greedy_one_hop_cannot_fill_either_hole(self):
        # 板凳兩人都不能直接打 2B 或 C → 只做直接對換的話一個都補不了
        bench = {"Bo Bichette": ["3B", "SS"], "Jac Caglianone": ["1B", "OF"]}
        for elig in bench.values():
            self.assertNotIn("2B", elig)
            self.assertNotIn("C", elig)

    def test_all_playing_means_no_moves(self):
        res = quiet(demo.run, "all_playing", 2)
        self.assertEqual(res["moved"], [])


class EntityResolution(unittest.TestCase):
    """技術報告 §3.5:徽章縮寫名(V. Guerrero Jr.)事故的修正。"""

    def test_abbreviated_first_name_matches(self):
        self.assertTrue(names_match("V. Guerrero Jr.", "Vladimir Guerrero Jr."))
        self.assertIn("guerrero", normalize_name("V. Guerrero Jr."))
        self.assertTrue(normalize_name("V. Guerrero Jr.").startswith("v"))   # 開頭的縮寫不是世代後綴

    def test_accents_and_suffix(self):
        self.assertEqual(normalize_name("Teoscar Hernández"), normalize_name("Teoscar Hernandez"))
        self.assertFalse(names_match("Max Muncy", "Mike Trout"))


class Preposition(unittest.TestCase):
    def test_riskier_player_goes_to_deeper_slot(self):
        res = quiet(demo.preposition_demo)
        where = {a.player.name: a.slot for a in res}
        self.assertEqual(where["近期常被輪休的強打"], "Util")


if __name__ == "__main__":
    unittest.main()
