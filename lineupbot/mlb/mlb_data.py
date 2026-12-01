"""
mlb_data.py
================================================================
從 MLB 官方 Stats API 抓當天賽程、確認打線、先發投手,轉換成
lineup_logic.py 看得懂的 MLBInfo 物件。

注意:這支檔案在這個沙盒環境沒辦法直接測試(網路白名單沒開放
statsapi.mlb.com),邏輯是照 MLB Stats API 目前公開、大家常用的
schema 寫的,拿到你自己電腦或 GitHub Actions 上第一次跑時,
務必先用 --debug 模式印出原始 JSON,確認欄位路徑跟這裡假設的
一致(API 沒有正式公開文件,schema 偶爾會有細節出入)。
"""

from __future__ import annotations

import datetime as dt
import unicodedata
from dataclasses import dataclass

import requests

from .lineup_logic import MLBInfo, Status

SCHEDULE_URL = "https://statsapi.mlb.com/api/v1/schedule"
PLAYERS_URL = "https://statsapi.mlb.com/api/v1/sports/1/players"
PEOPLE_URL = "https://statsapi.mlb.com/api/v1/people"
TEAMS_URL = "https://statsapi.mlb.com/api/v1/teams"

# 世代後綴不參與姓名比對:Yahoo 跟 MLB 有時一邊寫 Jr. 一邊不寫
_NAME_SUFFIXES = {"jr", "sr", "ii", "iii", "iv", "v"}


def normalize_name(name: str) -> str:
    """姓名正規化後再比對:去重音(Díaz→Diaz)、去大小寫、去句點、
    去世代後綴(Jr./II)。Yahoo 跟 MLB Stats API 的姓名字串在這些
    細節上經常不一致,完全比對會漏抓。

    後綴只從『結尾』剝除 —— 開頭的單字母是名字縮寫,不是世代後綴。
    (實例:Yahoo 在球員掛 DTD 徽章時會把名字縮寫成 'V. Guerrero Jr.',
    若把開頭的 'V' 當成羅馬數字五剝掉,整個名字只剩 'guerrero',
    會比對不到 MLB 的 'Vladimir Guerrero Jr.' 而誤判成不在打線裡。)"""
    s = unicodedata.normalize("NFKD", name)
    s = "".join(c for c in s if not unicodedata.combining(c))
    parts = s.replace(".", " ").lower().split()
    while len(parts) > 1 and parts[-1] in _NAME_SUFFIXES:
        parts.pop()
    return " ".join(parts)


def names_match(a: str, b: str) -> bool:
    """兩個姓名是否指同一人,容忍『名字被縮寫成首字母』。

    Yahoo 的陣容頁在球員掛狀態徽章(DTD 等)時會把名字縮寫
    ('V. Guerrero Jr.'),但 MLB API 一律是全名。規則:姓必須完全
    相同;名只要有一邊是單字母,就比對首字母是否一致。
    """
    na, nb = normalize_name(a).split(), normalize_name(b).split()
    if not na or not nb:
        return False
    if na == nb:
        return True
    if na[-1] != nb[-1]:
        return False  # 姓不同,直接否定
    if len(na[0]) == 1 or len(nb[0]) == 1:
        return na[0][0] == nb[0][0]
    return False


@dataclass
class GameInfo:
    game_pk: int
    game_start_utc: dt.datetime
    home_team: str
    away_team: str
    home_probable_pitcher: str | None
    away_probable_pitcher: str | None
    home_lineup_posted: bool
    away_lineup_posted: bool
    # team_abbrev -> [(player_full_name, batting_order_int), ...]
    lineups: dict[str, list[tuple[str, int]]]


# 這些狀態視為「這場比賽今天不會打」:球員會被當成 NO_GAME →
# MUST_REPLACE → 換成有比賽的人。PPD 的球員 Yahoo 會解鎖,及時換掉
# 等於多賺一場出賽(補賽是改天的事,今天他就是沒產值)。
# 注意 Suspended(中斷保留)不算 —— 那種比賽已經開打、球員已上場。
_NOT_PLAYING_STATES = ("Postponed", "Cancelled")


def fetch_today_games(date_str: str) -> list[GameInfo]:
    """date_str 格式 'YYYY-MM-DD',用的是美東日期(MLB 官方排程用的就是這個)。"""
    params = {
        "sportId": 1,
        "date": date_str,
        "hydrate": "team,probablePitcher,lineups",
    }
    resp = requests.get(SCHEDULE_URL, params=params, timeout=15)
    resp.raise_for_status()
    data = resp.json()
    return parse_schedule(data)


