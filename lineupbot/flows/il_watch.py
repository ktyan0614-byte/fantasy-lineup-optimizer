"""IL 主力歸隊:主力回來時,自動 drop 事先指定的人選、把主力從 IL 拉回並排上先發。

網站沒有「drop + 啟用」的單一交易(drop 與排陣是兩張表單),所以 drop 之後啟用有可能失敗。
處理方式:
  1. drop 前預檢 + 在複本上模擬「drop Y 後啟用主力」整張陣容是否合法 → 不合法的人選直接跳過
  2. drop → 重讀確認 Y 已不在 → 排陣表單把主力移出 IL 並排上先發 → 重讀驗證
  3. 啟用失敗同一輪重試一次;仍失敗 → review(結束碼 3),陣容會留著空位等人工處理
觸發(使用者決定:「healthy 再拉就好」):主力在 IL、完全沒有傷病徽章、今天有比賽且距開賽 > LOCK_MARGIN。
drop 前與啟用前都用「當下」時間重新確認主力與人選尚未開賽;來不及就不 drop(blocked,隔天再看)。
"""
from __future__ import annotations

import datetime as dt

from ..adapters.base import LeagueAdapter
from ..model import BENCH, INACTIVE, OUT_TAGS, Roster, plays
from ..safety import Store
from ..solver.il import plan_activation
from .common import EXIT, UserError, card, check, iso, new_id, parse, set_status

FILE = "il_watch.json"
LOCK_MARGIN = dt.timedelta(minutes=5)
DEFAULT_VALID = dt.timedelta(days=14)


def load(store: Store) -> list[dict]:
    return store.read_json(FILE, [])


def _validate_drops(roster: Roster, star_id: str, drop_ids: list[str]) -> list[dict]:
    out = []
    for d in drop_ids:
        p = roster.by_id(d)
        if p is None:
            raise UserError("預備名單裡有人不在陣容")
        if d == star_id:
            raise UserError("預備名單不能包含主力自己")
        if d in {x["id"] for x in out}:
            raise UserError(f"{p.name} 重複")
        out.append({"id": p.id, "name": p.name})
    if not out:
        raise UserError("預備名單至少要一人")
    return out


def create(store: Store, ad: LeagueAdapter, star_id: str, drop_ids: list[str],
           expires: dt.datetime | None = None, allow_starter: bool = False, note: str = "") -> dict:
    now = ad.now()
    roster = ad.roster()
    star = roster.by_id(star_id)
    if star is None:
        raise UserError("主力不在陣容")
    with store.lock(FILE):
        items = load(store)
        if any(w["status"] == "pending" and w["star_id"] == star_id for w in items):
            raise UserError(f"{star.name} 已經有進行中的 watch,請改用編輯")
        w = {"id": new_id(), "star_id": star.id, "star_name": star.name,
             "drops": _validate_drops(roster, star_id, drop_ids),
             "priority": max([x["priority"] for x in items if x["status"] == "pending"], default=0) + 1,
             "allow_starter": bool(allow_starter), "expires_utc": iso(expires or now + DEFAULT_VALID),
             "note": note, "status": "pending", "result": "", "created_utc": iso(now), "updated_utc": iso(now)}
        items.append(w)
        store.write_json(FILE, items)
    store.log("watch", f"登記:主力 {star.name} ← 預備 drop " + "、".join(d["name"] for d in w["drops"]), now=now, id=w["id"])
    return w


def update(store: Store, ad: LeagueAdapter, wid: str, drop_ids: list[str] | None = None,
           allow_starter: bool | None = None, expires: dt.datetime | None = None) -> dict:
    now = ad.now()
    with store.lock(FILE):
        items = load(store)
        w = next((x for x in items if x["id"] == wid), None)
        if w is None or w["status"] != "pending":
            raise UserError("只能修改進行中的 watch")
        if drop_ids is not None:
            w["drops"] = _validate_drops(ad.roster(), w["star_id"], drop_ids)
        if allow_starter is not None:
            w["allow_starter"] = bool(allow_starter)
        if expires is not None:
            w["expires_utc"] = iso(expires)
        w["updated_utc"] = iso(now)
        store.write_json(FILE, items)
    store.log("watch", f"修改:主力 {w['star_name']} ← " + "、".join(d["name"] for d in w["drops"]), now=now, id=wid)
    return w


def reorder(store: Store, ids: list[str], now: dt.datetime) -> list[dict]:
    with store.lock(FILE):
        items = load(store)
        pend = {w["id"]: w for w in items if w["status"] == "pending"}
        if sorted(ids) != sorted(pend):
            raise UserError("排序清單與目前的 watch 不一致,請重新整理")
        for k, wid in enumerate(ids, 1):
            pend[wid]["priority"] = k
        store.write_json(FILE, items)
    store.log("watch", "主力優先順序:" + " > ".join(pend[i]["star_name"] for i in ids), now=now)
    return [pend[i] for i in ids]


