"""Demo 情境:每個情境都是一個虛構聯盟的狀態 + 預先登記的預約 / watch / 順位。

所有球員、球隊、隊名都是虛構的,與任何真實聯盟無關。
"""
from __future__ import annotations

import datetime as dt
import os
import shutil

from .adapters.base import PlayerStatus
from .adapters.mock import MockYahoo
from .flows import il_watch, lineup, reserve
from .model import Player, Roster
from .safety import Store

START = dt.datetime(2026, 1, 15, 20, 0, tzinfo=dt.timezone.utc)   # 美東 15:00,晚場開賽前

# (id, 名字, 球隊, 可坐格位, 目前格位, 開賽(分鐘後;None=今天沒比賽), 預測分數, 徽章, 可放 IL)
BASE = [
    ("p01", "Avery Stone",   "AST", ["PG", "G", "Util"],              "PG",   240, 42.0, "", False),
    ("p02", "Blake Rivers",  "BLZ", ["SG", "G", "Util"],              "SG",   270, 31.5, "", False),
    ("p03", "Casey Morrow",  "CMT", ["PG", "SG", "G", "Util"],        "G",    None, 28.0, "", False),
    ("p04", "Dana Quill",    "DRG", ["SF", "F", "Util"],              "SF",   300, 33.0, "", False),
    ("p05", "Emery Vance",   "ECL", ["PF", "F", "C", "Util"],         "PF",   240, 37.5, "", False),
    ("p06", "Finley Hart",   "FLM", ["SF", "PF", "F", "Util"],        "F",    330, 29.0, "", False),
    ("p07", "Gray Holloway", "GLD", ["C", "Util"],                    "C",    270, 35.0, "", False),
    ("p08", "Harper Lake",   "HRB", ["PF", "C", "F", "Util"],         "C",    None, 26.5, "", False),
    ("p09", "Indy Marsh",    "ION", ["SG", "SF", "G", "F", "Util"],   "Util", 300, 30.0, "", False),
    ("p10", "Jules Kerr",    "JET", ["PG", "SG", "G", "Util"],        "Util", None, 24.0, "", False),
    ("p11", "Kai Brooks",    "AST", ["C", "Util"],                    "BN",   240, 22.0, "", False),
    ("p12", "Lane Ortiz",    "BLZ", ["SG", "SF", "G", "F", "Util"],   "BN",   270, 25.0, "", False),
    ("p13", "Morgan Pike",   "CMT", ["PG", "G", "Util"],              "BN",   None, 18.0, "", False),
    ("p14", "Nico Vale",     "DRG", ["SF", "PF", "F", "Util"],        "IL",   300, 44.0, "", True),
    ("p15", "Oakley Reed",   "ECL", ["PG", "SG", "G", "Util"],        "IL",   240, 21.0, "O", True),
]

FREE = [
    # (id, 名字, 球隊, 可坐格位, 狀態, waiver 到期(分鐘後), 到期結果, 預測分數, 開賽)
    ("f01", "Quinn Archer",  "FLM", ["SG", "SF", "G", "F", "Util"], "W (Jan 15)", 20, "FA",          27.0, 330),
    ("f02", "Rowan Ellis",   "GLD", ["PF", "C", "F", "Util"],       "W (Jan 15)", 20, "Rival Team 3", 26.0, 270),
    ("f03", "Sage Whitfield", "HRB", ["PG", "SG", "G", "Util"],     "FA",         None, "FA",        23.0, 300),
    ("f04", "Tatum Rowe",    "ION", ["SF", "F", "Util"],            "FA",         None, "FA",        22.5, 300),
    ("f05", "Uri Calloway",  "JET", ["C", "Util"],                  "FA",         None, "FA",        21.0, 240),
    ("f06", "Vesper Lin",    "AST", ["PG", "G", "Util"],            "FA",         None, "FA",        20.0, 240),
]


def _roster(edit=None) -> Roster:
    ps = []
    for pid, name, team, elig, slot, tip, proj, tag, il in BASE:
        ps.append(Player(pid, name, team, list(elig), slot, tag=tag, projection=proj, il_eligible=il,
                         tipoff=START + dt.timedelta(minutes=tip) if tip is not None else None))
    r = Roster(ps)
    if edit:
        edit(r)
    return r


def _pool(fake_claim: set[str] = frozenset()) -> dict:
    pool = {}
    for pid, name, team, elig, st, until, outcome, proj, tip in FREE:
        pool[pid] = {"status": PlayerStatus(pid, name, team, st,
                                            waiver_until=START + dt.timedelta(minutes=until) if until else None,
                                            eligible=list(elig), projection=proj,
                                            tipoff=START + dt.timedelta(minutes=tip)),
                     "outcome": outcome, "fake_claim": pid in fake_claim}
    return pool


def _set(r: Roster, pid: str, **kw) -> None:
    p = r.by_id(pid)
    for k, v in kw.items():
        if k == "tip":
            p.tipoff = START + dt.timedelta(minutes=v) if v is not None else None
        else:
            setattr(p, k, v)


