"""
roster_adapter.py
================================================================
把 yahoo_client.YahooRosterPlayer(從 Yahoo 頁面解析出來的原始資料)
轉換成 lineup_logic.RosterPlayer(決策引擎吃的格式),中間掛上
mlb_data 抓到的當日賽程/打線資訊。

轉換時要處理的坑(都在真實資料上驗證過):

1. 球隊縮寫對照:實測發現目前 Yahoo 顯示的縮寫(ATL/CHC/CWS/KC...)
   跟 MLB Stats API 的 abbreviation 完全一致,但保險起見仍保留一張
   別名表處理歷史上已知的差異寫法(WAS/ARI/OAK 等)。對照不到的
   縮寫會丟出警告而不是靜默當成 NO_GAME —— 因為 NO_GAME 會觸發
   MUST_REPLACE,錯誤的縮寫對照等於叫程式亂換人。

2. 投手角色:Yahoo 上很多投手掛 SP,RP 雙資格,但決策上兩種角色
   完全不同 —— SP 沒被列為當日先發就等於今天沒產值(該換),
   RP 則隨時可能上場(不該因為「不是先發投手」被換)。角色不能
   照守備資格寫死,改用 mlb_data.fetch_pitcher_roles() 以當季
   『先發場次是否過半』判斷;查不到數據的(剛升上的新人)保守
   當 RP —— 寧可不動,信任使用者的排法。

3. IL 標記與官方確認的優先權:IL 復出的球員往往「官方已確認
   進打線/先發,Yahoo 還掛著 IL 標記」(尤其投手,常常確定隔天
   先發但比賽前才正式移出 IL)。所以規則是:官方打線/先發投手
   確認 > IL 標記 > 其他。只有在『沒有』官方確認時,IL10/IL60/
   NA/SUSP 才視為確定缺陣。另外 Yahoo 頁面上掛 IL 標記的球員,
   球隊縮寫的位置顯示的是 'IL10' 這種字樣(解析不到球隊),這種
   情況用姓名掃當天所有比賽的打線/先發投手來補救。
"""

from __future__ import annotations

import datetime as dt
import json
from pathlib import Path

from .lineup_logic import MLBInfo, RosterPlayer, Status
from .mlb_data import (
    GameInfo,
    build_mlb_info,
    fetch_opener_teams,
    fetch_pitcher_roles,
    fetch_platoon_profiles,
    find_confirmed_anywhere,
    lookup_player,
    normalize_name,
    probable_pitcher_hand,
    team_games_today,
)
from .yahoo_types import RosterPage, YahooRosterPlayer

# Yahoo 縮寫 → MLB Stats API abbreviation 的別名表。
# 2026 實測 Yahoo 現行縮寫與 MLB API 一致,這張表處理的是 Yahoo
# 歷史上用過、或改版後可能又出現的其他寫法。
YAHOO_TO_MLB_TEAM = {
    "WAS": "WSH",
    "ARI": "AZ",
    "OAK": "ATH",
    "SAC": "ATH",   # Athletics 過渡期沙加緬度主場的可能寫法
    "CHW": "CWS",
    "KCR": "KC",
    "SDP": "SD",
    "SFG": "SF",
    "TBR": "TB",
    "WSN": "WSH",
}

# MLB Stats API 的 30 隊 abbreviation(從 /api/v1/teams?sportId=1 實抓),
# 用來驗證對照結果 —— 對不上的縮寫要浮出來,不能靜默變成 NO_GAME
MLB_TEAM_ABBREVS = {
    "ATH", "ATL", "AZ", "BAL", "BOS", "CHC", "CIN", "CLE", "COL", "CWS",
    "DET", "HOU", "KC", "LAA", "LAD", "MIA", "MIL", "MIN", "NYM", "NYY",
    "PHI", "PIT", "SD", "SEA", "SF", "STL", "TB", "TEX", "TOR", "WSH",
}