def parse_schedule(data: dict) -> list[GameInfo]:
    """schedule API 回應 → GameInfo 清單。延賽/取消的比賽直接濾掉,
    下游(防守換人、排位深度、RP 判定)自然把該隊球員當成今天沒比賽,
    也順便消掉「原定開賽時間過後被誤判鎖定」的問題(PPD 球員在
    Yahoo 上其實是解鎖的)。"""
    games: list[GameInfo] = []
    for date_block in data.get("dates", []):
        for g in date_block.get("games", []):
            game_pk = g["gamePk"]
            start_utc = dt.datetime.fromisoformat(g["gameDate"].replace("Z", "+00:00"))
            teams = g["teams"]
            home_team = teams["home"]["team"]["abbreviation"]
            away_team = teams["away"]["team"]["abbreviation"]

            status = (g.get("status") or {}).get("detailedState", "")
            if status.startswith(_NOT_PLAYING_STATES):
                print(f"[延賽] {away_team} @ {home_team} 狀態={status},"
                      f"視為該兩隊今天沒有比賽")
                continue
            home_pp = teams["home"].get("probablePitcher", {}).get("fullName")
            away_pp = teams["away"].get("probablePitcher", {}).get("fullName")

            lineups: dict[str, list[tuple[str, int]]] = {}
            lineup_block = g.get("lineups", {})
            home_players = lineup_block.get("homePlayers", [])
            away_players = lineup_block.get("awayPlayers", [])
            if home_players:
                lineups[home_team] = [
                    (p["fullName"], i + 1) for i, p in enumerate(home_players)
                ]
            if away_players:
                lineups[away_team] = [
                    (p["fullName"], i + 1) for i, p in enumerate(away_players)
                ]

            games.append(GameInfo(
                game_pk=game_pk,
                game_start_utc=start_utc,
                home_team=home_team,
                away_team=away_team,
                home_probable_pitcher=home_pp,
                away_probable_pitcher=away_pp,
                home_lineup_posted=bool(home_players),
                away_lineup_posted=bool(away_players),
                lineups=lineups,
            ))
    return games


# 全聯盟球員清單(id/batSide/pitchHand)一場執行只抓一次,
# 投手角色判定、platoon 判定、先發投手左右手查詢共用
_PLAYER_DIRECTORY_CACHE: dict[int, dict] = {}


def _strict_norm(name: str) -> str:
    """保留世代後綴的正規化(Jr./II 不去掉),用來解同名球員的歧義:
    聯盟裡同時有 Luis García(投手)跟 Luis García Jr.(內野手),
    寬鬆正規化會把兩個人疊在同一個 key 上。"""
    s = unicodedata.normalize("NFKD", name)
    s = "".join(c for c in s if not unicodedata.combining(c))
    return " ".join(s.replace(".", " ").lower().split())


def _player_directory(season: int) -> dict:
    if season not in _PLAYER_DIRECTORY_CACHE:
        resp = requests.get(PLAYERS_URL, params={"season": season}, timeout=30)
        resp.raise_for_status()
        loose: dict[str, list] = {}
        strict: dict[str, list] = {}
        for p in resp.json().get("people", []):
            loose.setdefault(normalize_name(p["fullName"]), []).append(p)
            strict.setdefault(_strict_norm(p["fullName"]), []).append(p)
        _PLAYER_DIRECTORY_CACHE[season] = {"loose": loose, "strict": strict}
    return _PLAYER_DIRECTORY_CACHE[season]


_TEAM_ID_ABBREV_CACHE: dict[int, dict[int, str]] = {}


def _team_id_to_abbrev(season: int) -> dict[int, str]:
    if season not in _TEAM_ID_ABBREV_CACHE:
        resp = requests.get(TEAMS_URL, params={"sportId": 1, "season": season}, timeout=15)
        resp.raise_for_status()
        _TEAM_ID_ABBREV_CACHE[season] = {
            t["id"]: t["abbreviation"] for t in resp.json().get("teams", [])
        }
    return _TEAM_ID_ABBREV_CACHE[season]


