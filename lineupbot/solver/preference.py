"""主動排陣:依使用者的「上場偏好順位」排當天先發。

一個指派問題(scipy.optimize.linear_sum_assignment):
  列 = 未鎖定、不在 IL 的球員;欄 = 未被鎖定者佔用的先發格 + 板凳格
  權重(先發格)= 會上場 ? BIG + 2^(n - 有效名次) : 0;板凳 = 0;守位不合 = 禁止
  留在原格位 +EPS(同分不洗)

為什麼用 2 的次方:2^(n-1) > 2^(n-2) + 2^(n-3) + … + 1,所以任何組合都不會為了
兩個(或更多)低順位的人而犧牲一個高順位的人 —— 加總最大化 = 字典序最佳。
BIG > 所有順位權重的總和,所以先最大化「上場人數」,人數相同才看順位。

偏好的語意(使用者決定):P/Q/GTD/DTD 預設與沒徽章的人一視同仁(可設定成降級);
確定缺陣與沒比賽的人權重 0,不會被排進先發;沒排進順位的人放最後,彼此依預測分數。
"""
from __future__ import annotations

import datetime as dt

from ..model import BENCH, INACTIVE, Roster, plays

EPS = 1e-3


def effective_order(roster: Roster, now: dt.datetime, order: list[str], q_demote: bool = False) -> list[str]:
    movers = [p for p in roster.players if p.slot not in INACTIVE and not p.is_locked(now)]
    pos = {pid: k for k, pid in enumerate(order)}
    key = lambda p: (q_demote and bool(p.tag), p.id not in pos, pos.get(p.id, 0), -p.projection, p.id)
    return [p.id for p in sorted(movers, key=key)]


def preference_assign(roster: Roster, now: dt.datetime, order: list[str], q_demote: bool = False) -> list[str]:
    """就地修改 roster,回傳異動說明。"""
    import numpy as np
    from scipy.optimize import linear_sum_assignment

    movers = [p for p in roster.players if p.slot not in INACTIVE and not p.is_locked(now)]
    if not movers:
        return []
    cols = list(roster.slots)
    for p in roster.starters():
        if p.is_locked(now) and p.slot in cols:
            cols.remove(p.slot)
    locked_bench = sum(1 for p in roster.bench() if p.is_locked(now))
    cols += [BENCH] * (roster.bench_size - locked_bench)
    if len(cols) < len(movers):
        return []

    eff = effective_order(roster, now, order, q_demote)
    n = len(eff)
    weight = {pid: float(2 ** (n - k)) for k, pid in enumerate(eff)}
    big = float(2 ** (n + 2))
    forbid = -1e12
    w = np.full((len(movers), len(cols)), forbid)
    for i, p in enumerate(movers):
        for j, slot in enumerate(cols):
            if slot == BENCH:
                w[i, j] = EPS if p.slot == BENCH else 0.0
            elif p.can_sit(slot):
                w[i, j] = (big + weight[p.id] if plays(p) else 0.0) + (EPS if p.slot == slot else 0.0)
    rows, cidx = linear_sum_assignment(-w)
    if any(w[r, c] <= forbid / 2 for r, c in zip(rows, cidx)):
        return []
    rank = {pid: k + 1 for k, pid in enumerate(order)}
    out = []
    moves = [(movers[r], cols[c]) for r, c in zip(rows, cidx) if movers[r].slot != cols[c]]
    for p, new in moves:
        label = f"順位 {rank[p.id]}" if p.id in rank else "未排序"
        out.append(f"{p.name}({label}){p.slot}→{new}")
        p.slot = new
    return out


def playing_starters(roster: Roster) -> set[str]:
    """「會上場的先發」:沒比賽或缺陣的人坐哪一格都是 0 分,不算差異。"""
    return {p.id for p in roster.starters() if plays(p)}


def shadow_diff(current: Roster, proposed: Roster) -> dict:
    """影子模式:依順位排的先發 vs 目前排法,誰會上、誰會下。"""
    a, b = playing_starters(current), playing_starters(proposed)
    name = {p.id: p.name for p in current.players}
    return {"up": sorted(name[i] for i in b - a), "down": sorted(name[i] for i in a - b)}
