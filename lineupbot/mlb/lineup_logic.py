"""
lineup_logic.py
================================================================
Yahoo Fantasy Baseball 自動排陣 — 決策引擎(不含實際操作 Yahoo 的部分)

設計目標
--------
1. 東西岸比賽時間橫跨你整個睡眠時段(美東 1PM-10PM ≈ 台灣凌晨1點-上午10點),
   所以這支程式假設會被 Windows Task Scheduler 每 20-30 分鐘重複呼叫一次,
   從凌晨到上午整個窗口都跑,不需要人在旁邊決定「現在要不要換人」。
2. Idempotent:同樣的輸入狀態,重複執行結果要一樣,不會因為多跑一次
   就亂換或換出不必要的交易記錄。
3. 已經開打(lock)的球員絕對不去動 — 就算資料顯示他更值得先發,
   Yahoo 也不會讓你換,寧可程式自己先擋掉,避免呼叫 Yahoo API/Playwright
   時噴一堆錯誤。
4. 打線/先發投手「還沒公布」時,預設「維持現狀」而不是「假設他不打」,
   避免資料還沒到齊就誤把人換下。

之後要接的部分(這支檔案先不處理):
- 從 Yahoo 抓目前陣容(Playwright 或官方 OAuth API)
- 從 MLB Stats API 抓當日打線/先發投手,並把球員名字對應到 Yahoo 的球員
- 把 optimize_lineup() 產生的 SwapAction 實際打到 Yahoo 上
- 把每次執行的決策寫 log,方便你早上起來回顧程式到底換了什麼
"""

from __future__ import annotations

import datetime as dt
from dataclasses import dataclass, field
from enum import Enum, auto
from typing import Optional


# ---------------------------------------------------------------------------
# 1. 資料結構
# ---------------------------------------------------------------------------

class Status(Enum):
    CONFIRMED_STARTER = auto()  # 打者:確定在先發打線 / 投手:確定今日先發
    CONFIRMED_BENCH = auto()    # MLB 官方打線已公布,但這位球員不在裡面
    NO_GAME = auto()            # 球隊今天沒有比賽
    TBD = auto()                # 打線/先發投手還沒公布


@dataclass
class MLBInfo:
    status: Status
    is_pitcher: bool = False
    batting_order: Optional[int] = None          # 1-9,只有先發打者才有
    game_start_utc: Optional[dt.datetime] = None  # 用來判斷 lock
    note: str = ""                                 # 除錯用,例如 "vs LHP Tolle"

    # --- 以下欄位只在 status == TBD 時派上用場:打線還沒公布時,
    #     用這些「先驗資訊」估計這個人今天到底有多大機率先發、
    #     先發後的期望產值又是多少。一旦打線公布(CONFIRMED_*),
    #     這些欄位全部失效,官方資訊優先權永遠最高。 ---
    injury_prior: float = 1.0          # DTD/Questionable 賽前才會決定,先給個機率折扣,例如 0.5
    historical_start_rate: float = 1.0  # 近期出賽率(先發場次/球隊比賽數),platoon替補球員通常明顯偏低
    batter_hand: Optional[str] = None            # 'L' / 'R' / 'S'(switch)
    opposing_pitcher_hand: Optional[str] = None   # 對方先發投手左右手,通常比打線更早公布
    platoon_split_ratio: float = 1.0    # 同側對戰時的產值折扣,例如對同側投手 wOBA 只有異側的 0.7 倍就填 0.7

    # 先發後的期望產值(直接給分數,例如 Yahoo 的今日預測 Fan Pts)。
    # 只有 NBA 會設;None(MLB 一律如此)時 score() 照舊用棒次代理產值,
    # 行為與這個欄位出現之前完全相同。
    expected_points: Optional[float] = None


@dataclass
class RosterPlayer:
    player_id: str
    name: str
    mlb_team: str
    yahoo_slot: str              # 目前在 Yahoo 上佔的 slot,例如 'C','OF','BN'
    eligible_slots: list[str]    # 這名球員在 Yahoo 上合法可佔的 slot 清單
    mlb_info: Optional[MLBInfo] = None

    def is_locked(self, now: dt.datetime) -> bool:
        """比賽開打了就不能再換,不管資料看起來多想換他。"""
        gt = self.mlb_info.game_start_utc if self.mlb_info else None
        return gt is not None and now >= gt

    def is_bench_slot(self) -> bool:
        return self.yahoo_slot in ("BN", "IL", "IL+", "NA")


