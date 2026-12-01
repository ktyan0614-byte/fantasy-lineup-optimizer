"""去識別化掃描:repo 內不得出現 email、IP、真實聯盟網址樣式、cookie / token 樣式。

樣式字串用拼接組成,避免這個檔案自己被掃到。
"""
import os
import re
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SKIP_DIRS = {".git", "__pycache__", ".venv", "node_modules", ".pytest_cache"}
TEXT_EXT = {".py", ".md", ".html", ".json", ".yml", ".yaml", ".txt", ".toml", ".cfg", ".sh", ".ps1", ""}

PATTERNS = {
    # RFC 2606 保留給文件與測試的網域(example.com / *.test)不算
    "email": re.compile(r"[A-Za-z0-9._%+-]+@(?!example\.com)[A-Za-z0-9.-]+\.(?!test)[A-Za-z]{2,}"),
    "ipv4": re.compile(r"\b(?!127\.0\.0\.1\b)(?!0\.0\.0\.0\b)(\d{1,3}\.){3}\d{1,3}\b"),
    "league_url": re.compile(r"fantasysports" + r"\.yahoo\.com/nba/\d+"),
    "cookie_kv": re.compile(r"\b(" + "cr" + "umb" + r"|" + "Y=v" + r"|" + "T=z" + r")=\S{6,}"),
    "bearer": re.compile("Bear" + r"er\s+[A-Za-z0-9._-]{20,}"),
    "tailnet": re.compile(r"\.ts" + r"\.net\b"),
    "github_pat": re.compile("gh" + r"p_[A-Za-z0-9]{20,}|github_" + r"pat_[A-Za-z0-9_]{20,}"),
}
WORDS = ["Er" + "ic ", "home" + "server", "nt" + "fy.sh/", "Users" + "\\", "/c/" + "Users"]
# 使用者決定:只顯示 GitHub 帳號名稱(不放本名)。帳號名稱只能以完整形式出現在這兩個檔案
HANDLE = "kt" + "yan0614-byte"
HANDLE_OK_FILES = {"LICENSE", "README.md"}


def files():
    for d, dirs, fs in os.walk(ROOT):
        dirs[:] = [x for x in dirs if x not in SKIP_DIRS]
        for f in fs:
            p = os.path.join(d, f)
            if os.path.splitext(f)[1].lower() in TEXT_EXT:
                yield p


class DeidScan(unittest.TestCase):
    def test_no_identifying_strings(self):
        hits = []
        for p in files():
            try:
                with open(p, encoding="utf-8") as f:
                    txt = f.read()
            except UnicodeDecodeError:
                continue
            rel = os.path.relpath(p, ROOT)
            for name, rx in PATTERNS.items():
                for m in rx.finditer(txt):
                    if name == "email" and m.group(0).endswith("users.noreply.github.com"):
                        continue
                    hits.append(f"{rel}: {name}: {m.group(0)[:40]}")
            for w in WORDS:
                if w.lower() in txt.lower():
                    hits.append(f"{rel}: word: {w}")
            for m in re.finditer("kt" + "yan", txt, re.I):
                full = txt[m.start():m.start() + len(HANDLE)]
                if full != HANDLE or os.path.basename(p) not in HANDLE_OK_FILES:
                    hits.append(f"{rel}: handle: {txt[m.start():m.start() + 20]}")
        self.assertEqual(hits, [])


if __name__ == "__main__":
    unittest.main()
