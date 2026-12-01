"""
slot_allocation.py
================================================================
睡前排好「先發打者是誰」之後,這支模組回答下一個問題:
「這些人裡面,誰該佔哪個 slot?」

背景
----
你很多球員都身兼多個守備資格(例如某人同時吃 OF 跟 Util)。一旦某個
先發者半夜出狀況(對照 lineup_logic.py 的 MUST_REPLACE),能不能
找到板凳補上來,取決於「他當時佔的是哪個 slot」—— C/1B/2B/3B/SS
這種單一守位,合格候選人通常很少甚至沒有;Util 這種萬用 slot,
幾乎誰都能補。同一批先發者,佔位方式不同,整晚「補不到人」的
期望風險也會不一樣。這支模組要解的就是:在每個人自己守備資格的
限制下,找一組指派讓整體期望風險最小 —— 標準的指派問題,用匈牙利
演算法解,不是貪婪法。

Vulnerability 的定義特地把「比賽鎖定時間」也算進去:一個 slot 的
板凳候選人,如果自己的比賽比這名先發者更早鎖定,等你發現先發者
出狀況時,這個候選人可能自己都已經鎖住換不動了 —— 這種候選人
不該被算進「真正救得了急」的深度裡。
"""

from __future__ import annotations

import datetime as dt
from dataclasses import dataclass

import numpy as np
from scipy.optimize import linear_sum_assignment

from .lineup_logic import RosterPlayer, Status, matchup_multiplier


INFEASIBLE_COST = 1e6  # 守備資格不符時的懲罰值,大到不可能被演算法選中


def starter_risk(player: RosterPlayer) -> float:
    """
    這名先發者今晚『需要被替換』的粗略先驗機率。用
    1 - 出賽率 × 傷病先驗 × platoon對戰折扣 當代理變數:
    出賽率低代表常被輪休、DTD(injury_prior < 1)代表賽前才知道
    打不打、platoon 球員對到同側先發投手(matchup_multiplier < 1)
    代表大概率坐板凳 —— 三者都推高風險,這種人該佔容易補人的 slot。

    官方打線已確認先發的人風險降到接近零(0.03)—— 幾乎不需要
    救援,佔哪個 slot 都無所謂,別讓「可救援性」的細微差異驅動
    他的調動。完全沒有資料時給一個保守底值(0.15)—— 任何人都有
    非零機率突發傷病,不該假設成 0。
    """
    info = player.mlb_info
    if info is None or info.historical_start_rate is None:
        return 0.15
    if info.status is Status.CONFIRMED_STARTER:
        return 0.03
    return max(0.1, 1.0 - info.historical_start_rate * info.injury_prior
               * matchup_multiplier(info))


# 官方打線大約賽前 3 小時公布 —— 先發者「出狀況」的消息在這個時間點
# 就會傳出,救援(把板凳換上來)也在這時發生,不用等到先發者開賽。
# 所以板凳候選人的鎖定門檻是「先發者開賽前 3 小時」,不是開賽時間本身
LINEUP_NEWS_LEAD = dt.timedelta(hours=3)


def effective_bench_depth(
    slot: str,
    starter_lock_utc: "dt.datetime | None",
    bench: list[RosterPlayer],
) -> int:
    """這個 slot 有幾個『真正救得了急』的板凳候選人 —— 守備資格要符合,
    候選人的鎖定時間也要晚於『這名先發者出狀況的消息傳出時間』
    (≈ 開賽前 3 小時,見 LINEUP_NEWS_LEAD;雙方都還不知道鎖定時間
    就保守地當作可能可以)。

    實例:Util 先發者 9:45 開賽,他不在打線的消息 ~6:45 就知道了,
    板凳 7:10 鎖定的候選人來得及補 —— 舊版用「晚於開賽時間」會把
    這種候選人錯誤排除,導致晚場先發者被誤判為不可救援。"""
    count = 0
    news_time = (starter_lock_utc - LINEUP_NEWS_LEAD) if starter_lock_utc else None
    for b in bench:
        if slot not in b.eligible_slots:
            continue
        b_lock = b.mlb_info.game_start_utc if b.mlb_info else None
        if news_time is None or b_lock is None or b_lock > news_time:
            count += 1
    return count


def vulnerability(depth: int) -> float:
    """板凳深度轉換成風險係數:深度 0 給極高懲罰;深度越高風險越低,
    邊際效益遞減(第2個候選人比第1個重要,第5個比第4個沒差多少)。"""
    if depth <= 0:
        return 5.0
    return 1.0 / depth


