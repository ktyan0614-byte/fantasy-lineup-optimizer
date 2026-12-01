"""預約 add/drop:等 waiver 期過、沒人申請變成純自由球員(FA)時,不花 waiver 順位直接 add X、drop Y。

絕不送 waiver claim —— 兩道防線,任一不符就不送:
  1. 狀態只認「球員列表的狀態欄」,必須剛好是 FA(add 表單不可信:別隊擁有的球員也照樣顯示)
  2. 送出前重開 add 表單:表單實際的交易類型必須是一般 add,不是 waiver claim
add 與 drop 用同一張表單 = 同一筆交易,沒有單獨 drop 的路徑。

冪等狀態機:pending → submitting → done / failed / expired / review(或 cancelled)
  送出「前」先寫 submitting 並記入熔斷;下一輪看到 submitting 絕不重送,只重讀陣容判斷結果。
"""
from __future__ import annotations

import datetime as dt

from ..adapters.base import LeagueAdapter
from ..safety import Store
from .common import EXIT, UserError, card, check, iso, new_id, parse, set_status

FILE = "reservations.json"
DEFAULT_VALID = dt.timedelta(hours=24)


def load(store: Store) -> list[dict]:
    return store.read_json(FILE, [])


def create(store: Store, ad: LeagueAdapter, add_id: str, drop_id: str,
           earliest: dt.datetime | None = None, expires: dt.datetime | None = None, note: str = "") -> dict:
    now = ad.now()
    x = ad.player_status(add_id)
    if x is None:
        raise UserError("找不到要 add 的球員")
    roster = ad.roster()
    y = roster.by_id(drop_id)
    if y is None:
        raise UserError("要 drop 的人不在你的陣容")
    if roster.by_id(add_id):
        raise UserError(f"{x.name} 已經在你的陣容")
    if x.status.startswith("W"):
        t0 = earliest or x.waiver_until or now
    elif x.status == "FA":
        t0 = earliest or now
    else:
        raise UserError(f"{x.name} 目前屬於「{x.status}」,不能預約")
    t1 = expires or t0 + DEFAULT_VALID
    if t1 <= t0:
        raise UserError("失效時間必須晚於最早執行時間")
    r = {"id": new_id(), "add_id": x.id, "add_name": x.name, "add_team": x.team,
         "drop_id": y.id, "drop_name": y.name, "earliest_utc": iso(t0), "expires_utc": iso(t1),
         "note": note, "status": "pending", "result": f"登記時狀態:{x.status}",
         "created_utc": iso(now), "updated_utc": iso(now)}
    with store.lock(FILE):
        items = load(store)
        items.append(r)
        store.write_json(FILE, items)
    store.log("reserve", f"登記:add {x.name}({x.status})/ drop {y.name}", now=now, id=r["id"])
    return r


def cancel(store: Store, rid: str, now: dt.datetime) -> dict:
    with store.lock(FILE):
        items = load(store)
        r = next((x for x in items if x["id"] == rid), None)
        if r is None:
            raise UserError(f"找不到預約 {rid}")
        if r["status"] != "pending":
            raise UserError(f"狀態是 {r['status']},只能取消 pending")
        set_status(items, r, "cancelled", "使用者取消", now)
        store.write_json(FILE, items)
    store.log("reserve", f"取消:add {r['add_name']} / drop {r['drop_name']}", now=now, id=rid)
    return r


def process(store: Store, ad: LeagueAdapter, really: bool) -> tuple[list[dict], int]:
    """檢查到期的預約。really=False 時完全唯讀(dry-run)。回傳 (步驟卡, 結束碼)。"""
    now = ad.now()
    cards, worst = [], 0
    with store.lock(FILE, wait=None if really else 5):
        items = load(store)
        for r in items:
            if r["status"] == "pending" and now >= parse(r["expires_utc"]):
                c = card("reserve", r["id"], f"預約 add {r['add_name']} / drop {r['drop_name']}")
                c["outcome"] = "expired"
                c["lines"].append("過了失效時間,X 始終沒有變成 FA")
                if really:
                    set_status(items, r, "expired", "過了失效時間仍未執行", now)
                cards.append(c)
        due = [r for r in items if r["status"] == "submitting"
               or (r["status"] == "pending" and parse(r["earliest_utc"]) <= now < parse(r["expires_utc"]))]
        for r in due:
            try:
                c = _one(store, ad, items, r, now, really)
            except Exception as e:                     # 網路錯誤等:預約維持原狀,下一輪再試
                c = card("reserve", r["id"], f"預約 add {r['add_name']} / drop {r['drop_name']}")
                c["outcome"], c["lines"] = "error", [f"{type(e).__name__}: {e}(維持原狀,下一輪重新判斷)"]
            cards.append(c)
        if really:
            store.write_json(FILE, items)
    for c in cards:
        worst = max(worst, EXIT[c["outcome"]] if not (c["outcome"] == "blocked" and c.get("repeat")) else 0)
        if really and c["outcome"] not in ("wait", "plan", "info"):
            store.log("reserve", f"{c['outcome']}:{c['title']} — " + ";".join(c["lines"][-1:]), now=now, id=c["id"])
    return cards, worst