@dataclass
class SwapAction:
    """一筆換人。可能是直接對換,也可能是任意長度的接力鏈。

    dropped 換下板凳;incoming 從板凳拉上來;moves 是要送給 Yahoo 的
    『最終佔位』清單 (球員, 原slot, 新slot),含 incoming 與所有沿途
    被重貼守位標籤的橋接先發者(他們照樣先發,只是換個守位標籤)。
    slot 是被補起來的那個洞(dropped 原本的守位),供報告顯示用。
    """
    dropped: RosterPlayer
    incoming: RosterPlayer
    slot: str
    moves: list[tuple[RosterPlayer, str, str]]
    reason: str

    def __repr__(self) -> str:
        bridges = [m for m in self.moves if m[0] is not self.incoming]
        if not bridges:
            return (f"[SWAP] {self.slot}: {self.dropped.name} → 板凳, "
                    f"{self.incoming.name} → 先發  ({self.reason})")
        chain = ", ".join(f"{p.name} {frm}→{to}" for p, frm, to in self.moves)
        return (f"[SWAP·接力x{len(self.moves)}] {self.slot}: "
                f"{self.dropped.name} → 板凳, {chain}  ({self.reason})")


# ---------------------------------------------------------------------------
# 2. 設計原則的改變
# ---------------------------------------------------------------------------
#
# 這一版拿掉了 v1 的「整包重新排」邏輯(OF+Util 一起丟進池子挑最好的
# N 個這種做法)。原因是你已經在睡前把你認為最好的先發打線排好了 ——
# 自動化程式不該每輪都重新質疑這個判斷、想著要不要「升級」一個本來就
# 好好的先發者。它唯一的工作是「防守」:先發者出狀況時,去板凳找人補。
#
# 這個改變順便解決了一個原本存在的演算法問題:v1 的貪婪法在 OF+Util
# 這種多 slot 群組裡做全域重新指派,理論上可能發生「東岸球員先確定、
# 把 flex slot 名額佔滿,西岸球員資訊還沒到位就被排擠掉」的 online
# matching 問題。現在既然不主動搶名額、只在『確定』出狀況時才動,
# 這個 capacity contention 的情境基本上不會發生 —— 只有真正壞掉的
# slot 才會觸發搜尋,而且只在那一個 slot 內比較候選人,不會影響其他
# 先發者。


class Severity(Enum):
    """先發者目前狀態的『問題嚴重度』,由不需要處理排到必須處理。"""
    HEALTHY = auto()         # CONFIRMED_STARTER —— 官方打線已公布,他在裡面
    TRUST_PRESLEEP = auto()  # 還是 TBD,且沒有任何傷病標記 —— 相信你睡前的判斷
    WATCH = auto()           # TBD 且掛 DTD/Questionable,但球隊今天『有比賽』
                              #   —— 有機會照常先發,先觀察,還不到要換的程度
    MUST_REPLACE = auto()    # CONFIRMED_BENCH(官方打線公布他不在裡面)
                              #   或 NO_GAME(球隊今天沒比賽 —— 這種狀況你睡前
                              #   通常就該抓到了,保留這一項是為了防臨時延賽、
                              #   雙重賽補賽這種賽程本身異動的邊界情況)


def evaluate_starter(player: RosterPlayer) -> Severity:
    info = player.mlb_info
    if info is None:
        return Severity.MUST_REPLACE  # 完全查不到資料,保守起見當成有問題處理
    if info.status is Status.CONFIRMED_STARTER:
        return Severity.HEALTHY
    if info.status is Status.NO_GAME:
        return Severity.MUST_REPLACE
    if info.status is Status.CONFIRMED_BENCH:
        return Severity.MUST_REPLACE
    # status is TBD
    if info.injury_prior < 1.0:
        return Severity.WATCH  # 有傷病標記,但球隊今天確實有比賽,先觀察
    return Severity.TRUST_PRESLEEP


# ---------------------------------------------------------------------------
# 3. 評分函式
# ---------------------------------------------------------------------------

