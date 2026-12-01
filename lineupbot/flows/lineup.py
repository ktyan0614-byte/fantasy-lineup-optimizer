"""每一輪的排陣:IL → 補洞或依順位排 → 掛 O 換出 → (影子模式)→ 送出 → 重讀驗證。"""
from __future__ import annotations

import datetime as dt

from ..adapters.base import LeagueAdapter
from ..safety import Store
from ..solver.il import free_out_slots, il_moves
from ..solver.matching import passive_fill
from ..solver.preference import preference_assign, shadow_diff
from .common import UserError, card, check, iso

PREFS = "preferences.json"


def game_day(now: dt.datetime) -> str:
    """比賽日以美東日期計(冬令 UTC-5;展示版簡化,實際系統依日光節約規則計算)。"""
    return (now - dt.timedelta(hours=5)).date().isoformat()


def load_prefs(store: Store) -> dict:
    d = {"order": [], "mode": "passive", "q_demote": False, "manual_lock_day": None, "updated_utc": ""}
    d.update(store.read_json(PREFS, {}))
    return d


def save_prefs(store: Store, now: dt.datetime, **kw) -> dict:
    with store.lock(PREFS):
        d = load_prefs(store)
        msgs = []
        if "order" in kw and kw["order"] is not None:
            if len(set(kw["order"])) != len(kw["order"]):
                raise UserError("順位清單有重複")
            d["order"] = list(kw["order"])
            msgs.append("更新上場偏好順位")
        if kw.get("mode") is not None:
            if kw["mode"] not in ("passive", "active"):
                raise UserError("模式只能是 passive 或 active")
            if kw["mode"] != d["mode"]:
                msgs.append("開啟主動依順位排陣" if kw["mode"] == "active" else "退回被動模式")
            d["mode"] = kw["mode"]
        if kw.get("q_demote") is not None and bool(kw["q_demote"]) != d["q_demote"]:
            d["q_demote"] = bool(kw["q_demote"])
            msgs.append("有傷病徽章的人降級" if d["q_demote"] else "有傷病徽章的人照順位")
        if kw.get("manual_lock_today") is not None:
            new = game_day(now) if kw["manual_lock_today"] else None
            if new != d["manual_lock_day"]:
                msgs.append("今天手動鎖定" if new else "取消今天的手動鎖定")
            d["manual_lock_day"] = new
        d["updated_utc"] = iso(now)
        store.write_json(PREFS, d)
    for m in msgs:
        store.log("prefs", m, now=now)
    return d


def plan_round(store: Store, ad: LeagueAdapter) -> dict:
    """算出這一輪的完整排陣計畫(不送出)。回傳 {cards, changes, before, after, shadow}。"""
    now = ad.now()
    roster = ad.roster()
    before = roster.copy()
    prefs = load_prefs(store)
    active = prefs["mode"] == "active" and prefs["order"] and prefs["manual_lock_day"] != game_day(now)
    cards = []

    c = card("lineup", "il", "IL 格處理")
    done, notes = il_moves(roster, now)
    c["lines"] = done + notes or ["沒有需要處理的 IL 球員"]
    c["outcome"] = "plan" if done else "info"
    cards.append(c)

    shadow = None
    if active:
        c = card("lineup", "pref", "依上場偏好順位排陣(主動模式)")
        moves = preference_assign(roster, now, prefs["order"], prefs["q_demote"])
    else:
        c = card("lineup", "passive", "被動補洞(只在先發者不會上場時換人)")
        moves = passive_fill(roster, now)
        if prefs["order"]:
            sim = before.copy()
            il_moves(sim, now)
            preference_assign(sim, now, prefs["order"], prefs["q_demote"])
            free_out_slots(sim, now)
            shadow = shadow_diff(roster, sim)
    c["lines"] = moves or ["先發都會上場,或沒有更好的人可換"]
    c["outcome"] = "plan" if moves else "info"
    if prefs["mode"] == "active" and prefs["manual_lock_day"] == game_day(now):
        c["lines"].insert(0, "今天手動鎖定:照被動模式,保留你的手動調整")
    cards.append(c)

    c = card("lineup", "free_out", "掛 O 先發的格位保全(開賽前 1 小時內)")
    fo = free_out_slots(roster, now)
    c["lines"] = fo or ["沒有需要換出的掛 O 先發"]
    c["outcome"] = "plan" if fo else "info"
    cards.append(c)

    if shadow is not None:
        c = card("lineup", "shadow", "影子模式:依順位會怎麼排(只記錄,不送出)")
        c["lines"] = [f"會改成先發:{'、'.join(shadow['up']) or '無'}", f"會坐板凳:{'、'.join(shadow['down']) or '無'}"] \
            if shadow["up"] or shadow["down"] else ["依順位排的先發與目前相同"]
        cards.append(c)

    errs = roster.validate()
    changes = {p.id: p.slot for p in roster.players if before.by_id(p.id).slot != p.slot}
    return {"cards": cards, "changes": changes, "before": before, "after": roster,
            "shadow": shadow, "valid": not errs, "errors": errs}


def run_round(store: Store, ad: LeagueAdapter, really: bool) -> tuple[list[dict], int]:
    plan = plan_round(store, ad)
    cards = plan["cards"]
    c = card("lineup", "submit", "送出陣容並重讀驗證")
    if not plan["changes"]:
        c["lines"].append("沒有異動")
        cards.append(c)
        return cards, 0
    if not check(c, "計畫後的陣容合法", plan["valid"], ";".join(plan["errors"])):
        c["outcome"] = "error"
        cards.append(c)
        return cards, 1
    if not really:
        c["outcome"] = "plan"
        c["lines"].append(f"{len(plan['changes'])} 名球員的格位會改變(dry-run,不送出)")
        cards.append(c)
        return cards, 0
    resp = ad.submit_lineup(plan["changes"])
    after = ad.roster()
    ok = all(after.by_id(pid) and after.by_id(pid).slot == slot for pid, slot in plan["changes"].items())
    check(c, "重讀陣容:所有異動都已生效", ok, resp.message)
    c["outcome"] = "done" if ok else "error"
    c["lines"].append("✓ 已送出並驗證生效" if ok else "網站回成功但未套用(下一輪會重新判斷)")
    cards.append(c)
    if ok:
        store.log("lineup", "換人:" + ";".join(sum((k["lines"] for k in cards[:-1] if k["outcome"] == "plan"), [])),
                  now=ad.now())
    return cards, 0 if ok else 1
