"""安全機制:PAUSE 總開關、事件紀錄、檔案鎖、自動 drop 熔斷。

這些都是「無人值守、半夜執行、動作不可逆」的系統需要的保護:
- PAUSE:一個檔案就能停掉所有會送出變更的動作(唯讀的 dry-run 不受影響)
- 熔斷:滾動 24 小時內自動 drop 上限(預設 2)。送出「前」就記帳,不論成敗 —— 寧可多算
- 事件紀錄:每次狀態轉換一行 JSON,持鎖 + tmp/rename 寫入,固定上限
"""
from __future__ import annotations

import contextlib
import datetime as dt
import json
import os
import time

EVENTS_MAX = 500


class Store:
    """一個資料夾(實際部署時是掛載的 /data)。所有寫入都在這裡,原子替換。"""

    def __init__(self, root: str):
        self.root = root
        os.makedirs(root, exist_ok=True)

    def path(self, name: str) -> str:
        return os.path.join(self.root, name)

    def read_json(self, name: str, default):
        p = self.path(name)
        if not os.path.exists(p):
            return default
        with open(p, encoding="utf-8") as f:
            return json.load(f)

    def write_json(self, name: str, obj) -> None:
        p = self.path(name)
        with open(p + ".tmp", "w", encoding="utf-8") as f:
            json.dump(obj, f, ensure_ascii=False, indent=2)
        os.replace(p + ".tmp", p)

    @contextlib.contextmanager
    def lock(self, name: str, wait: float | None = 5.0):
        """檔案鎖(fcntl)。wait=None:搶不到立刻丟 BlockingIOError(排程用:上一輪還在跑就略過)。
        Windows 沒有 fcntl 時退化成行程內的鎖,足以支撐 demo 與測試。"""
        try:
            import fcntl
        except ImportError:
            with _local_lock(self.path(name)):
                yield
            return
        f = open(self.path(name + ".lock"), "a")
        try:
            deadline = time.monotonic() + (wait or 0)
            while True:
                try:
                    fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except OSError:
                    if wait is None or time.monotonic() >= deadline:
                        raise BlockingIOError(f"{name} 正被其他程序使用,請稍後再試")
                    time.sleep(0.1)
            yield
        finally:
            f.close()

    # ---- PAUSE ----
    def paused(self) -> bool:
        return os.path.exists(self.path("PAUSE"))

    def set_paused(self, on: bool, who: str = "web") -> None:
        if on:
            with open(self.path("PAUSE"), "w", encoding="utf-8") as f:
                f.write(f"{utcnow().isoformat(timespec='seconds')} by {who}\n")
        elif self.paused():
            os.remove(self.path("PAUSE"))
        self.log("pause", "暫停所有自動化" if on else "恢復自動化", who=who)

    # ---- 事件 ----
    def log(self, kind: str, message: str, now: dt.datetime | None = None, **data) -> None:
        rec = {"utc": (now or utcnow()).isoformat(timespec="seconds"), "kind": kind, "message": message, **data}
        with self.lock("events.jsonl"):
            p = self.path("events.jsonl")
            lines = []
            if os.path.exists(p):
                with open(p, encoding="utf-8") as f:
                    lines = [ln for ln in f.read().splitlines() if ln.strip()]
            lines = (lines + [json.dumps(rec, ensure_ascii=False)])[-EVENTS_MAX:]
            with open(p + ".tmp", "w", encoding="utf-8") as f:
                f.write("\n".join(lines) + "\n")
            os.replace(p + ".tmp", p)

    def events(self, limit: int = 200) -> list[dict]:
        p = self.path("events.jsonl")
        if not os.path.exists(p):
            return []
        with open(p, encoding="utf-8") as f:
            return [json.loads(ln) for ln in f.read().splitlines()[-limit:] if ln.strip()][::-1]

    # ---- 熔斷 ----
    def drop_limit(self) -> int:
        return int(os.environ.get("AUTO_DROP_LIMIT_24H") or 2)

    def recent_drops(self, now: dt.datetime) -> list[dict]:
        return [d for d in self.read_json("drop_log.json", [])
                if now - dt.datetime.fromisoformat(d["utc"]) < dt.timedelta(hours=24)]

    def drop_quota_left(self, now: dt.datetime) -> int:
        return self.drop_limit() - len(self.recent_drops(now))

    def record_drop(self, now: dt.datetime, source: str, name: str, player_id: str) -> None:
        with self.lock("drop_log.json"):
            log = [d for d in self.read_json("drop_log.json", [])
                   if now - dt.datetime.fromisoformat(d["utc"]) < dt.timedelta(days=7)]
            log.append({"utc": now.isoformat(timespec="seconds"), "source": source,
                        "name": name, "player_id": player_id})
            self.write_json("drop_log.json", log)


_LOCKS: dict[str, "object"] = {}


@contextlib.contextmanager
def _local_lock(key: str):
    import threading
    lk = _LOCKS.setdefault(key, threading.RLock())
    with lk:
        yield


def utcnow() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc)