def prob_starts(player: RosterPlayer) -> float:
    """
    估計『這名球員今天真的會先發』的機率。

    官方打線一旦公布,直接收斂成 1.0 或 0.0 —— 不管先驗資訊(歷史出賽率、
    傷病報告)怎麼說,打線公布之後那些都不算數了,官方資訊永遠優先。

    只有還在 TBD 的時候,才用『傷病先驗機率』x『近期出賽率』去估。
    這正是 DTD 球員的正確處理方式:DTD 不代表『大概率不打』,
    而是『這個資訊本身要到賽前才會收斂成 0 或 1』,在那之前只能用
    injury_prior 這個折扣去反映不確定性。
    """
    info = player.mlb_info
    if info is None:
        return 0.0
    if info.status is Status.CONFIRMED_STARTER:
        return 1.0
    if info.status in (Status.CONFIRMED_BENCH, Status.NO_GAME):
        return 0.0
    # TBD:先發投手處於 TBD 常常是「原訂先發賽前受傷撤下、球隊改用他頂替
    # 救火」的真實機會(實例:Ohtani 賽前膝傷 → 道奇 probable 變 None →
    # 同隊 SP 有機會頂上),所以 TBD SP 照樣給機率、可被拉上來。單看資料
    # 分不出「原本就沒排」vs「排了又撤」,而白換的成本很低(守位換人不
    # 扣交易次數、不影響分數),故不特別壓低 —— 沿用一般 TBD 的估計。
    return max(0.0, min(1.0, info.injury_prior * info.historical_start_rate))


def matchup_multiplier(info: MLBInfo) -> float:
    """
    左右打 platoon 對戰效應。只有『打者慣用手』跟『對方先發投手左右手』
    兩邊資料都有時才套用,任何一邊缺資料就維持 1.0 —— 沒把握的事不要
    亂加權,免得用半套資訊做出過度自信的決策。
    """
    if info.batter_hand and info.opposing_pitcher_hand:
        if info.batter_hand != "S" and info.batter_hand == info.opposing_pitcher_hand:
            return info.platoon_split_ratio
    return 1.0


# 打者「不在先發打線」的代打期望值。不在打線 ≠ 不會上場 —— 代打/代跑/
# 守備替補很常見,期望還有零點幾個打席;而 NO_GAME(沒比賽/延賽)是
# 確定的 0。這個差距讓『PPD 的先發者』會被『可能代打的板凳打者』換掉
# (0 < 1.0),反向則不會(NO_GAME 板凳 0 分,嚴格更高才換)。
# 只適用打者:沒被列為當日先發的純 SP 是真的不會上場,維持 0。
PINCH_HIT_SCORE = 1.0


def score(player: RosterPlayer) -> float:
    """
    score = P(今天先發) x 先發後的期望產值

    期望產值目前只用『棒次』當代理變數(棒次越前面代表打席數越多),
    乘上 platoon 對戰折扣。之後想加對戰投手歷史數據、公園因素、
    近況熱度都直接疊加在 base 這個係數上就好,不用動 prob_starts 那段。

    例外:打者的 CONFIRMED_BENCH 回傳小額代打期望值(見 PINCH_HIT_SCORE),
    高於 NO_GAME 的 0 —— 延賽的人該讓位給可能代打的人,反之不換。
    """
    info = player.mlb_info
    if info is None:
        return -1.0  # 完全查不到資料,當最差處理

    if info.status is Status.CONFIRMED_BENCH and not info.is_pitcher:
        return PINCH_HIT_SCORE

    p = prob_starts(player)

    if info.expected_points is not None:
        # 有直接的期望產值就不用棒次代理(NBA:用 Yahoo 預測分數)
        return p * info.expected_points

    base = 10.0
    if not info.is_pitcher:
        if info.batting_order:
            base += (10 - info.batting_order)  # 棒次越前面加分越多
        else:
            base += 3.0  # 還沒公布棒次,給個中性基礎值,不要當成 0
    elif info.status is Status.CONFIRMED_STARTER:
        # 投手版的『棒次加分』:確定今日先發的投手要贏過 TBD 的投手,
        # 否則板凳上「確定先發的SP」跟「隨時可能後援的RP」在搶同一個
        # P 位時會同分,靠列表順序決定就太隨機了
        base += 5.0

    return p * base * matchup_multiplier(info)


# 兩邊分數差距要超過這個門檻才觸發換人,避免在雙方都還是 TBD、
# 只靠先驗機率做比較時,因為些微雜訊就一直換來換去、洗一堆不必要的
# Yahoo 交易紀錄。有官方打線佐證時分數差距通常會遠遠超過這個門檻,
# 所以這個常數主要是用來壓制『雙方都不確定』時的雜訊。
# 註:v1 用來壓制『雙方都不確定時』雜訊換人的 SWAP_MARGIN 門檻,
# 在這一版已經不需要了 —— 因為 TRUST_PRESLEEP / WATCH 這兩級狀態
# 從一開始就不會觸發任何搜尋,不存在「雙方分數很接近所以要不要換」
# 這種模糊地帶,只有 MUST_REPLACE 才會找替補,而且找到的必然是
# 唯一的最佳解(在合格候選人裡取 max),不需要額外的門檻判斷。


