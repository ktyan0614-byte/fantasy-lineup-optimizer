"""NBA 上場偏好順位:每天主動依使用者排的順位排先發(2026-12-01 第二階段,方案 B)。

使用者決定(12/01):
- 方案 B:每一輪依順位重新排當天先發。改變心意時直接改順位(網頁拖拉,存檔即生效,下一輪就用)
- P / Q / GTD / DTD 與沒徽章的人一視同仁,純依順位(「排第一的 Q 球員照樣先發,賽前有疑慮的
  都會變成 healthy 或 out」);可在網頁改成「降級」(有徽章的排在沒徽章的後面)
- 安全:模式旗標預設 passive(只跑影子模式,不送出);「今天手動鎖定」只凍結當天;PAUSE 照常涵蓋;
  網頁一鍵退回 passive

排法(一個指派問題,scipy linear_sum_assignment):
  列 = 未鎖定、不在 IL/NA 的球員;欄 = 未鎖定的先發格 + 板凳格(容量 = 目前板凳人數 + 空板凳)
  權重 = 先發格:會上場者 BIG + 順位權重(2 的次方,字典序:任何組合都不會為了兩個低順位
         犧牲一個高順位)、不會上場者 0;板凳 0;守位不合 = 禁止;留在原格位 +EPS(同分不洗)
  「會上場」= adapter 判定不是 NO_GAME(沒比賽、O 類徽章 → 不排;官方確認先發的 O 照官方)
  所以先最大化上場人數(和被動換人的目標一致),人數相同再依順位。已開賽鎖定者完全不動。

與其他邏輯的關係(同一輪內):
  il_moves(先)→ 偏好排陣(取代 optimize_lineup 與 must_start_moves)→ free_out_slots(後)
  偏好排陣不會把 NO_GAME 的人排進先發(權重 0、還有會上場的人可排時一定輸);掛 O 的先發若
  沒人能補會留在原位(EPS),由 free_out_slots 在開賽前 1 小時內換出;下一輪兩邊都是 0 分,
  EPS 讓他們維持原位,不會換回來 → 不會互相打架。
"""
from __future__ import annotations

import datetime as dt
import os

import bot_state

MODES = ("passive", "active")
EPS = 1e-3


def path() -> str:
    return os.path.join(bot_state.data_dir(), "preferences.json")


def default() -> dict:
    return {"team_url": "", "order": [], "names": {}, "mode": "passive", "q_demote": False,
            "manual_lock_date_et": None, "updated_utc": ""}


def load() -> dict:
    import json
    p = path()
    d = default()
    if os.path.exists(p):
        with open(p, encoding="utf-8") as f:
            d.update(json.load(f))
    return d


def _save(d: dict) -> None:
    d["updated_utc"] = dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")
    bot_state.write_json_atomic(path(), d)


# ---------------------------------------------------------------------------
# 核心寫入函式(網頁呼叫;呼叫端持有 path()+".lock")
# ---------------------------------------------------------------------------

def set_order(team_url: str, ids: list[str], names: dict[str, str]) -> dict:
    if len(set(ids)) != len(ids):
        raise ValueError("順位清單有重複的球員")
    d = load()
    d["team_url"], d["order"] = team_url, list(ids)
    d["names"] = {**d.get("names", {}), **names}
    _save(d)
    bot_state.log_event("prefs", "上場偏好順位:" + " > ".join(d["names"].get(i, i) for i in ids[:15])
                        + (" …" if len(ids) > 15 else ""))
    return d


def set_settings(mode: str | None = None, q_demote: bool | None = None,
                 manual_lock_today: bool | None = None, today_et: str | None = None) -> dict:
    d = load()
    msgs = []
    if mode is not None:
        if mode not in MODES:
            raise ValueError("模式只能是 passive 或 active")
        if mode != d["mode"]:
            d["mode"] = mode
            msgs.append("開啟主動依順位排陣" if mode == "active" else "退回被動模式(只補洞,順位只跑影子模式)")
    if q_demote is not None and bool(q_demote) != d["q_demote"]:
        d["q_demote"] = bool(q_demote)
        msgs.append("有傷病徽章(P/Q/GTD/DTD)的人降級" if q_demote else "有傷病徽章的人照順位、不降級")
    if manual_lock_today is not None:
        new = today_et if manual_lock_today else None
        if new != d.get("manual_lock_date_et"):
            d["manual_lock_date_et"] = new
            msgs.append(f"今天({today_et} 美東)手動鎖定,不主動排陣" if manual_lock_today else "取消今天的手動鎖定")
    _save(d)
    for m in msgs:
        bot_state.log_event("prefs", m)
    return d


def active_today(d: dict, team_url: str, date_et: str) -> bool:
    return (d["mode"] == "active" and bool(d["order"]) and d.get("team_url") == team_url
            and d.get("manual_lock_date_et") != date_et)


def applies_to(d: dict, team_url: str) -> bool:
    return bool(d["order"]) and d.get("team_url") == team_url


# ---------------------------------------------------------------------------
# 排陣
# ---------------------------------------------------------------------------

