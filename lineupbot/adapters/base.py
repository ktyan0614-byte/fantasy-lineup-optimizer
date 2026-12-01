"""轉接層介面:所有「跟聯盟網站互動」的地方都只透過這個介面。

展示版只附 MockYahoo(adapters/mock.py,記憶體內的虛構聯盟)。實際部署時的實作
(讀網頁表單、送出異動)刻意不公開,見 README「刻意拿掉的部分」。

介面設計反映了實戰學到的事:
- 狀態要從「球員列表的狀態欄」讀(FA / W (到期日) / 擁有者),不能從 add 表單推斷:
  實測 add 表單對別隊擁有的球員也照樣顯示 —— 所以 player_status() 與 open_add_form() 分開
- add 表單要回報它實際是哪一種交易(一般 add 或 waiver claim):兩種表單外觀幾乎相同,
  這是防止誤送 waiver claim 的第二道防線
- 送出後一律重讀陣容驗證:網站對不合法的異動照樣回成功,只是不套用
"""
from __future__ import annotations

import datetime as dt
from dataclasses import dataclass, field
from typing import Protocol

from ..model import Roster


@dataclass
class PlayerStatus:
    id: str
    name: str
    team: str
    status: str                          # "FA" / "W (Dec 1)" / 擁有者隊名
    waiver_until: dt.datetime | None = None
    eligible: list[str] = field(default_factory=list)
    tag: str = ""
    projection: float = 0.0
    tipoff: dt.datetime | None = None


@dataclass
class AddForm:
    player_id: str                       # 要 add 的球員
    form_kind: str                       # 這張表單實際是哪種交易:"add"(一般 add)或 "claim"(waiver claim)
    droppable: set[str]                  # 網站允許 drop 的球員(不可 drop 的人不在裡面)


@dataclass
class Submit:
    """送出的回應。confirm 不為 None 代表網站要求再確認一次(要再送一次才生效),
    內容是抽象的 {"kind": "add" | "claim" | "drop", "add_id": ..., "drop_id": ...}。"""
    accepted: bool
    message: str = ""
    confirm: dict | None = None


class LeagueAdapter(Protocol):
    def now(self) -> dt.datetime: ...
    def roster(self) -> Roster: ...
    def player_status(self, player_id: str) -> PlayerStatus | None: ...
    def available(self, limit: int = 100) -> list[PlayerStatus]: ...
    def weekly_adds(self) -> tuple[int, int]: ...
    def open_add_form(self, add_id: str) -> AddForm: ...
    def submit_add_drop(self, add_id: str, drop_id: str, confirm: dict | None = None) -> Submit: ...
    def droppable(self) -> set[str]: ...
    def submit_drop(self, drop_id: str, confirm: dict | None = None) -> Submit: ...
    def submit_lineup(self, changes: dict[str, str]) -> Submit: ...