# ---------------------------------------------------------------------------
# 4. 核心排陣邏輯
# ---------------------------------------------------------------------------

def find_replacement(
    starter: RosterPlayer,
    bench_candidates: list[RosterPlayer],
    now: dt.datetime,
    conservative: bool = False,
) -> Optional[RosterPlayer]:
    """只在 starter 被判定 MUST_REPLACE 時才會被呼叫。在合格的板凳球員裡
    挑分數最高的一個,不去動其他先發者、不做全域重新指派。

    替補的分數必須『嚴格高於』現任者才換 —— 典型情境:先發者 NO_GAME
    (score 0),板凳合格候選人也全都 NO_GAME(score 也是 0),換了
    沒有任何價值,卻會多一筆 Yahoo 交易紀錄,而且下一輪執行時新舊
    兩人角色互換、條件完全對稱,可能來回互換打破 idempotent 原則。"""
    candidates = [
        p for p in bench_candidates
        if not p.is_locked(now) and starter.yahoo_slot in p.eligible_slots
    ]
    if conservative:
        # 寧缺勿濫模式(比項/平均數據聯盟):替補必須是「官方打線已確認
        # 先發」的人才上,TBD 的不賭 —— 爛替補上場反而拉低平均數據,
        # 寧可讓洞留著
        candidates = [p for p in candidates
                      if p.mlb_info and p.mlb_info.status is Status.CONFIRMED_STARTER]
    if not candidates:
        return None
    best = max(candidates, key=score)
    if score(best) <= score(starter):
        return None
    return best


def find_augmenting_replacement(
    dead: RosterPlayer,
    starters: list[RosterPlayer],
    bench_candidates: list[RosterPlayer],
    now: dt.datetime,
    conservative: bool = False,
) -> Optional[tuple[RosterPlayer, list[tuple[RosterPlayer, str, str]]]]:
    """接力換人的一般化版本:用 BFS 在守位資格的二部圖上找『最短的增廣
    路徑』,把一名今天有比賽的板凳球員接進 dead 空出來的守位,途中只
    重貼健康先發者的守位標籤(他們照樣先發,只是換個標籤)。

    只在 find_replacement 直接對換失敗後才呼叫。回傳
    (incoming_bench, moves),moves = [(球員, 原slot, 新slot), ...] 含
    incoming 與所有橋接者;找不到回傳 None。

    為什麼要任意深度:板凳最有價值的打者常常只吃 OF/Util,而缺的洞
    是 3B/SS 這種單一守位。單層橋接(只借一個先發者)常常搭不起來
    —— 例如板凳沒人吃 1B,但『把 1B 的人移去補 3B、Util 的人移去 1B、
    板凳的人補 Util』這條三段鏈才接得通。BFS 保證找到最短(動最少人)
    的一條,idempotent(每條增廣路徑都讓場上有比賽的人嚴格 +1,收斂)。
    """
    from collections import deque

    # 可當橋接的健康先發者:非 dead、未鎖定、不是 MUST_REPLACE
    # (自己就是壞洞的人移過去也補不了);他們今天都有比賽,重貼標籤不損失
    movable = [s for s in starters
               if s is not dead and not s.is_locked(now)
               and evaluate_starter(s) is not Severity.MUST_REPLACE]
    # 板凳候選:未鎖定、今天有產值(score > dead;dead 是 MUST_REPLACE 故 score 0)
    bench_ok = [b for b in bench_candidates
                if not b.is_locked(now) and score(b) > score(dead)]
    if conservative:
        bench_ok = [b for b in bench_ok
                    if b.mlb_info and b.mlb_info.status is Status.CONFIRMED_STARTER]
    if not bench_ok:
        return None

    # BFS:狀態 =「一個待填的守位 slot」+ 已被借用的橋接者 + 目前的移動鏈。
    # 從 dead 空出來的守位開始。展開一個洞 target:
    #   終點:板凳有人吃 target → 鏈完成(incoming 補進 target)。
    #   延伸:某健康先發者 m(在別的 slot)吃 target → m 移過來,
    #         m 原本的 slot 變成新的待填洞,遞迴下去。
    start = (dead.yahoo_slot, frozenset(), [])
    q = deque([start])
    seen = set()
    best_key = None      # (鏈長, -incoming分數, id)—— 純可比較,不含物件
    best_result = None   # (incoming, 完整moves)

    while q:
        target, used, path = q.popleft()
        for b in bench_ok:  # 終點:板凳直接吃這個洞
            if target in b.eligible_slots:
                full = path + [(b, "BN", target)]
                key = (len(full), -score(b), id(b))
                if best_key is None or key < best_key:
                    best_key, best_result = key, (b, full)
        for m in movable:  # 延伸:借健康先發者搭橋
            if id(m) in used or m.yahoo_slot == target:
                continue
            if target not in m.eligible_slots:
                continue
            new_used = used | {id(m)}
            skey = (m.yahoo_slot, new_used)
            if skey in seen:
                continue
            seen.add(skey)
            q.append((m.yahoo_slot, new_used, path + [(m, m.yahoo_slot, target)]))

    return best_result


