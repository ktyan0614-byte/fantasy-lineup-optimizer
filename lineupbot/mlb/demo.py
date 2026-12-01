"""MLB 版的離線情境:原系統的模組(roster_adapter → lineup_logic → slot_allocation)照原樣執行,
只把「連網的邊界」(MLB Stats API 的查詢)換成情境資料。

球員是公開的 MLB 球員;陣容取自技術報告 §1.4(作者某晚的實際陣容),打線、比賽與時間是模擬的。
"""
from __future__ import annotations

import contextlib
import datetime as dt

from . import mlb_data, roster_adapter
from .lineup_logic import evaluate_starter, optimize_lineup
from .mlb_data import GameInfo, normalize_name
from .slot_allocation import optimal_slot_allocation
from .yahoo_types import RosterPage, YahooRosterPlayer

NOW = dt.datetime(2026, 7, 9, 21, 0, tzinfo=dt.timezone.utc)      # 美東 17:00,打線陸續公布
FIRST_PITCH = NOW + dt.timedelta(hours=2, minutes=10)

# 技術報告 §1.4 的陣容:(名字, 網站球隊縮寫, 合格守位, 目前格位)
ROSTER_14 = [
    ("Gabriel Moreno",    "ARI", ["C"],              "C"),
    ("Kyle Schwarber",    "PHI", ["1B", "OF"],       "1B"),
    ("Luis García Jr.",   "WSH", ["1B", "2B"],       "2B"),
    ("Zack Gelof",        "ATH", ["2B", "3B", "OF"], "3B"),
    ("Mookie Betts",      "LAD", ["SS"],             "SS"),
    ("Mike Trout",        "LAA", ["OF"],             "OF"),
    ("Jake Bauers",       "MIL", ["1B", "OF"],       "OF"),
    ("Teoscar Hernández", "LAD", ["OF"],             "OF"),
    ("Jake McCarthy",     "ARI", ["OF"],             "Util"),
    ("Carter Jensen",     "KC",  ["C"],              "Util"),
    ("Bo Bichette",       "TOR", ["3B", "SS"],       "BN"),
    ("Jac Caglianone",    "KC",  ["1B", "OF"],       "BN"),
]
MATCHUPS = [("AZ", "PHI"), ("WSH", "ATH"), ("LAD", "LAA"), ("MIL", "KC"), ("TOR", "NYY")]
TEAM_OF = {"ARI": "AZ"}


def _page(rows) -> RosterPage:
    players = []
    for i, (name, team, elig, slot) in enumerate(rows):
        players.append(YahooRosterPlayer(f"m{i:02d}", name, slot, elig + ["Util", "BN"], mlb_team=team,
                                         display_positions=list(elig)))
    return RosterPage(players)


def _games(benched: set[str], abbreviated: dict[str, str] | None = None) -> list[GameInfo]:
    """每隊一場,打線全部已公布;benched 裡的人不在打線(其餘照順序排進打線)。
    abbreviated:打線上用的是全名,但網站上顯示縮寫名(模擬徽章縮寫事故)。"""
    by_team: dict[str, list[str]] = {}
    for name, team, _e, _s in ROSTER_14:
        if name not in benched:
            by_team.setdefault(TEAM_OF.get(team, team), []).append(name)
    games = []
    for k, (away, home) in enumerate(MATCHUPS):
        lineups = {t: [(n, j + 1) for j, n in enumerate(by_team.get(t, []) + [f"Teammate {t} {x}" for x in range(9)])][:9]
                   for t in (away, home)}
        games.append(GameInfo(700000 + k, FIRST_PITCH, home, away, None, None, True, True, lineups))
    return games