# DTD 球員賽前才知道打不打,先給一半機率(對應 lineup_logic 的 WATCH 分級)
DTD_INJURY_PRIOR = 0.5

# IL/NA/SUSP 但打線還沒公布時的先驗機率。這些狀態「可能在賽前解除」
# (傷癒歸隊、從小聯盟升上來、禁賽結束),不是確定缺陣 —— 但機率很低。
# 給一個很低的先驗會同時達成三件事:
#   1. evaluate_starter → WATCH(還在觀察,不急著換掉他)
#   2. slot_allocation 的 starter_risk 很高 → 賽前排位會把他移到
#      板凳深度大、好替換的位置
#   3. score 很低 → 除非沒有更好的人,不會被從板凳拉進先發
# 等打線公布、確定他不在裡面(CONFIRMED_BENCH)才會真的換掉。
INACTIVE_PRIOR = 0.1

# Yahoo 今日預測得分的門檻。**投手與打者要分開**,因為兩者的訊號品質
# 差很多(2026-09-26 實測):
#   投手:落選者一律恰好 0.00,輪值日的先發 15~32 —— 分得極開,
#         任何非 0 都代表「Yahoo 認為他今天會投」(bulk 投手就是這樣抓到的)
#   打者:落選者 Yahoo 仍會給 1~3 分的代打期望值(實例:Cal Raleigh 官方
#         確定不先發卻有 2.58),而先發者最低可到 1.16(雙重賽只打一場)。
#         兩者重疊,低分區完全無法分辨 —— 所以打者要求「Yahoo 明確認為他
#         先發」才採信,門檻訂在重疊區之上。
# 訂太低的後果實測過:所有落選打者都被保護住、該換的人換不掉。
PROJ_PLAYING = 0.01           # 投手用
# 打者門檻訂 5.0 的兩個理由(使用者整季觀察):
#   下界安全:就算對上賽揚級的先發投手,只要 Yahoo 預計他先發就一定 > 5
#   上界必要:明星打者(Aaron Judge 型)即使沒先發,代打期望值仍然不低,
#             門檻太低會把這種「其實該換掉」的人保護住
PROJ_BATTER_STARTING = 5.0
# Yahoo 預測 0 分、但官方資訊還沒公布(TBD)時給的先驗。跟 IL/NA 同級:
# 不換掉他、但也幾乎不會被從板凳拉上先發。
PROJ_ZERO_PRIOR = 0.1


def map_team_abbrev(yahoo_abbrev: str) -> str | None:
    """Yahoo 縮寫轉 MLB 縮寫,對不上回傳 None(呼叫端要警告,不要吞掉)。"""
    abbrev = YAHOO_TO_MLB_TEAM.get(yahoo_abbrev, yahoo_abbrev)
    return abbrev if abbrev in MLB_TEAM_ABBREVS else None


def is_pitcher(yp: YahooRosterPlayer) -> bool:
    """Yahoo 上投手的合法 slot 一定含 'P'(SP/RP 也都是投手 slot),
    打者則是 Util,兩邊不會混用,拿來當投手判別很可靠。"""
    return "P" in yp.eligible_positions


def resolve_pitcher_role(yp: YahooRosterPlayer, pitcher_roles: dict[str, str]) -> str:
    """判斷投手的實際角色 'SP' 或 'RP'。單一資格直接用;SP,RP 雙資格
    查 fetch_pitcher_roles() 的數據結果;查不到保守當 RP(不動他)。"""
    has_sp = "SP" in yp.display_positions
    has_rp = "RP" in yp.display_positions
    if has_sp and not has_rp:
        return "SP"
    if has_rp and not has_sp:
        return "RP"
    return pitcher_roles.get(normalize_name(yp.name), "RP")