def _reason(dropped: RosterPlayer, added: RosterPlayer, severity: Severity) -> str:
    d = dropped.mlb_info
    a = added.mlb_info
    d_desc = d.status.name if d else "無資料"
    a_desc = a.status.name if a else "無資料"
    order = f"(棒次{a.batting_order})" if a and a.batting_order else ""
    return f"[{severity.name}] {dropped.name}[{d_desc}] → {added.name}[{a_desc}]{order}"


def optimize_lineup(
    roster: list[RosterPlayer],
    now: dt.datetime,
    conservative: bool = False,
) -> list[SwapAction]:
    """
    對外主要入口。純防守邏輯:
    1. 逐一檢查『目前先發』的球員(排除板凳/傷兵區)。
    2. HEALTHY / TRUST_PRESLEEP / WATCH → 不動,信任你睡前的判斷,
       或還在觀察期(DTD 但今天有比賽)。
    3. MUST_REPLACE → 去合格板凳裡找分數最高的人補上來。
    4. 已經開打(lock)的先發者,不管嚴重度如何,一律跳過。
    """
    actions: list[SwapAction] = []
    # 替補候選池只收真正的板凳(BN)—— IL/IL+/NA 雖然也是「非先發」slot,
    # 但 Yahoo 不允許把傷兵名單上的人直接放進先發(要先做 roster move),
    # 而且他們的球隊「今天有比賽」不代表他們本人能上場
    bench = [p for p in roster if p.yahoo_slot == "BN"]
    starters = [
        p for p in roster
        if not p.is_bench_slot() and p.yahoo_slot not in ("IL", "IL+", "NA")
    ]

    for starter in starters:
        if starter.is_locked(now):
            continue

        severity = evaluate_starter(starter)
        if severity in (Severity.HEALTHY, Severity.TRUST_PRESLEEP, Severity.WATCH):
            continue  # 不動

        hole_slot = starter.yahoo_slot

        replacement = find_replacement(starter, bench, now, conservative)
        if replacement is not None:
            # 這個人已經被派去補這個洞了,不能再補別的洞 —— 不移除的話,
            # 多個先發者同時出狀況時,同一個板凳球員會被指派到多個 slot
            bench.remove(replacement)
            replacement.yahoo_slot = hole_slot
            starter.yahoo_slot = "BN"
            actions.append(SwapAction(
                dropped=starter, incoming=replacement, slot=hole_slot,
                moves=[(replacement, "BN", hole_slot)],
                reason=_reason(starter, replacement, severity),
            ))
            continue

        # 直接對換找不到人 → 試接力(任意深度的增廣路徑):借健康先發者的
        # 守位資格搭橋,最大化上場人數(例:3B 缺陣、板凳只吃 OF/Util,
        # 靠『1B→3B、Util→1B、板凳→Util』三段鏈把板凳打者接進來)
        chain = find_augmenting_replacement(starter, starters, bench, now, conservative)
        if chain is None:
            continue  # 真的補不了,交給外層報告提醒
        incoming, moves = chain
        bench.remove(incoming)
        starter.yahoo_slot = "BN"
        # 套用整條鏈的最終佔位,讓同一輪後續的洞看到一致的狀態
        for pl, _frm, to in moves:
            pl.yahoo_slot = to
        bridges = " / ".join(f"{p.name} {frm}→{to}" for p, frm, to in moves if p is not incoming)
        actions.append(SwapAction(
            dropped=starter, incoming=incoming, slot=hole_slot, moves=moves,
            reason=_reason(starter, incoming, severity) + f"(接力:{bridges})",
        ))

    return actions

