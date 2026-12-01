"""MockYahoo:記憶體內的虛構聯盟,讓所有邏輯與網頁在沒有任何帳號的情況下完整運作。

- 模擬時鐘:advance(minutes) 快轉,開賽即鎖定、waiver 到期依情境結果變 FA 或被別隊撿走
- 行為模仿真實網站的「坑」:對不合法 / 已鎖定的異動照樣回成功但不套用;waiver 球員的
  add 表單外觀與一般 add 幾乎相同(以 form_kind 區分);不可 drop 的球員不出現在可 drop 名單
- 故障注入(faults):確認頁、送出後連線中斷、啟用被忽略、偽裝成 FA 的 claim 表單
所有資料都是虛構的(球員、球隊、隊名)。
"""
from __future__ import annotations

import copy
import datetime as dt

from ..model import BENCH, INACTIVE, Player, Roster
from .base import AddForm, PlayerStatus, Submit


class SimulatedCrash(ConnectionError):
    """送出後、收到回應前連線中斷(網站其實已經套用)。"""


class MockYahoo:
    def __init__(self, roster: Roster, pool: dict[str, dict], start: dt.datetime,
                 weekly: tuple[int, int] = (0, 4), undroppable: set[str] = frozenset(),
                 faults: set[str] = frozenset(), team_name: str = "Demo Team"):
        self._roster = roster
        self._pool = pool            # id → {"status": PlayerStatus, "outcome": "FA" | 隊名, "fake_claim": bool}
        self._now = start
        self._adds = list(weekly)
        self.undroppable = set(undroppable)
        self.faults = set(faults)
        self.team_name = team_name
        self.calls: list[str] = []   # 送出紀錄(測試與網頁用)

    # ---- 時鐘 ----
    def now(self) -> dt.datetime:
        return self._now

    def advance(self, minutes: int) -> None:
        self._now += dt.timedelta(minutes=minutes)

    # ---- 讀取 ----
    def roster(self) -> Roster:
        return copy.deepcopy(self._roster)

    def _resolve(self, pid: str) -> PlayerStatus | None:
        rec = self._pool.get(pid)
        if rec is None:
            return None
        st: PlayerStatus = rec["status"]
        if st.status.startswith("W") and st.waiver_until and self._now >= st.waiver_until:
            st.status = rec.get("outcome", "FA")
            st.waiver_until = None
        return st

    def player_status(self, player_id: str) -> PlayerStatus | None:
        if self._roster.by_id(player_id):
            p = self._roster.by_id(player_id)
            return PlayerStatus(p.id, p.name, p.team, self.team_name, eligible=p.eligible, tag=p.tag)
        st = self._resolve(player_id)
        return copy.copy(st) if st else None

    def available(self, limit: int = 100) -> list[PlayerStatus]:
        out = []
        for pid in self._pool:
            st = self._resolve(pid)
            if st and (st.status == "FA" or st.status.startswith("W")):
                out.append(copy.copy(st))
        return sorted(out, key=lambda s: -s.projection)[:limit]

    def weekly_adds(self) -> tuple[int, int]:
        return self._adds[0], self._adds[1]

    def droppable(self) -> set[str]:
        return {p.id for p in self._roster.players if p.id not in self.undroppable}

    def open_add_form(self, add_id: str) -> AddForm:
        rec = self._pool.get(add_id)
        st = self._resolve(add_id)
        # 真實網站的坑:別隊擁有的球員也顯示正常 add 表單 —— 所以不能拿表單判斷狀態
        claim = bool(st and st.status.startswith("W")) or bool(rec and rec.get("fake_claim"))
        return AddForm(add_id, "claim" if claim else "add", self.droppable())

    # ---- 送出 ----
    def submit_add_drop(self, add_id: str, drop_id: str, confirm: dict | None = None) -> Submit:
        self.calls.append(f"add_drop {add_id}/{drop_id}{' (confirm)' if confirm else ''}")
        if "add_confirm_page" in self.faults and confirm is None:
            return Submit(True, "請確認這筆交易", confirm={"kind": "add", "add_id": add_id, "drop_id": drop_id})
        st = self._resolve(add_id)
        y = self._roster.by_id(drop_id)
        if st is None or st.status != "FA":
            return Submit(True, "已建立 waiver claim(展示用:真實流程絕不會走到這裡)")
        if y is None or drop_id in self.undroppable or self._adds[0] >= self._adds[1]:
            return Submit(True, "異動不合法,未套用")              # 網站照樣回成功
        self._apply_add_drop(add_id, drop_id)
        if "crash_after_add" in self.faults:
            self.faults.discard("crash_after_add")
            raise SimulatedCrash("送出後連線中斷")
        return Submit(True, "交易完成")

    def _apply_add_drop(self, add_id: str, drop_id: str) -> None:
        st = self._pool.pop(add_id)["status"]
        y = self._roster.by_id(drop_id)
        self._roster.players.remove(y)
        self._to_waivers(y)
        slot = y.slot if y.slot == BENCH else BENCH
        self._roster.players.append(Player(st.id, st.name, st.team, list(st.eligible), slot,
                                           tag=st.tag, projection=st.projection,
                                           tipoff=st.tipoff))
        self._adds[0] += 1

    def _to_waivers(self, p: Player) -> None:
        self._pool[p.id] = {"status": PlayerStatus(p.id, p.name, p.team, "W (2 days)",
                                                   waiver_until=self._now + dt.timedelta(days=2),
                                                   eligible=list(p.eligible), projection=p.projection,
                                                   tipoff=p.tipoff),
                            "outcome": "FA"}

    def submit_drop(self, drop_id: str, confirm: dict | None = None) -> Submit:
        self.calls.append(f"drop {drop_id}{' (confirm)' if confirm else ''}")
        if "drop_confirm_page" in self.faults and confirm is None:
            return Submit(True, "確定要 drop?", confirm={"kind": "drop", "drop_id": drop_id})
        y = self._roster.by_id(drop_id)
        if y is None or drop_id in self.undroppable:
            return Submit(True, "異動不合法,未套用")
        self._roster.players.remove(y)
        self._to_waivers(y)
        return Submit(True, "已 drop")

    def submit_lineup(self, changes: dict[str, str]) -> Submit:
        self.calls.append("lineup " + ",".join(f"{k}:{v}" for k, v in sorted(changes.items())))
        trial = copy.deepcopy(self._roster)
        for pid, slot in changes.items():
            p = trial.by_id(pid)
            if p is None or p.is_locked(self._now):
                return Submit(True, "含已鎖定或不存在的球員,未套用")
            if "activation_ignored" in self.faults and p.slot in INACTIVE and slot not in INACTIVE:
                return Submit(True, "(故障注入)網站回成功但沒有套用")
            p.slot = slot
        if trial.validate():
            return Submit(True, "陣容不合法,未套用:" + ";".join(trial.validate()))
        self._roster = trial
        return Submit(True, "陣容已更新")
