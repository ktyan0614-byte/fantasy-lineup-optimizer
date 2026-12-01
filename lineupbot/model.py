"""資料模型:球員、陣容、出賽狀態判定。

與任何特定網站無關 —— 轉接層(adapters/)負責把外部資料轉成這裡的結構。
"""
from __future__ import annotations

import datetime as dt
from dataclasses import dataclass, field
from enum import Enum

# 一般 NBA 每日聯盟的格位(10 先發 + 3 板凳 + IL)
STARTING_SLOTS = ["PG", "SG", "G", "SF", "PF", "F", "C", "C", "Util", "Util"]
BENCH = "BN"
INACTIVE = ("IL", "IL+", "NA")

# 傷病徽章語意
OUT_TAGS = {"O", "INJ", "OFS", "SUSP", "NA"}        # 確定缺陣
QUESTIONABLE = {"P": 0.5, "Q": 0.5, "GTD": 0.5, "DTD": 0.5, "D": 0.1}


class Status(Enum):
    NO_GAME = "今天沒比賽"
    OUT = "確定缺陣"
    STARTER = "官方確認先發"
    WATCH = "高風險觀察"
    LIKELY = "應會上場"


@dataclass
class Player:
    id: str
    name: str
    team: str
    eligible: list[str]                  # 可以坐的格位(不含 BN/IL,BN 一律可坐)
    slot: str                            # 目前格位
    tag: str = ""                        # 傷病徽章
    tipoff: dt.datetime | None = None    # 今天比賽的開賽時間(UTC);None = 今天沒比賽
    projection: float = 0.0              # 今日預測分數
    official: str | None = None          # 官方先發名單:'Confirmed' / 'Expected' / None
    il_eligible: bool = False            # 可放 IL 格

    def has_game(self) -> bool:
        return self.tipoff is not None

    def is_locked(self, now: dt.datetime) -> bool:
        """開賽即鎖定:之後不能移動。"""
        return self.tipoff is not None and now >= self.tipoff

    def can_sit(self, slot: str) -> bool:
        if slot == BENCH:
            return True
        if slot in INACTIVE:
            return self.il_eligible
        return slot in self.eligible


def status_of(p: Player) -> Status:
    """出賽狀態。優先順序:官方名單 > 傷病徽章 > 先驗(與實際系統相同)。

    - 官方確認先發 → 不管徽章(包括 O)都算上場:徽章常落後於官方名單
    - 徽章 O 但官方「預估」先發 → 兩個資料源矛盾,先觀察,不換
    """
    tag = (p.tag or "").upper()
    if not p.has_game():
        return Status.NO_GAME
    if p.official == "Confirmed":
        return Status.STARTER
    if tag in OUT_TAGS:
        return Status.WATCH if p.official == "Expected" else Status.OUT
    if tag:
        return Status.WATCH
    return Status.LIKELY


def plays(p: Player) -> bool:
    return status_of(p) not in (Status.NO_GAME, Status.OUT)


def play_prob(p: Player) -> float:
    st = status_of(p)
    if st in (Status.NO_GAME, Status.OUT):
        return 0.0
    if st == Status.STARTER:
        return 1.0
    if st == Status.WATCH:
        tag = (p.tag or "").upper()
        return QUESTIONABLE.get(tag, 0.5)
    return 0.9


def score(p: Player) -> float:
    """期望分數 = 出賽機率 × 預測分數(預測為 0 時給極小值,保留「會上場」的排序意義)。"""
    return play_prob(p) * max(p.projection, 0.01)


@dataclass
class Roster:
    players: list[Player]
    slots: list[str] = field(default_factory=lambda: list(STARTING_SLOTS))
    bench_size: int = 3
    il_size: int = 2

    def by_id(self, pid: str) -> Player | None:
        return next((p for p in self.players if p.id == pid), None)

    def starters(self) -> list[Player]:
        return [p for p in self.players if p.slot not in (BENCH,) + INACTIVE]

    def bench(self) -> list[Player]:
        return [p for p in self.players if p.slot == BENCH]

    def empty_slots(self) -> list[str]:
        """沒有人坐的先發格(依 slots 範本扣掉已坐的)。"""
        left = list(self.slots)
        for p in self.starters():
            if p.slot in left:
                left.remove(p.slot)
        return left

    def empty_bench(self) -> int:
        return self.bench_size - len(self.bench())

    def active_count(self) -> int:
        return len([p for p in self.players if p.slot not in INACTIVE])

    def is_full(self) -> bool:
        return self.active_count() >= len(self.slots) + self.bench_size

    def validate(self) -> list[str]:
        """陣容是否合法(格位數量、資格)。回傳問題清單,空 = 合法。"""
        errs = []
        from collections import Counter
        need = Counter(self.slots)
        have = Counter(p.slot for p in self.starters())
        for s, n in have.items():
            if n > need.get(s, 0):
                errs.append(f"{s} 超額({n}/{need.get(s, 0)})")
        if len(self.bench()) > self.bench_size:
            errs.append(f"板凳超額({len(self.bench())}/{self.bench_size})")
        if len([p for p in self.players if p.slot in INACTIVE]) > self.il_size:
            errs.append("IL 超額")
        for p in self.players:
            if not p.can_sit(p.slot):
                errs.append(f"{p.name} 不能坐 {p.slot}")
        return errs

    def snapshot(self) -> dict[str, str]:
        return {p.id: p.slot for p in self.players}

    def copy(self) -> "Roster":
        import copy
        return copy.deepcopy(self)