# TODO(之前討論過、還沒處理):MUST_REPLACE 但板凳沒有合格替補時
# (例如單一守位、板凳沒人守那個位置),目前是靜默跳過。之後應該要
# 額外輸出一份「補不了的坑」清單,讓外層呼叫者發通知提醒你,而不是
# 完全無聲無息。


# ---------------------------------------------------------------------------
# 5. 簡單自我測試(python lineup_logic.py 直接跑)
# ---------------------------------------------------------------------------

if __name__ == "__main__":
    now = dt.datetime(2026, 7, 1, 15, 0, tzinfo=dt.timezone.utc)  # 早於所有比賽

    def game(hour_utc: int) -> dt.datetime:
        # hour_utc 可超過 23,自動跨到隔天,模擬美東下午到晚上的比賽時間
        return dt.datetime(2026, 7, 1, 0, 0, tzinfo=dt.timezone.utc) + dt.timedelta(hours=hour_utc)

    # --- 情境 1:MUST_REPLACE —— Muncy 官方打線公布沒先發,板凳有合格3B ---
    muncy = RosterPlayer(
        "1", "Max Muncy", "LAD", "3B", ["3B", "Util"],
        MLBInfo(Status.CONFIRMED_BENCH, game_start_utc=game(24)),
    )
    bench_3b = RosterPlayer(
        "2", "板凳3B範例", "XXX", "BN", ["3B"],
        MLBInfo(Status.CONFIRMED_STARTER, batting_order=6, game_start_utc=game(20)),
    )

    # --- 情境 2:TRUST_PRESLEEP —— 這是關鍵測試,證明『不會為了升級而亂換』---
    # weak_of 還是 TBD、完全沒有傷病標記,即使板凳的 Bleday 已經確定先發、
    # 棒次還排第3棒(分數明顯更高),也『不應該』觸發換人 —— 因為 weak_of
    # 沒有任何「出狀況」的證據,系統該信任你睡前的排陣判斷。
    weak_of = RosterPlayer(
        "3", "假設較弱OF", "YYY", "OF", ["OF", "Util"],
        MLBInfo(Status.TBD),
    )
    bleday = RosterPlayer(
        "4", "JJ Bleday", "CIN", "BN", ["OF"],
        MLBInfo(Status.CONFIRMED_STARTER, batting_order=3, game_start_utc=game(22)),
    )

    # --- 情境 3:WATCH —— DTD 但今天有比賽,即使板凳有 platoon 優勢也不動 ---
    dtd_starter = RosterPlayer(
        "5", "DTD主力C", "ZZZ", "C", ["C"],
        MLBInfo(Status.TBD, injury_prior=0.5, historical_start_rate=0.95, game_start_utc=game(23)),
    )
    platoon_bench = RosterPlayer(
        "6", "Platoon板凳C", "ZZZ", "BN", ["C"],
        MLBInfo(
            Status.TBD, historical_start_rate=0.8,
            batter_hand="L", opposing_pitcher_hand="R", platoon_split_ratio=1.3,  # 對戰異側投手甚至有利
        ),
    )

    # --- 情境 4:MUST_REPLACE 但板凳沒有合格替補 —— 驗證『靜默跳過』的 TODO ---
    no_game_ss = RosterPlayer(
        "7", "今天沒比賽的SS", "WWW", "SS", ["SS"],
        MLBInfo(Status.NO_GAME),
    )

    roster = [muncy, bench_3b, weak_of, bleday, dtd_starter, platoon_bench, no_game_ss]

    print("各先發者的嚴重度判定:")
    for p in [muncy, weak_of, dtd_starter, no_game_ss]:
        print(f"  {p.name}: {evaluate_starter(p).name}")

    print("\n實際觸發的換人動作:")
    actions = optimize_lineup(roster, now)
    if not actions:
        print("  (無)")
    for act in actions:
        print(" ", act)

    assert len(actions) == 1, "應該只有 Muncy 那筆換人,其餘都不該被動到"
    assert actions[0].dropped.name == "Max Muncy"
    print("\n✓ 驗證通過:只換了 Muncy,weak_of / dtd_starter 都被正確地『放著不動』,"
          "no_game_ss 因為板凳沒合格替補而靜默跳過(這就是還沒處理的 TODO)。")