def _pick_by_team(candidates: list, team_abbrev: str | None, season: int) -> dict | None:
    """撞名時用所屬球隊消歧。剛好一個候選人屬於該隊才回傳,否則 None。"""
    if not team_abbrev:
        return None
    id2ab = _team_id_to_abbrev(season)
    hits = [p for p in candidates
            if id2ab.get((p.get("currentTeam") or {}).get("id")) == team_abbrev]
    return hits[0] if len(hits) == 1 else None


def lookup_player(name: str, season: int, team_abbrev: str | None = None) -> dict | None:
    """姓名 → 球員資料(id/batSide/pitchHand)。先用嚴格比對(含 Jr.),
    再退回寬鬆比對。撞名(2 人以上)時用球隊縮寫消歧 —— 聯盟裡真的有
    fullName 一字不差的兩個人(2026:道奇左打 Max Muncy vs 運動家右打
    Max Muncy),不消歧就會抓到別人的數據。消歧不了就回 None ——
    寧可查無資料走保守預設,也不要用錯人的資料。"""
    d = _player_directory(season)
    for pool in (d["strict"].get(_strict_norm(name), []),
                 d["loose"].get(normalize_name(name), [])):
        if len(pool) == 1:
            return pool[0]
        if len(pool) > 1:
            pick = _pick_by_team(pool, team_abbrev, season)
            if pick is None:
                print(f"[警告] 同名球員 {name} 有 {len(pool)} 人"
                      f"(球隊={team_abbrev or '未知'}),無法消歧,不使用其數據")
            return pick

    # 索引查不到:可能是名字被縮寫成首字母(Yahoo 在球員掛狀態徽章時
    # 會這樣顯示)。掃全目錄做「姓相同 + 名首字母相同」的比對,再用
    # 球隊消歧;仍不唯一就放棄(寧可沒資料,也不要抓到別人)
    fuzzy = [p for pool in d["loose"].values() for p in pool
             if names_match(name, p["fullName"])]
    if len(fuzzy) == 1:
        return fuzzy[0]
    if len(fuzzy) > 1:
        return _pick_by_team(fuzzy, team_abbrev, season)
    return None


# 判斷投手角色只看最近幾次出賽 —— 全季累計會被季中轉型騙到
# (實例:Ben Brown 季初後援、5 月中之後場場先發,全季累計卻判成 RP)
RECENT_GAMES_FOR_ROLE = 5


def fetch_pitcher_roles(players: list[tuple[str, str | None]], season: int) -> dict[str, str]:
    """
    用『最近 RECENT_GAMES_FOR_ROLE 次出賽』判斷投手現在的角色,
    回傳 {正規化姓名: 'SP' 或 'RP'}:最近出賽過半是先發就是 SP。

    背景:Yahoo 上很多投手掛 SP,RP 雙資格,守備資格寫死判斷會錯;
    全季累計數據也會被季中轉型騙到,所以用逐場紀錄只看最近的用法。

    查不到 id 或當季還沒有出賽的投手不會出現在回傳裡,呼叫端自己
    決定保守預設(建議當 RP —— TBD 不動,信任使用者的排法)。

    players 是 (姓名, 球隊縮寫或None) 的清單,球隊用於同名球員消歧。
    """
    if not players:
        return {}

    wanted_ids = []
    id_to_norm: dict[int, str] = {}
    for n, team in players:
        p = lookup_player(n, season, team)
        if p:
            wanted_ids.append(p["id"])
            id_to_norm[p["id"]] = normalize_name(n)
    if not wanted_ids:
        return {}

    resp = requests.get(PEOPLE_URL, params={
        "personIds": ",".join(str(i) for i in wanted_ids),
        "hydrate": f"stats(group=[pitching],type=[gameLog],season={season})",
    }, timeout=30)
    resp.raise_for_status()

    roles: dict[str, str] = {}
    for person in resp.json().get("people", []):
        stats = person.get("stats", [])
        splits = stats[0].get("splits", []) if stats else []
        if not splits:
            continue  # 當季沒出賽(剛升上/傷後未歸),留給呼叫端用保守預設
        recent = sorted(splits, key=lambda s: s.get("date", ""))[-RECENT_GAMES_FOR_ROLE:]
        starts = sum((s["stat"].get("gamesStarted", 0) or 0) for s in recent)
        norm = id_to_norm.get(person["id"])
        if norm is None:
            continue
        roles[norm] = "SP" if starts * 2 >= len(recent) else "RP"
    return roles


