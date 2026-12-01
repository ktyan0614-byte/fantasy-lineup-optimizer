"""命令列:python -m lineupbot <指令>

  scenarios                         列出 demo 情境
  round <情境> [--advance 分鐘] [--run] [--rounds N]
                                    載入情境、(快轉)、跑一輪;預設 dry-run,--run 才對 MockYahoo 送出
  mlb [情境] [--rounds N]           MLB 版(原系統模組 + 離線資料):two_holes / all_playing
  demo [--port 8130]                啟動管理網頁(demo 模式)
"""
from __future__ import annotations

import argparse
import sys
import tempfile

from . import scenarios
from .flows import round as rnd
from .safety import Store

ICON = {"done": "✓", "plan": "→", "wait": "…", "info": "·", "skip": "‖",
        "blocked": "■", "failed": "✗", "expired": "⌛", "error": "!", "review": "?"}


def print_round(res: dict) -> None:
    print(f"\n{'正式執行' if res['really'] else 'dry-run'}(結束碼 {res['code']})")
    for c in res["cards"]:
        print(f" {ICON.get(c['outcome'], ' ')} [{c['outcome']}] {c['title']}")
        for k in c["checks"]:
            print(f"     {'✓' if k['ok'] else '✗'} {k['label']}{(':' + k['detail']) if k['detail'] else ''}")
        for ln in c["lines"]:
            print(f"     {ln}")


def main(argv=None) -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    ap = argparse.ArgumentParser(prog="python -m lineupbot")
    sub = ap.add_subparsers(dest="cmd")
    sub.add_parser("scenarios")
    p = sub.add_parser("round")
    p.add_argument("scenario", choices=sorted(scenarios.SCENARIOS))
    p.add_argument("--advance", type=int, default=0, help="先快轉幾分鐘")
    p.add_argument("--run", action="store_true", help="對 MockYahoo 真的送出(預設 dry-run)")
    p.add_argument("--rounds", type=int, default=1, help="連續跑幾輪(每輪之間快轉 10 分鐘)")
    p = sub.add_parser("mlb")
    p.add_argument("scenario", nargs="?", default="two_holes")
    p.add_argument("--rounds", type=int, default=3)
    p = sub.add_parser("demo")
    p.add_argument("--port", type=int, default=8130)
    p.add_argument("--host", default="127.0.0.1")
    a = ap.parse_args(argv)

    if a.cmd == "scenarios":
        for k, v in scenarios.SCENARIOS.items():
            print(f"{k:16s} {v['title']}\n{'':16s} {v['expect']}")
        return 0
    if a.cmd == "round":
        d = tempfile.mkdtemp(prefix="lineupbot-")
        ad = scenarios.build(a.scenario, d)
        st = Store(d)
        print(f"情境:{scenarios.SCENARIOS[a.scenario]['title']}\n{scenarios.SCENARIOS[a.scenario]['summary']}")
        ad.advance(a.advance)
        code = 0
        for i in range(a.rounds):
            if i:
                ad.advance(10)
            res = rnd.run(st, ad, a.run)
            print_round(res)
            code = max(code, res["code"])
        return code
    if a.cmd == "mlb":
        from .mlb import demo as mlb_demo
        if a.scenario not in mlb_demo.SCENARIOS:
            print("情境:" + "、".join(mlb_demo.SCENARIOS))
            return 2
        res = mlb_demo.run(a.scenario, a.rounds)
        sc = res["scenario"]
        print(f"情境:{sc['title']}")
        print(sc["summary"])
        print(f"預期:{sc['expect']}\n")
        print("先發者嚴重度:" + ";".join(f"{k} {v}" for k, v in res["severity"].items()))
        for x in res["actions"]:
            print(" " + x)
        return 0
    if a.cmd == "demo":
        from .web.server import serve
        return serve(a.host, a.port)
    ap.print_help()
    return 0


if __name__ == "__main__":
    sys.exit(main())