def to_roster_player(
    yp: YahooRosterPlayer,
    games: list[GameInfo],
    pitcher_roles: dict[str, str] | None = None,
    platoon_profiles: dict[str, dict] | None = None,
    season: int | None = None,
    opener_teams: set[str] | None = None,
) -> RosterPlayer:
    """單一球員的轉換。games 是 mlb_data.fetch_today_games() 的結果。"""
    pitcher = is_pitcher(yp)
    mlb_team = map_team_abbrev(yp.mlb_team) if yp.mlb_team else None
    role = resolve_pitcher_role(yp, pitcher_roles or {}) if pitcher else None

    # --- 第一步:先照官方資料(賽程/打線/先發投手)判斷 ---
    if mlb_team is None:
        # 解析不到球隊(通常是 IL 球員,縮寫位置顯示 'IL10'):
        # 用姓名掃當天所有比賽,IL 復出當天已被官方確認的人靠這個抓到
        info = find_confirmed_anywhere(yp.name, games)
        if info is None:
            if yp.current_position in ("IL", "IL+", "NA") or yp.injury_status:
                info = MLBInfo(Status.NO_GAME, is_pitcher=pitcher, note="IL/傷兵,未獲官方確認")
            else:
                # 健康球員卻對照不到球隊 —— 資料問題,寧可當 TBD(維持現狀)
                # 也不要當 NO_GAME(會觸發 MUST_REPLACE 亂換人)
                print(f"[警告] {yp.name}: Yahoo 球隊縮寫 {yp.mlb_team!r} 對照不到 "
                      f"MLB 縮寫,保守處理成 TBD(維持現狀)")
                info = MLBInfo(Status.TBD, is_pitcher=pitcher,
                               note=f"縮寫對照失敗: {yp.mlb_team!r}")
    elif pitcher and role == "RP":
        # RP 永遠不會出現在 probablePitcher,不能套先發投手邏輯:
        # 有比賽就是 TBD(隨時可能後援),沒比賽才是 NO_GAME。
        # 雙重賽取首場開賽當鎖定時間(Yahoo 首場開打就鎖一整天)
        tg = team_games_today(mlb_team, games)
        if not tg:
            info = MLBInfo(Status.NO_GAME, is_pitcher=True)
        else:
            info = MLBInfo(Status.TBD, is_pitcher=True,
                           game_start_utc=tg[0].game_start_utc, note="RP,不套先發投手邏輯")
    else:
        info = build_mlb_info(yp.name, mlb_team, pitcher, games)
        # 防護網:判成「確定不在打線」之前,先確認這個名字真的對得到
        # MLB 名冊。對不到就代表「不在打線」這個結論不可信(可能只是
        # 姓名寫法對不上),保守退回 TBD —— 誤判成缺陣會把真正先發的
        # 球員換下來(實例:Yahoo 把掛 DTD 徽章的球員名字縮寫成
        # 'V. Guerrero Jr.',比對不到就誤判他沒先發)。
        if (info.status is Status.CONFIRMED_BENCH and season
                and lookup_player(yp.name, season, mlb_team) is None):
            print(f"[警告] {yp.name}({mlb_team})在 MLB 名冊查無此人,"
                  f"「不在打線」的判定不可信,保守處理成 TBD(維持現狀)")
            info = MLBInfo(Status.TBD, is_pitcher=pitcher,
                           game_start_utc=info.game_start_utc,
                           note=f"MLB 名冊對不到姓名,保守維持現狀")
        # 防護網二:opener 賽事。該隊掛的 probable 只投 1-2 局時,真正
        # 吃局數的 bulk 投手不會出現在 probable 名單裡 —— 這時「不是
        # probable」不足以推論「今天不投」,不能判缺陣(實例:2026-09-24
        # CLE 的 Cantillo 接在 opener 後面投 4 局 4K 無失分卻被換下)。
        elif (info.status is Status.CONFIRMED_BENCH and pitcher
                and mlb_team in (opener_teams or set())):
            print(f"[警告] {yp.name}({mlb_team})所屬球隊今天派 opener 開局,"
                  f"bulk 投手不會列在 probable —— 保守處理成 TBD(維持現狀)")
            info = MLBInfo(Status.TBD, is_pitcher=True,
                           game_start_utc=info.game_start_utc,
                           note="球隊派 opener,bulk 投手可能接著上,保守維持現狀")

    # --- 第一步之三:Yahoo 今日預測得分當第二資料源 ---
    # 這是獨立於 MLB 官方名單的另一個「今天會不會上場」訊號,而且實測是
    # 輪值感知的 —— 它抓得到官方 probable 名單結構上就看不見的 bulk 投手
    # (2026-09-24 Cantillo:官方沒列他,Yahoo 預測 17.79,實際拿 23.10)。
    # 兩道都只會「阻止動作」、不會「促成動作」,最壞情況是維持現狀。
    # 優先權:官方確認 > Yahoo 預測 > 我們的先驗,所以官方已確認先發的
    # 人不受影響(Yahoo 可能只是還沒更新)。
    proj = yp.proj_points
    if proj is not None and info.status is not Status.CONFIRMED_STARTER:
        # 打者的低分區是代打期望值、不是「會先發」,所以門檻高得多
        playing_threshold = PROJ_PLAYING if pitcher else PROJ_BATTER_STARTING
        if info.status is Status.CONFIRMED_BENCH and proj > playing_threshold:
            # 防誤砍:我們判他不上場,但 Yahoo 明確認為他會上場 —— 兩個
            # 資料源打架時不要動手
            print(f"[提醒] {yp.name}: 我們判定不上場,但 Yahoo 預測 {proj} 分,"
                  f"兩個資料源不一致 —— 保守處理成 TBD(維持現狀)")
            info = MLBInfo(Status.TBD, is_pitcher=pitcher,
                           game_start_utc=info.game_start_utc,
                           note=f"Yahoo 預測 {proj} 分,與我方判定不一致,維持現狀")
        elif info.status is Status.TBD and proj <= playing_threshold:
            # 高風險觀察:官方打線還沒公布,而 Yahoo 認為他今天沒有先發的
            # 產值(打者落在代打期望值區間、投手則是 0)。這**不是換掉他的
            # 理由** —— TBD 本來就不會觸發 MUST_REPLACE,要等打線公布確定
            # 他不在才換。這裡做的是把他標成高風險:
            #   1. 賽前排位會把他移到板凳深度大、好替換的位置
            #   2. 分數壓低,不會被從板凳拉上先發
            # 語意與 IL/NA 的 INACTIVE_PRIOR 一致。
            info.injury_prior = min(info.injury_prior, PROJ_ZERO_PRIOR)
            info.note = (info.note + " " if info.note else "") +                 f"Yahoo 預測 {proj} 分(高風險觀察)"

    # --- 第二步:傷兵標記 overlay,官方確認的優先權最高 ---
    if yp.injury_status and yp.injury_status != "DTD":
        if info.status is Status.CONFIRMED_STARTER:
            # IL 復出情境:官方已把他排進打線/先發,IL 標記只是還沒撤,
            # 相信官方 —— 這正是「確定明天先發但還掛著 IL」的投手案例
            info.note = (info.note + " " if info.note else "") + \
                f"官方確認先發,忽略 {yp.injury_status} 標記"
        elif info.status is Status.TBD:
            # 球隊今天有比賽、打線還沒公布:IL/NA/SUSP 可能在賽前解除
            # (傷癒歸隊、小聯盟升上來),不能當成確定缺陣。給極低先驗 →
            # 觀察不換、賽前排位視為高風險移到好替換的位置、也幾乎不會
            # 被拉進先發。等打線公布確定他不在(CONFIRMED_BENCH)才換掉。
            info.injury_prior = INACTIVE_PRIOR
            info.note = (info.note + " " if info.note else "") + \
                f"{yp.injury_status}(可能賽前解除,高風險觀察)"
        # status 已是 NO_GAME(球隊沒比賽)或 CONFIRMED_BENCH(打線公布
        # 沒有他)時維持原判 —— 那些本來就是確定沒產值
    elif yp.injury_status == "DTD" and info.status is Status.TBD:
        info.injury_prior = DTD_INJURY_PRIOR
        info.note = (info.note + " " if info.note else "") + "DTD"

    # --- 第三步:platoon 對戰資訊,只掛在還是 TBD 的打者身上 ---
    # 官方打線一旦公布(CONFIRMED_*),打不打已成事實,platoon 先驗失效。
    # 對方先發投手查不到左右手時什麼都不設,matchup_multiplier 維持 1.0
    # —— 沒把握的事不要亂加權
    if (not pitcher and info.status is Status.TBD
            and platoon_profiles and mlb_team and season):
        prof = platoon_profiles.get(normalize_name(yp.name))
        opp_hand = probable_pitcher_hand(mlb_team, games, season)
        if prof and prof.get("bat_side") and opp_hand:
            info.batter_hand = prof["bat_side"]
            info.opposing_pitcher_hand = opp_hand
            if prof["bat_side"] == opp_hand != "S":
                factor = prof["factor_vs_L"] if opp_hand == "L" else prof["factor_vs_R"]
                info.platoon_split_ratio = factor
                if factor < 1.0:
                    info.note = (info.note + " " if info.note else "") + \
                        f"platoon:對{'左' if opp_hand == 'L' else '右'}投先發率折扣x{factor}"

    return RosterPlayer(
        player_id=yp.player_id,
        name=yp.name,
        mlb_team=mlb_team or (yp.mlb_team or "???"),
        yahoo_slot=yp.current_position,
        eligible_slots=yp.eligible_positions,
        mlb_info=info,
    )