# opener 判定:近期「掛先發」時的局數中位數低於這個值,代表他是
# opener(只投 1-2 局的開局投手)而不是真正的先發。真先發的中位數
# 通常在 5 局以上,實測 opener 是 1.0,兩者分得很開
OPENER_MEDIAN_IP = 2.5
# 判定 opener 時往回看幾場出賽
RECENT_GAMES_FOR_WORKLOAD = 6


def _median(xs: list[float]) -> float:
    s = sorted(xs)
    n = len(s)
    return s[n // 2] if n % 2 else (s[n // 2 - 1] + s[n // 2]) / 2


def fetch_opener_teams(games: list[GameInfo], season: int) -> set[str]:
    """回傳今天『派 opener 上場』的球隊縮寫集合。

    為什麼需要:opener 賽事裡官方 probablePitcher 掛的是只投 1-2 局的
    開局投手,真正吃局數的 bulk 投手不會出現在 probable 名單裡。若照
    一般邏輯推論「不是 probable ⇒ 今天不投」,就會把 bulk 投手誤判成
    缺陣而換下來(實例:2026-09-24 CLE 用 Espino 開局只投 1 局,
    Cantillo 接著投 4 局 4K 無失分,卻被系統換到板凳)。

    判定方式:查該隊今天的 probable 最近幾次「掛先發」的局數中位數,
    低於 OPENER_MEDIAN_IP 就是 opener。查不到數據就不算(保持原邏輯)。
    """
    # (probable 姓名, 球隊縮寫) —— 球隊用於同名消歧
    probables: list[tuple[str, str]] = []
    for g in games:
        if g.home_probable_pitcher:
            probables.append((g.home_probable_pitcher, g.home_team))
        if g.away_probable_pitcher:
            probables.append((g.away_probable_pitcher, g.away_team))
    if not probables:
        return set()

    id_to_team: dict[int, str] = {}
    for name, team in probables:
        p = lookup_player(name, season, team)
        if p:
            id_to_team[p["id"]] = team
    if not id_to_team:
        return set()

    try:
        resp = requests.get(PEOPLE_URL, params={
            "personIds": ",".join(str(i) for i in id_to_team),
            "hydrate": f"stats(group=[pitching],type=[gameLog],season={season})",
        }, timeout=30)
        resp.raise_for_status()
    except Exception as e:
        print(f"[警告] opener 判定數據查詢失敗({e}),這輪不套 opener 保護")
        return set()

    openers: set[str] = set()
    for person in resp.json().get("people", []):
        stats = person.get("stats", [])
        splits = stats[0].get("splits", []) if stats else []
        if not splits:
            continue
        recent = sorted(splits, key=lambda s: s.get("date", ""))[-RECENT_GAMES_FOR_WORKLOAD:]
        start_ips = [float(s["stat"].get("inningsPitched", "0") or 0)
                     for s in recent if (s["stat"].get("gamesStarted", 0) or 0)]
        if not start_ips:
            continue  # 近期沒先發過 —— 判斷不了,維持原邏輯
        if _median(start_ips) < OPENER_MEDIAN_IP:
            team = id_to_team.get(person["id"])
            if team:
                openers.add(team)
                print(f"  偵測到 opener: {team} 的 {person.get('fullName')} "
                      f"(近期先發局數中位數 {_median(start_ips):.1f})"
                      f" —— 該隊投手一律保守維持現狀")
    return openers


# 聯盟平均「對左投」的打席佔比,platoon 判定的基準線。打者對左投的
# 打席佔比明顯低於這個值,代表教練有意識地在對左投時不讓他上
LEAGUE_SHARE_VS_LHP = 0.27
# 樣本太小不做 platoon 判定(剛升上/傷後復出),factor 一律 1.0
MIN_PA_FOR_PLATOON = 150


def fetch_platoon_profiles(players: list[tuple[str, str | None]], season: int) -> dict[str, dict]:
    """
    用當季對左/右投的打席分佈判斷打者的 platoon 傾向,回傳
    {正規化姓名: {'bat_side', 'factor_vs_L', 'factor_vs_R'}}。

    factor 的意義:對上該側先發投手時,『真的會先發』的機率折扣。
    例如某左打對左投的打席佔比只有聯盟平均的 30%(教練幾乎不讓他
    對左投先發),factor_vs_L ≈ 0.3;對右投則 factor_vs_R ≈ 1.0。
    後續搭配 lineup_logic.matchup_multiplier:只在打者慣用手跟對方
    先發投手同側時才套折扣,異側維持 1.0,跟其他 TBD 同分。

    註:打席佔比會被中繼投手稀釋(platoon 球員還是會在比賽後段
    對到左中繼),所以 factor 是偏保守的估計 —— 真正嚴格的 platoon
    球員數值會更極端,輕微的會接近 1.0,方向永遠是對的。

    players 是 (姓名, 球隊縮寫或None) 的清單,球隊用於同名球員消歧。
    """
    if not players:
        return {}

    wanted = {}
    for n, team in players:
        p = lookup_player(n, season, team)
        if p:
            wanted[p["id"]] = normalize_name(n)
    if not wanted:
        return {}

    resp = requests.get(PEOPLE_URL, params={
        "personIds": ",".join(str(i) for i in wanted),
        "hydrate": f"stats(group=[hitting],type=[statSplits],sitCodes=[vl,vr],season={season})",
    }, timeout=30)
    resp.raise_for_status()

    profiles: dict[str, dict] = {}
    for person in resp.json().get("people", []):
        norm = wanted.get(person["id"])
        if norm is None:
            continue
        bat_side = (person.get("batSide") or {}).get("code")
        pa = {"vl": 0, "vr": 0}
        for block in person.get("stats", []):
            for split in block.get("splits", []):
                code = (split.get("split") or {}).get("code")
                if code in pa:
                    pa[code] = split.get("stat", {}).get("plateAppearances", 0) or 0
        total = pa["vl"] + pa["vr"]
        if total < MIN_PA_FOR_PLATOON:
            f_l = f_r = 1.0  # 樣本不足,不判定
        else:
            f_l = min(1.0, (pa["vl"] / total) / LEAGUE_SHARE_VS_LHP)
            f_r = min(1.0, (pa["vr"] / total) / (1.0 - LEAGUE_SHARE_VS_LHP))
        profiles[norm] = {
            "bat_side": bat_side,
            "factor_vs_L": round(f_l, 2),
            "factor_vs_R": round(f_r, 2),
            "pa_vl": pa["vl"], "pa_vr": pa["vr"],
        }
    return profiles


def probable_pitcher_hand(team_abbrev: str, games: list[GameInfo], season: int) -> str | None:
    """查某隊今天『對方先發投手』的左右手('L'/'R'),查不到回傳 None
    (沒比賽、先發還沒公布、或名字對不到都算查不到 —— 沒把握就不要
    亂套 platoon 折扣)。"""
    tg = team_games_today(team_abbrev, games)
    if not tg:
        return None
    game = tg[0]  # 雙重賽取首場 —— 最先鎖定的那場才是排陣決策的對象
    if team_abbrev == game.home_team:
        opposing, opposing_team = game.away_probable_pitcher, game.away_team
    else:
        opposing, opposing_team = game.home_probable_pitcher, game.home_team
    if not opposing:
        return None
    p = lookup_player(opposing, season, opposing_team)
    return (p.get("pitchHand") or {}).get("code") if p else None


def find_confirmed_anywhere(player_name: str, games: list[GameInfo]) -> MLBInfo | None:
    """
    不知道球員屬於哪一隊時(例如 Yahoo 頁面上 IL 球員的球隊縮寫位置
    顯示的是 'IL10' 而不是球隊),用姓名掃過當天所有比賽的先發投手
    跟打線,找得到就回傳 CONFIRMED_STARTER 的 MLBInfo,找不到回傳 None。

    用途:IL 復出的球員往往「官方已確認先發、Yahoo 還掛著 IL 標記」,
    這時官方確認的優先權要高於 IL 標記。
    """
    for g in games:
        for probable in (g.home_probable_pitcher, g.away_probable_pitcher):
            if probable and names_match(probable, player_name):
                return MLBInfo(Status.CONFIRMED_STARTER, is_pitcher=True,
                               game_start_utc=g.game_start_utc)
        for lineup in g.lineups.values():
            for (name, order) in lineup:
                if names_match(name, player_name):
                    return MLBInfo(Status.CONFIRMED_STARTER, is_pitcher=False,
                                   batting_order=order, game_start_utc=g.game_start_utc)
    return None


def team_games_today(team_abbrev: str, games: list[GameInfo]) -> list[GameInfo]:
    """該隊當天的所有比賽,依開賽時間排序 —— 雙重賽(doubleheader)會有兩場。"""
    return sorted(
        (g for g in games if team_abbrev in (g.home_team, g.away_team)),
        key=lambda g: g.game_start_utc,
    )


def build_mlb_info(
    player_name: str,
    team_abbrev: str,
    is_pitcher: bool,
    games: list[GameInfo],
) -> MLBInfo:
    """
    幫某個特定球員,從當天賽程裡找出他的 MLBInfo。名字用 normalize_name()
    正規化後比對(處理重音符號、Jr./Sr.、句點差異)。

    雙重賽(同隊一天兩場)的語意:
    - 鎖定時間 = 當日「第一場」開賽 —— Yahoo 的規則是首場開打就鎖一整天;
    - 球員出現在『任一場』已公布的打線/先發投手 → CONFIRMED_STARTER
      (兩場擇一出賽就有產值);
    - 只有『所有場次』的打線都公布且他都不在,才是 CONFIRMED_BENCH ——
      沒進第一戰打線的人常常打第二戰,提早斷定缺陣會誤換掉還有機會
      出賽的球員(沒把握就不動);
    - 兩場都延賽才算 NO_GAME(延賽場次已在 parse_schedule 過濾)。
    """
    tg = team_games_today(team_abbrev, games)
    if not tg:
        return MLBInfo(Status.NO_GAME, is_pitcher=is_pitcher)

    lock = tg[0].game_start_utc  # 首場開打即鎖定一整天

    if is_pitcher:
        probables = []
        for g in tg:
            probables.append(g.home_probable_pitcher if team_abbrev == g.home_team
                             else g.away_probable_pitcher)
        for prob in probables:
            if prob and names_match(prob, player_name):
                return MLBInfo(Status.CONFIRMED_STARTER, is_pitcher=True, game_start_utc=lock)
        if all(prob is not None for prob in probables):
            return MLBInfo(Status.CONFIRMED_BENCH, is_pitcher=True, game_start_utc=lock)
        return MLBInfo(Status.TBD, is_pitcher=True, game_start_utc=lock)

    posted_flags = []
    for g in tg:
        posted = g.home_lineup_posted if team_abbrev == g.home_team else g.away_lineup_posted
        posted_flags.append(posted)
        if posted:
            lineup = g.lineups.get(team_abbrev, [])
            match = next((order for (name, order) in lineup
                          if names_match(name, player_name)), None)
            if match is not None:
                note = "雙重賽,任一場先發即確認" if len(tg) > 1 else ""
                return MLBInfo(Status.CONFIRMED_STARTER, is_pitcher=False,
                               batting_order=match, game_start_utc=lock, note=note)
    if all(posted_flags):
        return MLBInfo(Status.CONFIRMED_BENCH, is_pitcher=False, game_start_utc=lock)
    note = "雙重賽,仍有場次打線未公布" if len(tg) > 1 and any(posted_flags) else ""
    return MLBInfo(Status.TBD, is_pitcher=False, game_start_utc=lock, note=note)


def eastern_today() -> str:
    """MLB 賽程日以美東時間為準。台灣凌晨跑的時候,本地日期已經比美東
    超前一天,直接用 date.today() 會抓到錯誤(未來)的賽程日。"""
    try:
        from zoneinfo import ZoneInfo
        now_et = dt.datetime.now(ZoneInfo("America/New_York"))
    except Exception:
        # Windows 沒裝 tzdata 套件時 zoneinfo 會失敗;球季期間美東固定是
        # 日光節約時間 UTC-4,用固定偏移當備援已經足夠準確
        now_et = dt.datetime.now(dt.timezone(dt.timedelta(hours=-4)))
    return now_et.date().isoformat()


if __name__ == "__main__":
    import sys

    # Windows 主控台預設 cp950,印球員名字裡的重音字元(Sánchez)會直接崩潰
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")

    date_str = sys.argv[1] if len(sys.argv) > 1 else eastern_today()
    print(f"抓 {date_str} 的賽程...")
    games = fetch_today_games(date_str)
    print(f"共 {len(games)} 場比賽\n")
    for g in games:
        tw_time = g.game_start_utc + dt.timedelta(hours=8)
        print(f"{g.away_team} @ {g.home_team}  "
              f"{tw_time.strftime('%m/%d %H:%M')} 台灣時間")
        print(f"  先發投手: {g.away_probable_pitcher or 'TBD'} vs "
              f"{g.home_probable_pitcher or 'TBD'}")
        print(f"  打線公布: 客隊={g.away_lineup_posted}  主隊={g.home_lineup_posted}")
