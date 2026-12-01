"""管理網頁(demo 模式):標準庫 HTTP server + 單一檔前端(static/index.html)。

安全設計與實際部署版本相同:
- 身分:設定 ALLOWED_LOGIN 時,每個請求的 Tailscale-User-Login header 必須完全相同(常數時間比較),
  否則 403(實際部署時後端只綁本機,由 tailscale serve 轉 HTTPS 並帶上這個 header)。
  demo 模式預設不設,只 listen 127.0.0.1
- 寫入(防 CSRF):只收 POST + application/json;Origin 必須存在且等於 Host;要帶頁面內嵌的 X-Demo-Token
  (每次啟動隨機產生)。其他方法 405
- 會授權 drop 的操作(新增預約、新增/修改 watch、恢復自動化、正式執行一輪)後端要求 confirm: true
- 回應帶 CSP、X-Frame-Options、no-store;log 只記方法、路徑、狀態碼
"""
from __future__ import annotations

import datetime as dt
import hmac
import json
import os
import secrets
import shutil
import sys
import tempfile
import threading
import traceback
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse

from .. import scenarios
from ..flows import il_watch, lineup, reserve
from ..flows import round as rnd
from ..flows.common import UserError
from ..model import plays, status_of
from ..safety import Store
from ..solver.il import il_moves
from ..solver.preference import preference_assign

HERE = os.path.dirname(os.path.abspath(__file__))
TOKEN = secrets.token_urlsafe(32)
MAX_BODY = 64 * 1024
TW = dt.timedelta(hours=8)
ET = dt.timedelta(hours=-5)


class Demo:
    """目前載入的情境:MockYahoo + 一個暫存資料夾(等同實際部署的 /data)。"""

    def __init__(self, root: str | None = None):
        self.root = root or tempfile.mkdtemp(prefix="lineupbot-demo-")
        self.lock = threading.RLock()
        self.last: dict | None = None
        self.load("il_return")

    def load(self, name: str) -> None:
        with self.lock:
            self.name = name
            self.dir = os.path.join(self.root, name)
            self.ad = scenarios.build(name, self.dir)
            self.store = Store(self.dir)
            self.last = None


DEMO: Demo | None = None


def fmt(t: dt.datetime | None, off: dt.timedelta) -> str:
    return (t + off).strftime("%H:%M") if t else ""