@dataclass
class SlotAssignment:
    player: RosterPlayer
    slot: str
    risk: float
    depth: int
    cost: float

    def __repr__(self) -> str:
        return (f"{self.player.name:14s} → {self.slot:5s}  "
                f"(risk={self.risk:.2f}, 有效板凳深度={self.depth}, "
                f"cost={self.cost:.3f})")


def total_cost(assignments: list[SlotAssignment]) -> float:
    return sum(a.cost for a in assignments)


# 各方案純風險幾乎相同時,用這個極小的搬動 tie-break 選『動最少人』的
# 一個,純粹避免同分時亂跳(不會擋掉任何有實質效益的重排)
_MOVE_TIEBREAK = 0.001


def _identity_matching(starters: list[RosterPlayer], slots: list[str]) -> "dict | None":
    """把每個先發者對應到『他目前佔的那個 slot』的指派。用來算『維持現狀』
    的成本當基準。若有人目前的 slot 不在 slots 清單裡(理論上不該發生)
    回傳 None,呼叫端就不套遲滯門檻。"""
    used: set[int] = set()
    matching: dict[int, int] = {}
    for i, s in enumerate(starters):
        for j, sl in enumerate(slots):
            if j not in used and sl == s.yahoo_slot:
                matching[i] = j
                used.add(j)
                break
        else:
            return None
    return matching


def optimal_slot_allocation(
    starters: list[RosterPlayer],
    bench: list[RosterPlayer],
    slots: list[str],
    min_improvement: float = 0.05,
) -> list[SlotAssignment]:
    """
    輸入:今晚打算先發的球員(還沒決定誰佔哪個確切 slot)、板凳、
         以及要填的 slot 清單,長度必須跟 starters 一樣多,例如
         ['C','1B','2B','3B','SS','OF','OF','OF','Util','Util']。
    輸出:每個人該佔哪個 slot,讓整體『半夜補不到人』的期望風險最小。

    min_improvement:遲滯門檻(穩定性偏好)。使用者睡前排好的佔位是
    預設答案,只有當『最佳佔位』比『維持現狀』的純風險改善『超過這個
    門檻』時才真的重排,否則原地不動回傳現狀。用純風險改善量(而非
    搬動步數)當判準的好處:一次保護高風險球員的重排,不管要幾步接力
    都會成立(改善量夠大);而低風險球員之間、被鎖定時間細微差異驅動的
    微幅微調(改善量小)一律壓掉。門檻設 0.05 只是濾掉「低於一個風險
    量子」的雜訊(如低風險球員深度 2→3 這種無意義差異);搬動守位對
    分數零成本(同一批人還先發即可),不需要更高的門檻——只要 >0 配上
    下面的極小 tie-break 就能防同狀態互換。
    (SlotAssignment.cost 記錄的是純風險。)
    """
    n = len(starters)
    if n != len(slots):
        raise ValueError(f"starters 數量({n})要跟 slots 數量({len(slots)})一樣多")

    cost = np.full((n, n), INFEASIBLE_COST)
    pure = np.zeros((n, n))
    depths: dict[tuple[int, int], int] = {}
    for i, s in enumerate(starters):
        for j, slot in enumerate(slots):
            if slot not in s.eligible_slots:
                continue
            lock = s.mlb_info.game_start_utc if s.mlb_info else None
            depth = effective_bench_depth(slot, lock, bench)
            pure[i, j] = starter_risk(s) * vulnerability(depth)
            # 只加極小 tie-break,選同分方案裡動最少人的;不擋實質重排
            cost[i, j] = pure[i, j] + (_MOVE_TIEBREAK if slot != s.yahoo_slot else 0.0)
            depths[(i, j)] = depth

    row_ind, col_ind = linear_sum_assignment(cost)
    matching = dict(zip(row_ind.tolist(), col_ind.tolist()))

    # 遲滯門檻:最佳佔位沒有比『維持現狀』改善超過門檻,就原地不動
    identity = _identity_matching(starters, slots)
    if identity is not None:
        opt_pure = sum(pure[i, j] for i, j in matching.items())
        cur_pure = sum(pure[i, j] for i, j in identity.items())
        if cur_pure - opt_pure <= min_improvement:
            matching = identity

    results = []
    for i, j in matching.items():
        if pure[i, j] >= INFEASIBLE_COST:
            raise ValueError(
                f"{starters[i].name} 沒有合法的 slot 可以指派 —— "
                f"檢查 eligible_slots 跟 slots 清單是否對得起來(例如兩邊數量、"
                f"名稱有沒有打錯)"
            )
        results.append(SlotAssignment(
            player=starters[i], slot=slots[j],
            risk=starter_risk(starters[i]), depth=depths[(i, j)],
            cost=pure[i, j],
        ))
    return sorted(results, key=lambda a: slots.index(a.slot))