SCENARIOS = {
    "il_return": {
        "title": "主力傷癒歸隊、名單滿員",
        "summary": "Nico Vale 在 IL、徽章已拿掉、今晚有比賽;現役 13 人全滿。預先登記的 watch:"
                   "依序考慮 drop Morgan Pike、Kai Brooks。",
        "expect": "預檢通過 → 模擬「drop 後啟用」合法 → drop Morgan Pike → Nico 從 IL 拉回並排上先發 → 重讀驗證",
    },
    "il_return_fail": {
        "title": "drop 成功但啟用失敗(故障注入)",
        "summary": "同上,但網站對「移出 IL」回成功卻沒有套用。",
        "expect": "drop 已生效、啟用重試一次仍失敗 → review(結束碼 3),請人工確認;不會再 drop 第二個人",
    },
    "crowded": {
        "title": "同一天 13 人搶 10 格",
        "summary": "今天每個人都有比賽。你把板凳的 Lane Ortiz、Kai Brooks 排在順位前面,先發的 Jules Kerr、"
                   "Harper Lake 排在最後。",
        "expect": "被動模式:陣容不動(大家都會上場);影子模式顯示依順位會換誰。切到主動模式後依順位重排,"
                  "但守位限制下,上場人數最多永遠優先",
    },
    "waiver_clears": {
        "title": "waiver 到期,沒人申請 → 變成自由球員",
        "summary": "預約:Quinn Archer 變成 FA 時 add,同時 drop Morgan Pike。目前他還在 waiver(20 分鐘後到期)。",
        "expect": "現在:等待,不送出任何東西(絕不送 waiver claim)。快轉 30 分鐘 → 狀態變 FA → 兩道防線通過 → 同一筆交易 add+drop",
    },
    "waiver_claimed": {
        "title": "waiver 到期,被別隊撿走",
        "summary": "預約:Rowan Ellis 變成 FA 時 add,drop Morgan Pike。到期時他被另一隊用順位申請走了。",
        "expect": "快轉 30 分鐘 → 狀態欄變成別隊名稱 → failed,通知一次,不再重試",
    },
    "fake_fa": {
        "title": "狀態寫 FA,但表單其實是 waiver claim",
        "summary": "Sage Whitfield 的狀態欄顯示 FA,但 add 表單實際上是 waiver claim(模擬網站資料不一致)。",
        "expect": "防線 1 通過、防線 2 擋下 → failed,不送出 —— 程式不可能用掉 waiver 順位",
    },
    "out_starter": {
        "title": "掛 O 的先發:開賽前 1 小時內才換出",
        "summary": "先發 Dana Quill 掛 O,90 分鐘後開賽;板凳沒有能補 SF 又有比賽的人。",
        "expect": "現在:不動(可能升級)。快轉 40 分鐘進入 1 小時窗口 → 跟板凳「今天沒比賽」的人互換,保住格位不被鎖死",
    },
    "breaker": {
        "title": "熔斷:24 小時內自動 drop 上限 2 人",
        "summary": "同時有 3 筆到期的預約,各自會 drop 一人。",
        "expect": "前 2 筆執行,第 3 筆 blocked 並通知 —— 防止程式或網站異常時連續丟人",
    },
    "crash_recovery": {
        "title": "送出後連線中斷:冪等恢復",
        "summary": "預約 add Tatum Rowe / drop Morgan Pike。送出後、收到回應前連線中斷(網站其實已套用)。",
        "expect": "第一輪:狀態停在 submitting、回報錯誤。第二輪:看到 submitting 絕不重送,只重讀陣容 → 確認生效 → done",
    },
}


def build(name: str, data_dir: str) -> MockYahoo:
    """建立情境:回傳 MockYahoo,並把預先登記的資料寫進 data_dir(會先清空)。"""
    if name not in SCENARIOS:
        raise KeyError(name)
    shutil.rmtree(data_dir, ignore_errors=True)
    os.makedirs(data_dir, exist_ok=True)
    store = Store(data_dir)
    faults: set[str] = set()
    fake: set[str] = set()
    edit = None

    if name == "crowded":
        def edit(r):
            for pid in ("p03", "p08", "p10", "p13"):
                _set(r, pid, tip=360)
    elif name == "out_starter":
        def edit(r):
            _set(r, "p04", tag="O", tip=90)
            for pid in ("p11", "p12", "p13"):
                _set(r, pid, tip=None)
    elif name == "il_return_fail":
        faults.add("activation_ignored")
    elif name == "fake_fa":
        fake.add("f03")
    elif name == "crash_recovery":
        faults.add("crash_after_add")

    ad = MockYahoo(_roster(edit), _pool(fake), START, faults=faults)

    if name in ("il_return", "il_return_fail"):
        il_watch.create(store, ad, "p14", ["p13", "p11"])
    elif name == "crowded":
        order = ["p01", "p12", "p11", "p05", "p07", "p04", "p02", "p09", "p06", "p03", "p13", "p10", "p08"]
        lineup.save_prefs(store, ad.now(), order=order)
    elif name == "waiver_clears":
        reserve.create(store, ad, "f01", "p13", earliest=ad.now())
    elif name == "waiver_claimed":
        reserve.create(store, ad, "f02", "p13", earliest=ad.now())
    elif name == "fake_fa":
        reserve.create(store, ad, "f03", "p13")
    elif name == "breaker":
        reserve.create(store, ad, "f03", "p13")
        reserve.create(store, ad, "f04", "p12")
        reserve.create(store, ad, "f05", "p11")
    elif name == "crash_recovery":
        reserve.create(store, ad, "f04", "p13")
    store.log("demo", f"載入情境:{SCENARIOS[name]['title']}", now=ad.now())
    return ad