def player_json(p, now) -> dict:
    st = status_of(p)
    mins = int((p.tipoff - now).total_seconds() // 60) if p.tipoff else None
    return {"id": p.id, "name": p.name, "team": p.team, "slot": p.slot, "eligible": p.eligible,
            "tag": p.tag, "proj": p.projection, "status": st.value, "plays": plays(p),
            "locked": p.is_locked(now), "has_game": p.has_game(), "tip_min": mins,
            "tip_tw": fmt(p.tipoff, TW), "tip_et": fmt(p.tipoff, ET)}


def compare_view(store: Store, ad) -> dict:
    """「目前排法」vs「依順位會怎麼排」(不管目前模式),逐格對照。"""
    now = ad.now()
    prefs = lineup.load_prefs(store)
    cur = ad.roster()
    prop = cur.copy()
    il_moves(prop, now)
    if prefs["order"]:
        preference_assign(prop, now, prefs["order"], prefs["q_demote"])
    rows = []
    slots = list(cur.slots)
    used_a, used_b = set(), set()
    for s in slots:
        a = next((p for p in cur.starters() if p.slot == s and p.id not in used_a), None)
        b = next((p for p in prop.starters() if p.slot == s and p.id not in used_b), None)
        if a:
            used_a.add(a.id)
        if b:
            used_b.add(b.id)
        rows.append({"slot": s, "cur": a.name if a else "(空)", "cur_plays": bool(a and plays(a)),
                     "new": b.name if b else "(空)", "new_plays": bool(b and plays(b)),
                     "changed": (a.id if a else None) != (b.id if b else None)})
    cur_set = {p.id for p in cur.starters() if plays(p)}
    new_set = {p.id for p in prop.starters() if plays(p)}
    name = {p.id: p.name for p in prop.players}
    return {"rows": rows, "has_order": bool(prefs["order"]),
            "up": sorted(name[i] for i in new_set - cur_set), "down": sorted(name[i] for i in cur_set - new_set),
            "playing_now": len(cur_set), "playing_new": len(new_set)}


def state() -> dict:
    d = DEMO
    with d.lock:
        ad, st, now = d.ad, d.store, d.ad.now()
        r = ad.roster()
        prefs = lineup.load_prefs(st)
        used, limit = ad.weekly_adds()
        order = prefs["order"]
        rank = {pid: k + 1 for k, pid in enumerate(order)}
        players = [dict(player_json(p, now), rank=rank.get(p.id)) for p in r.players]
        return {
            "scenario": {"id": d.name, **scenarios.SCENARIOS[d.name]},
            "scenarios": [{"id": k, "title": v["title"]} for k, v in scenarios.SCENARIOS.items()],
            "clock": {"tw": (now + TW).strftime("%m/%d %H:%M"), "et": (now + ET).strftime("%m/%d %H:%M"),
                      "utc": now.isoformat()},
            "paused": st.paused(),
            "drops": {"used": len(st.recent_drops(now)), "limit": st.drop_limit(),
                      "recent": [x["name"] for x in st.recent_drops(now)]},
            "adds": {"used": used, "limit": limit},
            "roster": players, "slots": r.slots,
            "empty_slots": r.empty_slots(), "empty_bench": r.empty_bench(),
            "reservations": [_fmt_times(x) for x in reserve.load(st)][::-1],
            "watches": sorted((_fmt_times(x) for x in il_watch.load(st)),
                              key=lambda w: (w["status"] != "pending", w["priority"])),
            "prefs": {"mode": prefs["mode"], "q_demote": prefs["q_demote"], "order": order,
                      "manual_lock_today": prefs["manual_lock_day"] == lineup.game_day(now)},
            "compare": compare_view(st, ad),
            "last": d.last,
        }


def _fmt_times(x: dict) -> dict:
    y = dict(x)
    for k in ("earliest_utc", "expires_utc"):
        if y.get(k):
            y[k.replace("_utc", "_tw")] = (dt.datetime.fromisoformat(y[k]) + TW).strftime("%m/%d %H:%M")
    return y


def need_confirm(body: dict, why: str) -> None:
    if body.get("confirm") is not True:
        raise UserError(f"這個操作需要在頁面上確認({why})")


def post(path: str, body: dict):
    d = DEMO
    with d.lock:
        ad, st = d.ad, d.store
        now = ad.now()
        if path == "/api/scenario":
            if body.get("name") not in scenarios.SCENARIOS:
                raise UserError("沒有這個情境")
            d.load(body["name"])
        elif path == "/api/advance":
            m = int(body.get("minutes") or 0)
            if not 0 < m <= 24 * 60:
                raise UserError("快轉 1 分鐘到 24 小時")
            ad.advance(m)
            st.log("demo", f"時鐘快轉 {m} 分鐘", now=ad.now())
        elif path == "/api/round":
            really = bool(body.get("really"))
            if really:
                need_confirm(body, "會對模擬聯盟送出異動,包含 drop")
            res = rnd.run(st, ad, really)
            d.last = {**res, "clock_tw": (now + TW).strftime("%H:%M")}
            return {"round": d.last, "state": state()}
        elif path == "/api/pause":
            on = bool(body.get("paused"))
            if not on:
                need_confirm(body, "恢復後會開始送出變更,包含到期的 drop")
            st.set_paused(on, who="web")
        elif path == "/api/reserve/create":
            need_confirm(body, "會授權自動 drop,不可逆")
            reserve.create(st, ad, str(body.get("add_id") or ""), str(body.get("drop_id") or ""),
                           note=str(body.get("note") or "")[:200])
        elif path == "/api/reserve/cancel":
            reserve.cancel(st, str(body.get("id") or ""), now)
        elif path == "/api/watch/create":
            need_confirm(body, "會授權自動 drop,不可逆")
            il_watch.create(st, ad, str(body.get("star_id") or ""), [str(x) for x in body.get("drop_ids") or []],
                            allow_starter=bool(body.get("allow_starter")))
        elif path == "/api/watch/update":
            need_confirm(body, "會授權自動 drop,不可逆")
            il_watch.update(st, ad, str(body.get("id") or ""), [str(x) for x in body.get("drop_ids") or []],
                            allow_starter=body.get("allow_starter"))
        elif path == "/api/watch/reorder":
            il_watch.reorder(st, [str(x) for x in body.get("ids") or []], now)
        elif path == "/api/watch/cancel":
            il_watch.cancel(st, str(body.get("id") or ""), now)
        elif path == "/api/prefs":
            if body.get("mode") == "active" and lineup.load_prefs(st)["mode"] != "active":
                need_confirm(body, "開啟後每一輪依順位重排先發")
            ids = body.get("order")
            if ids is not None:
                known = {p.id for p in ad.roster().players}
                if any(str(i) not in known for i in ids):
                    raise UserError("順位裡有不在陣容的球員")
            lineup.save_prefs(st, now, order=[str(i) for i in ids] if ids is not None else None,
                              mode=body.get("mode"), q_demote=body.get("q_demote"),
                              manual_lock_today=body.get("manual_lock_today"))
        else:
            return None
        return {"state": state()}


def get(path: str):
    d = DEMO
    if path == "/api/state":
        return state()
    if path == "/api/plan":
        with d.lock:
            return rnd.run(d.store, d.ad, False)
    if path == "/api/available":
        with d.lock:
            return [{"id": s.id, "name": s.name, "team": s.team, "status": s.status, "eligible": s.eligible,
                     "proj": s.projection} for s in d.ad.available()]
    if path == "/api/events":
        with d.lock:
            ev = d.store.events(200)
        for e in ev:
            e["tw"] = (dt.datetime.fromisoformat(e["utc"]) + TW).strftime("%m/%d %H:%M")
        return ev
    return None


SEC_HEADERS = {
    "Cache-Control": "no-store",
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "no-referrer",
    "Content-Security-Policy": ("default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; "
                                "connect-src 'self'; img-src 'self' data:; frame-ancestors 'none'; "
                                "base-uri 'none'; form-action 'none'"),
}


class Handler(BaseHTTPRequestHandler):
    server_version = "lineupbot-demo"
    sys_version = ""

    def log_message(self, fmt, *args):
        pass

    def _send(self, code: int, body: bytes, ctype: str) -> None:
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        for k, v in SEC_HEADERS.items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)
        if os.environ.get("LINEUPBOT_ACCESS_LOG"):
            print(f"{self.command} {urlparse(self.path).path} {code}", flush=True)

    def _json(self, code: int, obj) -> None:
        self._send(code, json.dumps(obj, ensure_ascii=False).encode("utf-8"), "application/json; charset=utf-8")

    def _authorized(self) -> bool:
        allowed = os.environ.get("ALLOWED_LOGIN") or ""
        if not allowed:
            return True
        who = self.headers.get("Tailscale-User-Login") or ""
        if who and hmac.compare_digest(who, allowed):
            return True
        self._send(403, b"forbidden", "text/plain; charset=utf-8")
        return False

    def _run(self, fn):
        try:
            res = fn()
            self._json(404, {"error": "not found"}) if res is None else self._json(200, res)
        except UserError as e:
            self._json(400, {"error": str(e)})
        except BlockingIOError as e:
            self._json(409, {"error": str(e)})
        except Exception as e:
            traceback.print_exc()
            self._json(500, {"error": f"伺服器錯誤:{type(e).__name__}"})

    def do_GET(self):
        if not self._authorized():
            return
        path = urlparse(self.path).path
        if path in ("/", "/index.html"):
            with open(os.path.join(HERE, "static", "index.html"), encoding="utf-8") as f:
                html = f.read().replace("__DEMO_TOKEN__", TOKEN)
            self._send(200, html.encode("utf-8"), "text/html; charset=utf-8")
        elif path == "/healthz":
            self._send(200, b"ok", "text/plain")
        else:
            self._run(lambda: get(path))

    def do_POST(self):
        # 先讀完請求內容(有上限)再決定拒絕與否:沒讀完就關連線,客戶端會收到 reset 而不是 403
        n = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(n) if 0 < n <= MAX_BODY else b""
        if not self._authorized():
            return
        ctype = (self.headers.get("Content-Type") or "").split(";")[0].strip().lower()
        origin = self.headers.get("Origin") or ""
        token = self.headers.get("X-Demo-Token") or ""
        if (ctype != "application/json" or not origin
                or urlparse(origin).netloc != (self.headers.get("Host") or "")
                or not hmac.compare_digest(token, TOKEN)):
            self._json(403, {"error": "請求來源驗證失敗(請重新整理頁面)"})
            return
        if n <= 0 or n > MAX_BODY:
            self._json(400, {"error": "請求內容大小不正確"})
            return
        try:
            body = json.loads(raw.decode("utf-8"))
            assert isinstance(body, dict)
        except Exception:
            self._json(400, {"error": "請求內容不是 JSON 物件"})
            return
        self._run(lambda: post(urlparse(self.path).path, body))

    def do_PUT(self):
        self._send(405, b"method not allowed", "text/plain")

    do_DELETE = do_PATCH = do_PUT


def make_server(host: str, port: int, root: str | None = None) -> ThreadingHTTPServer:
    global DEMO
    DEMO = Demo(root)
    srv = ThreadingHTTPServer((host, port), Handler)
    srv.daemon_threads = True
    return srv


def serve(host: str = "127.0.0.1", port: int = 8130) -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    srv = make_server(host, port)
    print(f"Demo 管理網頁:http://{host}:{port}/(模擬資料,未連接任何 Yahoo 帳號;Ctrl+C 結束)", flush=True)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        shutil.rmtree(DEMO.root, ignore_errors=True)
    return 0
