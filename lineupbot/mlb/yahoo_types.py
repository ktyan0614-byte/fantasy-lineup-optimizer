"""從網站陣容頁解析出來的原始資料結構(只有資料結構)。

原系統的 yahoo_client.py 負責解析陣容頁的 HTML 表單並送出異動;展示版刻意不收錄
那部分(見 README「展示版的範圍」),只保留 roster_adapter 需要的兩個資料結構。
"""
from __future__ import annotations

from dataclasses import dataclass, field


@dataclass
class YahooRosterPlayer:
    player_id: str
    name: str
    current_position: str          # 目前佔的 slot,例如 '3B', 'BN', 'IL'
    eligible_positions: list[str]  # 這個人在網站上合法可佔的 slot
    mlb_team: str | None = None            # 網站顯示的球隊縮寫,例如 'ATL'(IL 球員可能解析不到)
    display_positions: list[str] = field(default_factory=list)  # 真實守位,例如 ['1B','3B'] 或 ['SP','RP']
    injury_status: str | None = None       # 'DTD' / 'IL10' / 'IL60' / 'NA',健康就是 None
    # 網站的「今日預測得分」(只有預測檢視才有值;一般檢視同一欄是實得分數,不能混用)
    proj_points: float | None = None
    status_tag: str | None = None          # 名字旁的傷病徽章原文(NBA 用)
    game_status: str | None = None         # 當天比賽的顯示文字(NBA 用)


@dataclass
class RosterPage:
    players: list[YahooRosterPlayer]
    empty_slots: list[str] = field(default_factory=list)
    empty_bench: int = 0