def cancel(store: Store, wid: str, now: dt.datetime) -> dict:
    with store.lock(FILE):
        items = load(store)
        w = next((x for x in items if x["id"] == wid), None)
        if w is None or w["status"] != "pending":
            raise UserError("只能取消進行中的 watch")
        set_status(items, w, "cancelled", "使用者取消", now)
        store.write_json(FILE, items)
    store.log("watch", f"取消:主力 {w['star_name']}", now=now, id=wid)
    return w


def before_tip(p, now: dt.datetime, need_game: bool) -> tuple[bool, str]:
    if not p.has_game():
        return (not need_game), "今天沒比賽"
    if now + LOCK_MARGIN >= p.tipoff:
        return False, f"距開賽不到 {int(LOCK_MARGIN.total_seconds() // 60)} 分鐘或已開打"
    return True, f"{int((p.tipoff - now).total_seconds() // 60)} 分鐘後開賽"


def process(store: Store, ad: LeagueAdapter, really: bool, must_start: set[str] = frozenset()
            ) -> tuple[list[dict], int]:
    now = ad.now()
    cards = []
    with store.lock(FILE, wait=None if really else 5):
        items = load(store)
        for w in items:
            if w["status"] == "pending" and now >= parse(w["expires_utc"]):
                c = card("watch", w["id"], f"IL watch:{w['star_name']}")
                c["outcome"] = "expired"
                c["lines"].append("到失效時間仍未啟用")
                if really:
                    set_status(items, w, "expired", "過了失效時間", now)
                cards.append(c)
        active = sorted((w for w in items if w["status"] in ("pending", "submitting")),
                        key=lambda w: (w["status"] != "submitting", w["priority"]))
        if active:
            cards += _round(store, ad, items, active, now, really, must_start)
        if really:
            store.write_json(FILE, items)
    worst = 0
    for c in cards:
        worst = max(worst, 0 if c.get("repeat") else EXIT[c["outcome"]])
        if really and c["outcome"] not in ("wait", "plan", "info"):
            store.log("watch", f"{c['outcome']}:{c['title']} — " + ";".join(c["lines"][-1:]), now=now, id=c["id"])
    return cards, worst


def _round(store, ad, items, active, now, really, must_start) -> list[dict]:
    cards = []
    roster = ad.roster()
    for w in [w for w in active if w["status"] == "submitting"]:       # 上一輪中斷:絕不重送 drop
        c = card("watch", w["id"], f"IL watch:{w['star_name']}")
        star = roster.by_id(w["star_id"])
        ok = (w.get("dropped_id") and roster.by_id(w["dropped_id"]) is None
              and star is not None and star.slot not in INACTIVE)
        check(c, "上一輪送出後的結果(重讀陣容)", ok)
        c["outcome"] = "done" if ok else "review"
        c["lines"].append("已啟用並驗證生效(上一輪送出,本輪確認)" if ok else "結果不明,請人工確認(不會重送)")
        if really:
            set_status(items, w, c["outcome"], c["lines"][-1], now)
        cards.append(c)

    ready = []
    for w in [w for w in active if w["status"] == "pending"]:
        c = card("watch", w["id"], f"IL watch:{w['star_name']}")
        star = roster.by_id(w["star_id"])
        if star is None:
            c["outcome"] = "failed"
            c["lines"].append("主力已不在陣容")
            if really:
                set_status(items, w, "failed", "主力已不在陣容", now)
        elif star.slot not in INACTIVE:
            c["outcome"] = "done"
            c["lines"].append(f"主力已在 {star.slot}(可能已手動啟用),不需要動作")
            if really:
                set_status(items, w, "done", c["lines"][-1], now)
        else:
            tip_ok, tip_why = before_tip(star, now, need_game=True)
            ok = all([
                check(c, "主力完全沒有傷病徽章", not star.tag, star.tag or "healthy"),
                check(c, "主力今天有比賽、距開賽 > 5 分鐘", tip_ok, tip_why),
            ])
            if ok:
                ready.append((w, c))
                continue
            c["outcome"] = "wait"
            c["lines"].append("主力還沒回來,等待")
            w.pop("blocked", None)
        cards.append(c)
    if not ready:
        return cards

    open_bench = roster.empty_bench()
    quota = store.drop_quota_left(now)
    droppable = ad.droppable()
    stars = {w["star_id"] for w in active}
    used: set[str] = set()
    for w, c in ready:
        cards.append(c)
        if open_bench > 0:
            sim, desc = plan_activation(roster, now, w["star_id"], None)
            if sim is not None:
                check(c, "現役有空位,不需要 drop", True)
                open_bench -= 1
                _do(store, ad, items, w, c, None, desc, now, really)
                continue
        pick, reasons = None, []
        for d in w["drops"]:
            p = roster.by_id(d["id"])
            if d["id"] in used:
                reasons.append(f"{d['name']}:已分配給優先的主力")
            elif p is None:
                reasons.append(f"{d['name']}:已不在陣容")
            elif p.slot in INACTIVE:
                reasons.append(f"{d['name']}:在 IL(drop 騰不出現役位置)")
            elif not before_tip(p, now, need_game=False)[0]:
                reasons.append(f"{d['name']}:{before_tip(p, now, False)[1]}")
            elif d["id"] not in droppable:
                reasons.append(f"{d['name']}:網站不允許 drop")
            elif d["id"] in stars or d["id"] in must_start:
                reasons.append(f"{d['name']}:是其他主力或必上場")
            elif (not w.get("allow_starter") and p.slot != BENCH and plays(p)):
                reasons.append(f"{d['name']}:今天先發且會上場(未允許丟先發)")
            else:
                sim, desc = plan_activation(roster, now, w["star_id"], d["id"])
                if sim is None:
                    reasons.append(f"{d['name']}:drop 後無法合法啟用({desc})")
                else:
                    pick = (d, desc)
                    break
        for r in reasons:
            check(c, "預備人選", False, r)
        if pick is None:
            _blocked(items, w, c, "沒有可用的預備人選", really)
            continue
        check(c, f"預備人選 {pick[0]['name']}:合格,模擬啟用合法", True, pick[1])
        if not check(c, "熔斷:24 小時內自動 drop 未達上限", quota > 0, f"剩 {max(quota, 0)} 人"):
            _blocked(items, w, c, f"24 小時內自動 drop 已達上限 {store.drop_limit()} 人", really)
            continue
        quota -= 1
        used.add(pick[0]["id"])
        _do(store, ad, items, w, c, pick[0], pick[1], now, really)
    return cards


