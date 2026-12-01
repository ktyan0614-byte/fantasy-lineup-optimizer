"""流程:預約 add/drop 與 IL watch 的狀態機、防 waiver claim、熔斷、中斷恢復、PAUSE。"""
import unittest

from lineupbot.flows import il_watch, reserve
from lineupbot.flows import round as rnd
from tests.helpers import ScenarioCase, outcomes


class Reserve(ScenarioCase):
    def test_waits_during_waiver_and_never_submits(self):
        ad, st = self.load("waiver_clears")
        res = rnd.run(st, ad, True)
        self.assertEqual(outcomes(res, "reserve"), ["wait"])
        self.assertFalse(any(c.startswith("add_drop") for c in ad.calls))

    def test_executes_after_waiver_clears(self):
        ad, st = self.load("waiver_clears")
        ad.advance(30)
        res = rnd.run(st, ad, True)
        self.assertEqual(outcomes(res, "reserve"), ["done"])
        self.assertIsNotNone(ad.roster().by_id("f01"))
        self.assertIsNone(ad.roster().by_id("p13"))
        # 冪等:下一輪不再處理
        self.assertEqual(outcomes(rnd.run(st, ad, True), "reserve"), [])

    def test_claimed_by_other_team_fails_once(self):
        ad, st = self.load("waiver_claimed")
        ad.advance(30)
        res = rnd.run(st, ad, True)
        self.assertEqual(outcomes(res, "reserve"), ["failed"])
        self.assertEqual(res["code"], 1)
        self.assertEqual(rnd.run(st, ad, True)["code"], 0)

    def test_second_guard_blocks_claim_form(self):
        ad, st = self.load("fake_fa")
        res = rnd.run(st, ad, True)
        self.assertEqual(outcomes(res, "reserve"), ["failed"])
        self.assertFalse(any(c.startswith("add_drop") for c in ad.calls))

    def test_dry_run_changes_nothing(self):
        ad, st = self.load("breaker")
        before = st.read_json("reservations.json", [])
        rnd.run(st, ad, False)
        self.assertEqual(st.read_json("reservations.json", []), before)
        self.assertEqual(ad.calls, [])

    def test_circuit_breaker(self):
        ad, st = self.load("breaker")
        res = rnd.run(st, ad, True)
        self.assertEqual(outcomes(res, "reserve"), ["done", "done", "blocked"])
        self.assertEqual(res["code"], 1)
        self.assertEqual(len(st.recent_drops(ad.now())), 2)
        res2 = rnd.run(st, ad, True)                       # 同一原因不重複通知
        self.assertEqual(outcomes(res2, "reserve"), ["blocked"])
        self.assertEqual(res2["code"], 0)

    def test_crash_after_submit_is_recovered_without_resubmitting(self):
        ad, st = self.load("crash_recovery")
        res = rnd.run(st, ad, True)
        self.assertEqual(outcomes(res, "reserve"), ["error"])
        self.assertEqual(reserve.load(st)[0]["status"], "submitting")
        res2 = rnd.run(st, ad, True)
        self.assertEqual(outcomes(res2, "reserve"), ["done"])
        self.assertEqual(sum(c.startswith("add_drop") for c in ad.calls), 1)   # 只送過一次


class Watch(ScenarioCase):
    def test_drop_then_activate(self):
        ad, st = self.load("il_return")
        res = rnd.run(st, ad, True)
        self.assertEqual(outcomes(res, "watch"), ["done"])
        r = ad.roster()
        self.assertIsNone(r.by_id("p13"))                  # 第一順位的預備人選被 drop
        self.assertNotIn(r.by_id("p14").slot, ("IL", "BN"))  # 主力排上先發
        self.assertEqual(r.validate(), [])

    def test_activation_failure_goes_to_review_and_drops_only_once(self):
        ad, st = self.load("il_return_fail")
        res = rnd.run(st, ad, True)
        self.assertEqual(outcomes(res, "watch"), ["review"])
        self.assertEqual(res["code"], 3)
        rnd.run(st, ad, True)
        self.assertEqual(sum(c.startswith("drop") for c in ad.calls), 1)

    def test_too_close_to_tipoff_does_not_drop(self):
        ad, st = self.load("il_return")
        ad.advance(297)                                    # 主力 300 分鐘後開賽 → 剩 3 分鐘
        res = rnd.run(st, ad, True)
        self.assertEqual(outcomes(res, "watch"), ["wait"])
        self.assertFalse(any(c.startswith("drop") for c in ad.calls))

    def test_tagged_star_waits(self):
        ad, st = self.load("il_return")
        ad._roster.by_id("p14").tag = "Q"                  # 有任何徽章都不動作
        self.assertEqual(outcomes(rnd.run(st, ad, True), "watch"), ["wait"])

    def test_dry_run_plans_without_dropping(self):
        ad, st = self.load("il_return")
        res = rnd.run(st, ad, False)
        self.assertEqual(outcomes(res, "watch"), ["plan"])
        self.assertEqual(ad.calls, [])


class Pause(ScenarioCase):
    def test_pause_blocks_real_round_but_not_dry_run(self):
        ad, st = self.load("waiver_clears")
        ad.advance(30)
        st.set_paused(True)
        res = rnd.run(st, ad, True)
        self.assertEqual(outcomes(res), ["skip"])
        self.assertEqual(ad.calls, [])
        self.assertIn("plan", outcomes(rnd.run(st, ad, False), "reserve"))


class OutStarter(ScenarioCase):
    def test_swapped_only_inside_one_hour_window(self):
        ad, st = self.load("out_starter")
        rnd.run(st, ad, True)
        self.assertEqual(ad.roster().by_id("p04").slot, "SF")
        ad.advance(40)
        rnd.run(st, ad, True)
        r = ad.roster()
        self.assertEqual(r.by_id("p04").slot, "BN")
        ad.advance(10)                                     # 下一輪不會換回來
        rnd.run(st, ad, True)
        self.assertEqual(ad.roster().by_id("p04").slot, "BN")


if __name__ == "__main__":
    unittest.main()
