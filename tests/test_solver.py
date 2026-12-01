"""求解器:被動補洞的規則、偏好順位的字典序性質(與暴力窮舉對照)。"""
import datetime as dt
import itertools
import random
import unittest

from lineupbot.model import BENCH, Player, Roster, plays
from lineupbot.solver.matching import passive_fill
from lineupbot.solver.preference import effective_order, preference_assign

T0 = dt.datetime(2026, 1, 15, 20, 0, tzinfo=dt.timezone.utc)
LATER = T0 + dt.timedelta(hours=3)


def P(pid, slot, elig, game=True, tag="", proj=20.0, locked=False):
    tip = (T0 - dt.timedelta(minutes=5)) if locked else (LATER if game else None)
    return Player(pid, f"P{pid}", "AAA", elig, slot, tag=tag, tipoff=tip, projection=proj)


class PassiveFill(unittest.TestCase):
    def test_direct_swap_for_no_game_starter(self):
        r = Roster([P("a", "C", ["C"], game=False), P("b", BENCH, ["C"])], slots=["C"], bench_size=1)
        passive_fill(r, T0)
        self.assertEqual((r.by_id("a").slot, r.by_id("b").slot), (BENCH, "C"))

    def test_healthy_starters_never_moved_without_a_hole(self):
        r = Roster([P("a", "C", ["C"], proj=1), P("b", BENCH, ["C"], proj=99)], slots=["C"], bench_size=1)
        self.assertEqual(passive_fill(r, T0), [])          # 只防守:板凳再強也不換健康的先發

    def test_augmenting_chain_through_a_healthy_starter(self):
        # 3B 型的洞:板凳只能打 OF,借 1B→3B、OF→1B 的鏈接進來
        r = Roster([P("hole", "X", ["X"], game=False), P("mid", "Y", ["X", "Y"]),
                    P("bn", BENCH, ["Y"])], slots=["X", "Y"], bench_size=1)
        moves = passive_fill(r, T0)
        self.assertEqual(len(moves), 1)
        self.assertEqual({p.id: p.slot for p in r.players}, {"hole": BENCH, "mid": "X", "bn": "Y"})

    def test_locked_players_untouched(self):
        r = Roster([P("a", "C", ["C"], game=False), P("b", BENCH, ["C"], locked=True)], slots=["C"], bench_size=1)
        self.assertEqual(passive_fill(r, T0), [])

    def test_out_tag_counts_as_hole_but_official_confirmed_overrides(self):
        a = P("a", "C", ["C"], tag="O")
        r = Roster([a, P("b", BENCH, ["C"])], slots=["C"], bench_size=1)
        a.official = "Confirmed"                            # 官方確認先發優先於徽章
        self.assertEqual(passive_fill(r, T0), [])
        a.official = None
        self.assertEqual(len(passive_fill(r, T0)), 1)


def brute_best(r: Roster, order, now):
    """暴力窮舉所有合法指派,回傳最大的 (上場人數, 順位權重和)。"""
    movers = [p for p in r.players if not p.is_locked(now)]
    cols = list(r.slots) + [BENCH] * r.bench_size
    eff = effective_order(r, now, order)
    n = len(eff)
    w = {pid: 2 ** (n - k) for k, pid in enumerate(eff)}
    best = None
    for perm in itertools.permutations(range(len(cols)), len(movers)):
        ok, cnt, tot = True, 0, 0
        for p, j in zip(movers, perm):
            s = cols[j]
            if s != BENCH:
                if not p.can_sit(s):
                    ok = False
                    break
                if plays(p):
                    cnt += 1
                    tot += w[p.id]
        if ok and (best is None or (cnt, tot) > best):
            best = (cnt, tot)
    return best, w


class PreferenceLexicographic(unittest.TestCase):
    def test_power_of_two_weights_are_lexicographic(self):
        # 2^(n-1) 大於其後所有權重的總和 → 加總最大化 = 字典序最佳
        for n in range(1, 20):
            ws = [2 ** (n - k) for k in range(n)]
            for i in range(n):
                self.assertGreater(ws[i], sum(ws[i + 1:]))

    def test_matches_brute_force_on_random_rosters(self):
        rng = random.Random(7)
        slot_names = ["A", "B", "C"]
        for trial in range(60):
            slots = [rng.choice(slot_names) for _ in range(3)]
            players = []
            for i in range(5):
                elig = sorted(set(rng.sample(slot_names, rng.randint(1, 3))))
                players.append(P(str(i), "TMP", elig, game=rng.random() > 0.25,
                                 tag=rng.choice(["", "", "Q", "O"]), proj=rng.uniform(5, 40)))
            # 先放一個合法的起始陣容
            r = Roster(players, slots=slots, bench_size=2)
            free = list(slots)
            for p in players:
                s = next((x for x in free if p.can_sit(x)), None)
                if s:
                    p.slot = s
                    free.remove(s)
                else:
                    p.slot = BENCH
            if len(r.bench()) > r.bench_size:
                continue
            order = [p.id for p in players]
            rng.shuffle(order)
            best, w = brute_best(r, order, T0)
            preference_assign(r, T0, order)
            self.assertEqual(r.validate(), [], f"trial {trial}")
            got = (sum(1 for p in r.starters() if plays(p)), sum(w[p.id] for p in r.starters() if plays(p)))
            self.assertEqual(got, best, f"trial {trial}")

    def test_idempotent(self):
        r = Roster([P("a", "C", ["C"]), P("b", BENCH, ["C"])], slots=["C"], bench_size=1)
        preference_assign(r, T0, ["b", "a"])
        self.assertEqual(r.by_id("b").slot, "C")
        self.assertEqual(preference_assign(r, T0, ["b", "a"]), [])

    def test_out_player_never_started_even_if_ranked_first(self):
        r = Roster([P("a", BENCH, ["C"], tag="O"), P("b", "C", ["C"])], slots=["C"], bench_size=1)
        preference_assign(r, T0, ["a", "b"])
        self.assertEqual(r.by_id("a").slot, BENCH)

    def test_questionable_follows_rank_unless_demoted(self):
        r = Roster([P("q", BENCH, ["C"], tag="Q"), P("h", "C", ["C"])], slots=["C"], bench_size=1)
        r2 = r.copy()
        preference_assign(r, T0, ["q", "h"])
        self.assertEqual(r.by_id("q").slot, "C")           # 預設:照順位
        preference_assign(r2, T0, ["q", "h"], q_demote=True)
        self.assertEqual(r2.by_id("q").slot, BENCH)        # 降級:沒徽章的優先


if __name__ == "__main__":
    unittest.main()