def _blocked(items, w, c, reason, really):
    c["outcome"] = "blocked"
    c["repeat"] = w.get("blocked") == reason
    c["lines"].append(reason + ",不送出")
    if really:
        w["blocked"] = reason


def _do(store, ad, items, w, c, d, desc, now, really):
    if not really:
        c["outcome"] = "plan"
        c["lines"].append(f"計畫:{'drop ' + d['name'] + ' → ' if d else ''}啟用 {desc}(dry-run,不送出)")
        return
    if d:
        roster = ad.roster()
        for who, pid, need in ((w["star_name"], w["star_id"], True), (d["name"], d["id"], False)):
            ok, why = before_tip(roster.by_id(pid), ad.now(), need)
            if not check(c, f"drop 前重新確認時間:{who}", ok, why):
                _blocked(items, w, c, f"來不及,不 drop({who} {why})", True)
                return
        set_status(items, w, "submitting", "drop 送出中", now, dropped_id=d["id"], dropped_name=d["name"])
        store.write_json(FILE, items)
        store.record_drop(now, "il-watch", d["name"], d["id"])
        c["lines"].append("已寫入 submitting 與熔斷計數 → 送出 drop")
        resp = ad.submit_drop(d["id"])
        if resp.confirm is not None and resp.confirm.get("kind") == "drop" \
                and resp.confirm.get("drop_id") == d["id"]:
            ad.submit_drop(d["id"], confirm=resp.confirm)
            c["lines"].append("經確認頁第二次送出")
        if not check(c, "drop 後重讀陣容:Y 已不在", ad.roster().by_id(d["id"]) is None):
            c["outcome"] = "failed"
            c["lines"].append("網站未接受 drop")
            set_status(items, w, "failed", "drop 未生效", now)
            return
    for attempt in (1, 2):
        roster = ad.roster()
        star = roster.by_id(w["star_id"])
        ok, why = before_tip(star, ad.now(), True)
        if not ok:
            break
        sim, _ = plan_activation(roster, ad.now(), w["star_id"], None)
        if sim is None:
            continue
        changes = {p.id: p.slot for p in sim.players if roster.by_id(p.id).slot != p.slot}
        ad.submit_lineup(changes)
        star = ad.roster().by_id(w["star_id"])
        if check(c, f"啟用後重讀陣容(第 {attempt} 次)", star.slot not in INACTIVE, f"主力在 {star.slot}"):
            c["outcome"] = "done"
            c["lines"].append(f"已啟用並驗證生效:主力 {w['star_name']},drop {d['name'] if d else '無(現役有空位)'}")
            set_status(items, w, "done", c["lines"][-1], now)
            return
    if d:
        c["outcome"] = "review"
        c["lines"].append(f"已 drop {d['name']},但主力啟用未驗證成功,請立刻人工確認(現役留有空位)")
        set_status(items, w, "review", c["lines"][-1], now)
    else:
        _blocked(items, w, c, "啟用未成功(沒有 drop 任何人)", True)