def preference_assign(roster, page, now: dt.datetime, prefs: dict) -> list[str]:
    """就地改 roster 的 yahoo_slot,回傳異動說明。不合法(理論上不會)時不動並回空清單。"""
    import numpy as np
    from scipy.optimize import linear_sum_assignment
    from lineup_logic import Status
    from roster_adapter import EMPTY_SLOT_PREFIX
    inactive = ("IL", "IL+", "NA")
    tags = {yp.player_id: (yp.status_tag or "").upper() for yp in page.players}

    movers = [p for p in roster if not p.player_id.startswith(EMPTY_SLOT_PREFIX)
              and p.yahoo_slot not in inactive and not p.is_locked(now)]
    # 先發格「實例」:每個目前坐在未鎖定先發格的人(含空位合成球員)代表一格
    seats = [p for p in roster if p.yahoo_slot not in inactive + ("BN",) and not p.is_locked(now)]
    bn_cap = sum(1 for p in movers if p.yahoo_slot == "BN") + page.empty_bench
    cols = [s.yahoo_slot for s in seats] + ["BN"] * bn_cap
    if not movers or len(cols) < len(movers):
        return []

    plays = lambda p: p.mlb_info is not None and p.mlb_info.status is not Status.NO_GAME
    ranked = [i for i in prefs.get("order", [])]
    pos = {pid: k for k, pid in enumerate(ranked)}
    proj = lambda p: (p.mlb_info.expected_points or 0.0) if p.mlb_info else 0.0
    demote = lambda p: bool(prefs.get("q_demote")) and tags.get(p.player_id, "") not in ("",)
    # 有效順序:(降級層, 使用者順位;沒排的人放最後、依 Yahoo 預測分數)
    eff = sorted(movers, key=lambda p: (demote(p), p.player_id not in pos,
                                        pos.get(p.player_id, 0), -proj(p), p.player_id))
    n = len(eff)
    weight = {p.player_id: float(2 ** (n - k)) for k, p in enumerate(eff)}
    big = float(2 ** (n + 2))

    forbid = -1e12
    w = np.full((len(movers), len(cols)), forbid)
    for i, p in enumerate(movers):
        for j, slot in enumerate(cols):
            if slot == "BN":
                w[i, j] = EPS if p.yahoo_slot == "BN" else 0.0
            elif slot in p.eligible_slots:
                val = (big + weight[p.player_id]) if plays(p) else 0.0
                stay = j < len(seats) and seats[j] is p
                w[i, j] = val + (EPS if stay else 0.0)
    rows, cidx = linear_sum_assignment(-w)
    if any(w[r, c] <= forbid / 2 for r, c in zip(rows, cidx)):
        return []

    changes = []
    filled = set()
    for r, c in zip(rows, cidx):
        p, new = movers[r], cols[c]
        if c < len(seats):
            filled.add(c)
        if p.yahoo_slot != new:
            changes.append((p, p.yahoo_slot, new))
    for p, old, new in changes:
        p.yahoo_slot = new
    # 空位合成球員:他代表的那一格被真人填了,就讓他退到 BN(不會送出,只為了後續步驟一致)
    for j, s in enumerate(seats):
        if s.player_id.startswith(EMPTY_SLOT_PREFIX) and j in filled:
            s.yahoo_slot = "BN"
    rank_txt = lambda p: f"順位 {pos[p.player_id] + 1}" if p.player_id in pos else "未排序"
    return [f"{p.name}({rank_txt(p)}{'、' + tags[p.player_id] if tags.get(p.player_id) else ''}):{old} → {new}"
            for p, old, new in changes]


def starters_of(roster) -> dict[str, str]:
    """「會上場的先發」。沒比賽 / O 的人坐哪一格都是 0 分,不算差異。"""
    from lineup_logic import Status
    from roster_adapter import EMPTY_SLOT_PREFIX
    return {p.player_id: p.name for p in roster
            if not p.player_id.startswith(EMPTY_SLOT_PREFIX) and p.yahoo_slot not in ("BN", "IL", "IL+", "NA")
            and p.mlb_info is not None and p.mlb_info.status is not Status.NO_GAME}


def record_shadow(tag: str, date_et: str, passive_roster, pref_roster, moves: list[str]) -> list[str]:
    """影子模式:比較「被動模式實際結果」與「依順位會怎麼排」,存 /data/pref_shadow.json。
    差異內容和上一次不同時才寫一筆事件,避免每 10 分鐘洗版。回傳說明行。"""
    a, b = starters_of(passive_roster), starters_of(pref_roster)
    up = sorted(b[i] for i in set(b) - set(a))
    down = sorted(a[i] for i in set(a) - set(b))
    lines = []
    if up or down:
        lines.append("依順位會改成先發:" + ("、".join(up) or "無") + ";會坐板凳:" + ("、".join(down) or "無"))
    rec = {"tag": tag, "date_et": date_et, "up": up, "down": down, "moves": moves,
           "utc": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")}
    p = os.path.join(bot_state.data_dir(), "pref_shadow.json")
    try:
        import json
        old = {}
        if os.path.exists(p):
            with open(p, encoding="utf-8") as f:
                old = json.load(f)
        bot_state.write_json_atomic(p, rec)
        if (old.get("date_et"), old.get("up"), old.get("down")) != (date_et, up, down):
            bot_state.log_event("prefs", f"影子模式({date_et}):" + (lines[0] if lines else "依順位排的先發與目前相同"))
    except Exception as e:
        print(f"[警告] 影子模式紀錄寫入失敗:{e}")
    return lines