@contextlib.contextmanager
def offline():
    """把 MLB Stats API 的查詢換成離線版本(情境內的球員一律查得到、沒有 platoon / opener 資料)。"""
    known = {normalize_name(n) for n, *_ in ROSTER_14}
    saved = {k: getattr(roster_adapter, k) for k in
             ("fetch_opener_teams", "fetch_pitcher_roles", "fetch_platoon_profiles",
              "probable_pitcher_hand", "lookup_player")}
    saved_md = mlb_data.lookup_player
    fake_lookup = (lambda name, season, team=None:
                   {"id": 1, "fullName": name} if normalize_name(name) in known else None)
    roster_adapter.fetch_opener_teams = lambda games, season: set()
    roster_adapter.fetch_pitcher_roles = lambda players, season: {}
    roster_adapter.fetch_platoon_profiles = lambda players, season: {}
    roster_adapter.probable_pitcher_hand = lambda team, games, season: None
    roster_adapter.lookup_player = fake_lookup
    mlb_data.lookup_player = fake_lookup
    try:
        yield
    finally:
        for k, v in saved.items():
            setattr(roster_adapter, k, v)
        mlb_data.lookup_player = saved_md


SCENARIOS = {
    "two_holes": {
        "title": "技術報告 §1.4:2B 與 C 同時出洞",
        "summary": "Luis García Jr.(2B)與 Gabriel Moreno(C)都不在官方打線;板凳兩人都不能直接打 2B 或 C。",
        "expect": "貪婪法(只找板凳直接合格者)一個洞都補不了。原程式逐洞處理:第 1 輪以 C ← Jensen(Util→C)"
                  "← Bichette(BN→Util)補 C;第 2 輪(15 分鐘後)Bichette 已是先發可當橋,以三段鏈 2B ← Gelof(3B→2B)"
                  "← Bichette(Util→3B)← Caglianone(BN→Util)補 2B;第 3 輪不再異動",
        "benched": {"Luis García Jr.", "Gabriel Moreno"},
    },
    "all_playing": {
        "title": "全員都在打線:只防守、不升級",
        "summary": "打線公布,先發者都在裡面。",
        "expect": "不做任何異動(健康的先發不動,不洗交易)",
        "benched": set(),
    },
}


def run(name: str, rounds: int = 1) -> dict:
    """跑 rounds 輪(每輪間隔 15 分鐘,同原系統的檢查頻率)。"""
    sc = SCENARIOS[name]
    page = _page(ROSTER_14)
    games = _games(sc["benched"])
    with offline():
        roster = roster_adapter.convert_roster(page, games)
    before = {p.player_id: p.yahoo_slot for p in roster}
    severities = {p.name: evaluate_starter(p).name for p in roster if not p.is_bench_slot()}
    actions = []
    for i in range(rounds):
        acts = optimize_lineup(roster, NOW + dt.timedelta(minutes=15 * i))
        actions += [f"第 {i + 1} 輪:{a!r}" for a in acts] or [f"第 {i + 1} 輪:不需要異動"]
    after = {p.player_id: p.yahoo_slot for p in roster}
    moved = [(p.name, before[p.player_id], after[p.player_id]) for p in roster
             if before[p.player_id] != after[p.player_id]]
    return {"scenario": sc, "severity": severities, "actions": actions,
            "moved": moved, "roster": roster}


def preposition_demo() -> list:
    """賽前排位(匈牙利指派):用原模組自帶的範例(見 slot_allocation 的自我測試)。"""
    from .lineup_logic import MLBInfo, RosterPlayer, Status
    game = lambda h: dt.datetime(2026, 7, 9, h, 0, tzinfo=dt.timezone.utc)
    starters = [
        RosterPlayer("a", "近期常被輪休的強打", "AAA", "OF", ["OF", "Util"],
                     MLBInfo(Status.TBD, game_start_utc=game(23), historical_start_rate=0.75)),
        RosterPlayer("b", "天天先發的老將", "BBB", "Util", ["OF", "Util"],
                     MLBInfo(Status.TBD, game_start_utc=game(23), historical_start_rate=0.95)),
    ]
    bench = [RosterPlayer("c", "板凳外野手", "CCC", "BN", ["OF", "Util"], MLBInfo(Status.TBD, game_start_utc=game(23))),
             RosterPlayer("d", "板凳一壘手", "DDD", "BN", ["1B", "Util"], MLBInfo(Status.TBD, game_start_utc=game(23)))]
    return optimal_slot_allocation(starters, bench, ["OF", "Util"])