# ---------------------------------------------------------------------------
# 自我測試:兩個 OF/Util 通用資格的先發者,風險不同、板凳深度也不同,
# 證明「風險高的人該佔 Util,不是 OF」這個直覺確實是最佳解,
# 而且比反過來排的總期望風險明顯更低。
# ---------------------------------------------------------------------------

if __name__ == "__main__":
    from .lineup_logic import MLBInfo, Status

    def game(hour_utc: int) -> dt.datetime:
        return dt.datetime(2026, 7, 1, 0, 0, tzinfo=dt.timezone.utc) + dt.timedelta(hours=hour_utc)

    # 兩個都能守 OF 或 Util 的先發者,風險不同(近期出賽率不同)。
    # 用 TBD 模擬賽前排位的真實情境 —— 打線還沒公布,只有先驗資訊
    risky = RosterPlayer(
        "1", "近期常被輪休的強打", "AAA", "OF", ["OF", "Util"],
        MLBInfo(Status.TBD,
                historical_start_rate=0.75, game_start_utc=game(20)),
    )
    steady = RosterPlayer(
        "2", "天天先發的老將", "BBB", "OF", ["OF", "Util"],
        MLBInfo(Status.TBD,
                historical_start_rate=0.98, game_start_utc=game(20)),
    )

    # 板凳:OF 只有 1 個合格候選人、Util 有 3 個(其中 2 個晚鎖定、
    # 1 個在「先發者出狀況消息傳出」(開賽前3小時=17:00)之前就鎖定,
    # 救不了急 —— 用來驗證救援窗口的過濾有沒有生效)
    bench = [
        RosterPlayer("3", "板凳OF-1", "CCC", "BN", ["OF"],
                     MLBInfo(Status.TBD, game_start_utc=game(19))),
        RosterPlayer("4", "板凳Util-1(晚鎖定)", "DDD", "BN", ["Util"],
                     MLBInfo(Status.TBD, game_start_utc=game(28))),
        RosterPlayer("5", "板凳Util-2(16:00就鎖,救不了急)", "EEE", "BN", ["Util"],
                     MLBInfo(Status.TBD, game_start_utc=game(16))),
        RosterPlayer("6", "板凳Util-3(晚鎖定)", "FFF", "BN", ["Util"],
                     MLBInfo(Status.TBD, game_start_utc=game(26))),
    ]

    slots = ["OF", "Util"]

    print("=== 最佳指派(匈牙利演算法) ===")
    best = optimal_slot_allocation([risky, steady], bench, slots)
    for a in best:
        print(" ", a)
    print(f"總期望風險: {total_cost(best):.3f}")

    print("\n=== 反過來排(risky 佔 OF,steady 佔 Util)當對照組 ===")
    reversed_assignment = [
        SlotAssignment(
            risky, "OF", starter_risk(risky),
            effective_bench_depth("OF", risky.mlb_info.game_start_utc, bench),
            starter_risk(risky) * vulnerability(
                effective_bench_depth("OF", risky.mlb_info.game_start_utc, bench)),
        ),
        SlotAssignment(
            steady, "Util", starter_risk(steady),
            effective_bench_depth("Util", steady.mlb_info.game_start_utc, bench),
            starter_risk(steady) * vulnerability(
                effective_bench_depth("Util", steady.mlb_info.game_start_utc, bench)),
        ),
    ]
    for a in reversed_assignment:
        print(" ", a)
    print(f"總期望風險: {total_cost(reversed_assignment):.3f}")

    assert best[[a.slot for a in best].index("Util")].player.name == "近期常被輪休的強打", \
        "風險較高的球員應該被排進 Util(板凳深度較大的 slot)"
    assert total_cost(best) < total_cost(reversed_assignment), \
        "最佳指派的期望風險應該要低於反過來排"
    print("\n✓ 驗證通過:風險較高的球員被正確排進板凳深度較大的 Util,"
          "且總期望風險確實低於反過來排。")
