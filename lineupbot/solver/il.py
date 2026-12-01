"""IL 格處理、掛 O 先發的格位保全、IL 主力啟用的模擬。"""
from __future__ import annotations

import datetime as dt

from ..model import BENCH, INACTIVE, OUT_TAGS, Roster, Status, plays, score, status_of
from .matching import passive_fill, promote

FREE_OUT_WINDOW = dt.timedelta(hours=1)


def healthy(p) -> bool:
    return (p.tag or "").upper() not in OUT_TAGS


def il_moves(roster: Roster, now: dt.datetime) -> tuple[list[str], list[str]]:
    """1) 現役有空位 → IL 裡健康的人回板凳;2) 現役確定缺陣者 ↔ IL 裡健康且今天有比賽的人對調。
    回傳 (異動, 提醒)。"""
    done = []
    il_ok = sorted((p for p in roster.players if p.slot in INACTIVE and not p.is_locked(now) and healthy(p)),
                   key=lambda p: (not plays(p), -score(p)))
    spots = roster.empty_bench() + len(roster.empty_slots())
    for p in list(il_ok):
        if spots <= 0:
            break
        if roster.empty_bench() <= 0:
            break
        done.append(f"{p.name} {p.slot}→BN(已健康,現役有空位)")
        p.slot = BENCH
        il_ok.remove(p)
        spots -= 1
    outs = [p for p in roster.players if p.slot not in INACTIVE and not p.is_locked(now)
            and status_of(p) == Status.OUT and p.il_eligible]
    for o in outs:
        cand = next((q for q in il_ok if plays(q)), None)
        if cand is None:
            break
        il_slot, o_slot = cand.slot, o.slot
        o.slot, cand.slot = il_slot, BENCH
        il_ok.remove(cand)
        done.append(f"{o.name}({o.tag}){o_slot}→{il_slot};{cand.name} {il_slot}→BN(對調)")
    notes = [f"{p.name} 已健康但卡在 {p.slot}:現役已滿,要 drop 一人才能啟用" for p in il_ok]
    return done, notes


def free_out_slots(roster: Roster, now: dt.datetime, window: dt.timedelta = FREE_OUT_WINDOW) -> list[str]:
    """掛 O 的先發開賽即鎖定、那一格當天報廢。開賽前 window 內,跟板凳「今天沒比賽」的人互換:
    換上去的人不會上場,但永遠不會被鎖,格位整天保有彈性。太早換會誤換前一晚 O、當天升級的人。"""
    out = []
    outs = [p for p in roster.starters() if not p.is_locked(now) and status_of(p) == Status.OUT
            and p.tipoff is not None and p.tipoff - now <= window]
    outs.sort(key=lambda p: p.tipoff)
    for o in outs:
        b = next((q for q in roster.bench() if not q.has_game() and q.can_sit(o.slot)), None)
        if b is None:
            continue
        slot = o.slot
        b.slot, o.slot = slot, BENCH
        out.append(f"{o.name}(O,{int((o.tipoff - now).total_seconds() // 60)} 分後開賽){slot}→BN;"
                   f"{b.name}(今天沒比賽,不會被鎖)BN→{slot}")
    return out


def plan_activation(roster: Roster, now: dt.datetime, star_id: str, drop_id: str | None
                    ) -> tuple[Roster | None, str]:
    """在複本上模擬「(drop Y)→ 主力 IL→BN → 被動補洞 → 讓主力上先發 → 板凳超額時補空格」,
    回傳 (模擬後的陣容, 說明);不合法回 (None, 原因)。drop 不可逆,所以先模擬、合法才挑這個人。"""
    r = roster.copy()
    if drop_id:
        y = r.by_id(drop_id)
        if y is None:
            return None, "Y 不在陣容"
        r.players.remove(y)
    star = r.by_id(star_id)
    if star is None or star.slot not in INACTIVE:
        return None, "主力不在 IL"
    star.slot = BENCH
    passive_fill(r, now)
    promote(r, now, star_id)
    # 板凳超額 → 拿板凳的人(直接或繞一手)補剩下的空先發格,主力優先
    for hole in r.empty_slots():
        if r.empty_bench() >= 0:
            break
        bench = sorted((p for p in r.bench() if not p.is_locked(now)),
                       key=lambda p: (p.id != star_id, -score(p), p.id))
        direct = [p for p in bench if p.can_sit(hole)]
        if direct:
            direct[0].slot = hole
            continue
        for s in [p for p in r.starters() if not p.is_locked(now) and p.can_sit(hole)]:
            b = next((p for p in bench if p.can_sit(s.slot)), None)
            if b:
                b.slot, s.slot = s.slot, hole
                break
    errs = r.validate()
    if errs:
        return None, "啟用後陣容不合法:" + ";".join(errs)
    return r, f"{star.name} → {star.slot}"
