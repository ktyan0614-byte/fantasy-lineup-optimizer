"""流程共用:錯誤型別、步驟卡、狀態機輔助。"""
from __future__ import annotations

import datetime as dt
import uuid


class UserError(ValueError):
    """輸入不合法或狀態不允許(CLI 印出、網頁回 400)。"""


def new_id() -> str:
    return uuid.uuid4().hex[:6]


def iso(t: dt.datetime) -> str:
    return t.astimezone(dt.timezone.utc).isoformat(timespec="seconds")


def parse(s: str) -> dt.datetime:
    return dt.datetime.fromisoformat(s)


def card(kind: str, ref: str, title: str) -> dict:
    """一張步驟卡:網頁時間軸的一格。outcome 決定顏色與結束碼。"""
    return {"kind": kind, "id": ref, "title": title, "outcome": "info", "checks": [], "lines": []}


def check(c: dict, label: str, ok: bool, detail: str = "") -> bool:
    c["checks"].append({"label": label, "ok": bool(ok), "detail": detail})
    return bool(ok)


# outcome → 結束碼:0 無事/等待/成功、1 失敗或新出現 blocked、3 結果不明需人工確認
EXIT = {"info": 0, "wait": 0, "plan": 0, "done": 0, "skip": 0,
        "blocked": 1, "failed": 1, "expired": 1, "error": 1, "review": 3}


def set_status(items: list[dict], it: dict, status: str, result: str, now: dt.datetime, **extra) -> None:
    it.update(extra)
    it["status"], it["result"], it["updated_utc"] = status, result, iso(now)
    it.pop("blocked", None)
