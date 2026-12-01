"""被動換人:只在先發者「確定不上場」時補洞(最大化上場人數)。

問題形式化:先發格是一側、球員是另一側,守位資格是邊 —— 一個二部圖匹配。
每一輪只有部分資訊(誰會上場在賽前陸續揭露),而且球員一開賽就鎖定(邊消失),
所以這是「線上、部分資訊、有時間截止」的匹配。對給定的狀態,補洞用增廣路徑
(Berge 定理)就是精確解;實際損失只來自「板凳在被需要前就先鎖定」。

規則(使用者的核心原則):
- 只防守:先發者沒比賽或確定缺陣才換,健康的先發不動
- 不洗交易:替補要嚴格比現任好
- 已開賽絕對不碰
- 先試直接對換,不行再借健康先發搭橋(增廣路徑,任意深度的最短鏈)
"""
from __future__ import annotations

import datetime as dt
from collections import deque

from ..model import BENCH, INACTIVE, Player, Roster, plays, score


def _is_hole(p: Player, now: dt.datetime) -> bool:
    return p.slot not in (BENCH,) + INACTIVE and not p.is_locked(now) and not plays(p)


def find_chain(roster: Roster, hole_slot: str, now: dt.datetime, used: set[str],
               min_score: float, max_depth: int = 4) -> list[tuple[Player, str]] | None:
    """BFS 找最短增廣路徑:回傳 [(球員, 他要移去的格位), ...],最後一個是板凳上的人。
    中間的人是「健康、未鎖定」的先發,借他們搭橋。"""
    bench = [p for p in roster.bench() if not p.is_locked(now) and plays(p)
             and p.id not in used and score(p) > min_score]
    starters = [p for p in roster.starters() if not p.is_locked(now) and plays(p) and p.id not in used]
    queue = deque([(hole_slot, [])])
    seen_slots_players: set[str] = set()
    while queue:
        need, path = queue.popleft()
        direct = [b for b in bench if b.can_sit(need)]
        if direct:
            best = max(direct, key=lambda b: (score(b), b.id))
            return path + [(best, need)]
        if len(path) >= max_depth:
            continue
        for s in starters:
            if s.id in seen_slots_players or any(x is s for x, _ in path) or not s.can_sit(need):
                continue
            seen_slots_players.add(s.id)
            queue.append((s.slot, path + [(s, need)]))
    return None


def passive_fill(roster: Roster, now: dt.datetime) -> list[str]:
    """就地修改 roster,回傳異動說明。"""
    out: list[str] = []
    used: set[str] = set()
    holes: list[tuple[str, Player | None]] = [(p.slot, p) for p in roster.starters() if _is_hole(p, now)]
    holes += [(s, None) for s in roster.empty_slots()]
    for slot, occupant in holes:
        chain = find_chain(roster, slot, now, used, min_score=score(occupant) if occupant else 0.0)
        if chain is None:
            continue
        if occupant is not None:
            occupant.slot = BENCH
            used.add(occupant.id)
        steps = []
        for p, target in chain:
            steps.append(f"{p.name} {p.slot}→{target}")
            p.slot = target
            used.add(p.id)
        why = f"{occupant.name} 不會上場" if occupant else f"{slot} 是空格"
        out.append(f"補 {slot}({why}):" + ",".join(steps) + (f";{occupant.name}→BN" if occupant else ""))
    return out


def promote(roster: Roster, now: dt.datetime, player_id: str, protected: set[str] = frozenset()) -> str | None:
    """讓板凳上的某人上先發(必上場/IL 歸隊用):讓位者優先選不會上場的,其次分數最低的。"""
    star = roster.by_id(player_id)
    if star is None or star.slot != BENCH or star.is_locked(now) or not plays(star):
        return None
    seats = [p for p in roster.starters() if star.can_sit(p.slot) and not p.is_locked(now)
             and p.id not in protected and p.id != star.id]
    empties = [s for s in roster.empty_slots() if star.can_sit(s)]
    if empties:
        star.slot = empties[0]
        return f"{star.name} BN→{star.slot}(空格)"
    if not seats:
        return None
    seat = min(seats, key=lambda p: (plays(p), score(p), p.id))
    slot = seat.slot
    star.slot, seat.slot = slot, BENCH
    return f"{star.name} BN→{slot};{seat.name} {slot}→BN"