def _one(store: Store, ad: LeagueAdapter, items: list[dict], r: dict, now: dt.datetime, really: bool) -> dict:
    c = card("reserve", r["id"], f"預約 add {r['add_name']} / drop {r['drop_name']}")

    if r["status"] == "submitting":                     # 上一輪送出後中斷:絕不重送
        roster = ad.roster()
        done = roster.by_id(r["add_id"]) is not None and roster.by_id(r["drop_id"]) is None
        check(c, "上一輪送出後的結果(重讀陣容)", done, "X 在隊上、Y 不在" if done else "陣容未如預期")
        c["outcome"] = "done" if done else "review"
        c["lines"].append("上一輪已送出,本輪確認生效" if done else "結果不明,請人工確認(不會重送)")
        if really:
            set_status(items, r, c["outcome"], c["lines"][-1], now)
        return c

    x = ad.player_status(r["add_id"])
    if x is None or (x.status != "FA" and not x.status.startswith("W")):
        check(c, "防線 1:狀態欄必須是 FA", False, x.status if x else "找不到球員")
        c["outcome"] = "failed"
        c["lines"].append(f"X 已不可取得({x.status if x else '找不到'}),被別隊撿走")
        if really:
            set_status(items, r, "failed", c["lines"][-1], now)
        return c
    if x.status.startswith("W"):
        check(c, "防線 1:狀態欄必須是 FA", False, f"{x.status}:仍在 waiver 期")
        c["outcome"] = "wait"
        c["lines"].append("等待 waiver 期結束,不送出任何東西")
        return c
    check(c, "防線 1:狀態欄必須是 FA", True, "FA")

    roster = ad.roster()
    used, limit = ad.weekly_adds()
    form = ad.open_add_form(r["add_id"])
    ok = all([
        check(c, "防線 2:add 表單是一般 add(不是 claim)", form.form_kind == "add", f"表單類型:{form.form_kind}"),
        check(c, "Y 還在我的陣容", roster.by_id(r["drop_id"]) is not None),
        check(c, "X 不在我的陣容", roster.by_id(r["add_id"]) is None),
        check(c, "網站允許 drop Y", r["drop_id"] in form.droppable),
        check(c, "本週 add 次數未用完", used < limit, f"{used}/{limit}"),
    ])
    if not ok:
        c["outcome"] = "failed"
        c["lines"].append("檢查不通過,不送出")
        if really:
            set_status(items, r, "failed", "檢查不通過:" + ";".join(k["label"] for k in c["checks"] if not k["ok"]), now)
        return c
    quota = store.drop_quota_left(now)
    if not check(c, "熔斷:24 小時內自動 drop 未達上限", quota > 0, f"剩 {max(quota, 0)} 人"):
        c["outcome"] = "blocked"
        reason = f"24 小時內自動 drop 已達上限 {store.drop_limit()} 人"
        c["repeat"] = r.get("blocked") == reason
        c["lines"].append(reason + ",不送出")
        if really:
            r["blocked"] = reason
        return c
    if not really:
        c["outcome"] = "plan"
        c["lines"].append(f"計畫:同一筆交易 add {r['add_name']} + drop {r['drop_name']}(dry-run,不送出)")
        return c

    # 送出:先落盤 submitting 與熔斷計數,再送
    set_status(items, r, "submitting", "送出中", now)
    store.write_json(FILE, items)
    store.record_drop(now, "reserve", r["drop_name"], r["drop_id"])
    c["lines"].append("已寫入 submitting 與熔斷計數 → 送出")
    resp = ad.submit_add_drop(r["add_id"], r["drop_id"])
    if resp.confirm is not None:
        k = resp.confirm
        same = k.get("kind") == "add" and k.get("add_id") == r["add_id"] and k.get("drop_id") == r["drop_id"]
        check(c, "確認:同一組 add/drop 球員、交易類型不是 claim(最多再送一次)", same)
        if not same:
            c["outcome"] = "review"
            c["lines"].append("確認頁內容不符,停止")
            set_status(items, r, "review", "確認頁內容不符", now)
            return c
        resp = ad.submit_add_drop(r["add_id"], r["drop_id"], confirm=k)
        c["lines"].append("經確認頁第二次送出")
    roster = ad.roster()
    added, dropped = roster.by_id(r["add_id"]) is not None, roster.by_id(r["drop_id"]) is None
    check(c, "送出後重讀陣容:X 在、Y 不在", added and dropped)
    if added and dropped:
        c["outcome"] = "done"
        c["lines"].append("✓ 已送出並驗證生效")
        set_status(items, r, "done", "已 add/drop 並驗證生效", now)
    elif not added and not dropped:
        c["outcome"] = "failed"
        c["lines"].append(f"網站未接受:{resp.message}")
        set_status(items, r, "failed", c["lines"][-1], now)
    else:
        c["outcome"] = "review"
        c["lines"].append("陣容只變了一半,請立刻人工確認")
        set_status(items, r, "review", c["lines"][-1], now)
    return c