# 空位置用的假球員 id 前綴 —— 這種「球員」不存在於 Yahoo,送出換人時
# 絕對不能把它寫進表單(見 run_bot 的 EMPTY_SLOT_PREFIX 過濾)
EMPTY_SLOT_PREFIX = "__EMPTY__"


def empty_slot_players(page: RosterPage) -> list[RosterPlayer]:
    """把「沒有球員的先發位置」變成合成球員,讓決策層看得到這些洞。

    給 NO_GAME(score 0)的用意:空位本來就是保證 0 分,而換人規則要求
    「替補分數嚴格高於被換下者」,所以只有真的有產值(score > 0)的板凳
    球員才會被填進來 —— 不會拿一個同樣沒比賽的人來填,徒增無意義異動。
    """
    return [
        RosterPlayer(
            player_id=f"{EMPTY_SLOT_PREFIX}{i}",
            name=f"(空位 {slot})",
            mlb_team="—",
            yahoo_slot=slot,
            eligible_slots=[slot],
            mlb_info=MLBInfo(Status.NO_GAME, note="先發位置沒有球員"),
        )
        for i, slot in enumerate(page.empty_slots)
    ]


def convert_roster(page: RosterPage, games: list[GameInfo]) -> list[RosterPlayer]:
    """整份陣容的轉換,對外主要入口。SP,RP 雙資格投手的角色與打者的
    platoon 傾向都用當季出賽數據判定(各一次批次查詢);查詢失敗就
    退回保守預設(雙資格當 RP、platoon 不折扣)。"""
    season = games[0].game_start_utc.year if games else dt.date.today().year
    overrides = load_player_overrides()
    # 今天哪些球隊派 opener:那些隊的投手不能用「不是 probable ⇒ 不投」
    # 來判缺陣,因為吃局數的 bulk 投手根本不會列在 probable 名單裡
    opener_teams: set[str] = set()
    if games:
        try:
            opener_teams = fetch_opener_teams(games, season)
        except Exception as e:
            print(f"[警告] opener 判定失敗({e}),這輪不套 opener 保護")
    # 帶球隊縮寫做同名球員消歧(聯盟裡真的有兩個 Max Muncy)
    dual = [(yp.name, map_team_abbrev(yp.mlb_team) if yp.mlb_team else None)
            for yp in page.players
            if is_pitcher(yp) and "SP" in yp.display_positions and "RP" in yp.display_positions]

    pitcher_roles: dict[str, str] = {}
    if dual:
        try:
            pitcher_roles = fetch_pitcher_roles(dual, season)
        except Exception as e:
            print(f"[警告] 投手角色數據查詢失敗({e}),雙資格投手這輪一律保守當 RP")
        # 手動指定的角色蓋過數據判定
        manual_roles = {n for n in overrides
                        if overrides[n].get("role") in ("SP", "RP")}
        for n in manual_roles:
            pitcher_roles[n] = overrides[n]["role"]
        for name, _team in dual:
            norm = normalize_name(name)
            r = pitcher_roles.get(norm)
            src = "手動指定" if norm in manual_roles else "最近出賽"
            print(f"  SP,RP 雙資格角色判定: {name} → "
                  f"{(r + '(' + src + ')') if r else 'RP(無出賽數據,保守預設)'}")

    batters = [(yp.name, map_team_abbrev(yp.mlb_team) if yp.mlb_team else None)
               for yp in page.players if not is_pitcher(yp)]
    platoon_profiles: dict[str, dict] = {}
    if batters:
        try:
            platoon_profiles = fetch_platoon_profiles(batters, season)
        except Exception as e:
            print(f"[警告] platoon 數據查詢失敗({e}),這輪不套 platoon 折扣")

        # 手動指定優先於數據判定:PA 佔比抓不到「只避開左先發、照樣
        # 打左中繼」的 platoon 用法(訊號被後段打席稀釋),真正嚴格的
        # platoon 球員由使用者在 player_overrides.json 裡直接指定
        for norm, ov in overrides.items():
            if not any(k in ov for k in ("bat_side", "factor_vs_L", "factor_vs_R")):
                continue  # 純投手角色指定,跟 platoon 無關
            prof = platoon_profiles.setdefault(norm, {
                "bat_side": None, "factor_vs_L": 1.0, "factor_vs_R": 1.0,
                "pa_vl": 0, "pa_vr": 0,
            })
            prof.update({k: v for k, v in ov.items()
                         if k in ("bat_side", "factor_vs_L", "factor_vs_R")})
            prof["manual"] = True

        for name, _team in batters:
            prof = platoon_profiles.get(normalize_name(name))
            if prof and min(prof["factor_vs_L"], prof["factor_vs_R"]) < 0.8:
                weak = "左" if prof["factor_vs_L"] < prof["factor_vs_R"] else "右"
                factor = min(prof["factor_vs_L"], prof["factor_vs_R"])
                src = "手動指定" if prof.get("manual") else \
                    f"對左{prof['pa_vl']}PA/對右{prof['pa_vr']}PA"
                print(f"  platoon 判定: {name}({prof['bat_side'] or '?'}打)"
                      f"對{weak}投 factor={factor}({src})")

    roster = [to_roster_player(yp, games, pitcher_roles, platoon_profiles, season, opener_teams)
              for yp in page.players]
    # 把「沒有球員的先發位置」也放進名單,讓決策層當成待補的洞處理
    empties = empty_slot_players(page)
    if empties:
        print(f"  空的先發位置: {', '.join(p.yahoo_slot for p in empties)}(會嘗試補人)")
    return roster + empties


def load_player_overrides() -> dict[str, dict]:
    """讀 player_overrides.json(跟程式碼放在一起,commit 進 repo)。
    檔案不存在或格式錯誤都回空 dict,不擋主流程。"""
    path = Path(__file__).with_name("player_overrides.json")
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return {normalize_name(k): v for k, v in data.items()
                if not k.startswith("_") and isinstance(v, dict)}
    except Exception as e:
        print(f"[警告] platoon_overrides.json 解析失敗({e}),忽略")
        return {}
