"""一輪排程(實際部署時每 10 分鐘一次):PAUSE → IL watch → 排陣 → 預約 add/drop。

結束碼(給排程器推播用):0 無事/等待/成功、1 失敗或新出現 blocked、3 結果不明需人工確認。
"""
from __future__ import annotations

from ..adapters.base import LeagueAdapter
from ..safety import Store
from . import il_watch, lineup, reserve
from .common import card


def run(store: Store, ad: LeagueAdapter, really: bool) -> dict:
    if really and store.paused():
        c = card("pause", "pause", "自動化已暫停")
        c["outcome"] = "skip"
        c["lines"] = ["/data/PAUSE 存在:這一輪不送出任何變更(dry-run 不受影響)"]
        return {"cards": [c], "code": 0, "really": really}
    cards, code = [], 0
    for fn in (lambda: il_watch.process(store, ad, really),
               lambda: lineup.run_round(store, ad, really),
               lambda: reserve.process(store, ad, really)):
        try:
            cs, k = fn()
        except BlockingIOError as e:
            c = card("system", "lock", "略過")
            c["outcome"], c["lines"] = "skip", [str(e)]
            cs, k = [c], 0
        cards += cs
        code = max(code, k)
    return {"cards": cards, "code": code, "really": really}
