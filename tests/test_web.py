"""管理網頁的安全:身分標頭、CSRF(Origin / Content-Type / token)、drop 授權需確認、HTTP 方法。"""
import http.client
import json
import os
import re
import shutil
import tempfile
import threading
import unittest

from lineupbot.web import server

LOGIN = "tester@example.com"


class WebSecurity(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        os.environ["ALLOWED_LOGIN"] = LOGIN
        cls.root = tempfile.mkdtemp()
        cls.srv = server.make_server("127.0.0.1", 0, cls.root)
        cls.port = cls.srv.server_address[1]
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()
        cls.srv.server_close()
        os.environ.pop("ALLOWED_LOGIN", None)
        shutil.rmtree(cls.root, ignore_errors=True)

    def req(self, method, path, body=None, headers=None, login=LOGIN):
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        h = {"Host": f"127.0.0.1:{self.port}"}
        if login:
            h["Tailscale-User-Login"] = login
        h.update(headers or {})
        data = json.dumps(body).encode() if isinstance(body, dict) else body
        c.request(method, path, body=data, headers=h)
        r = c.getresponse()
        return r.status, r.read().decode("utf-8", "replace")

    def token(self):
        _, html = self.req("GET", "/")
        return re.search(r'const TOKEN="([^"]+)"', html).group(1)

    def post(self, path, body, **over):
        h = {"Content-Type": "application/json", "Origin": f"http://127.0.0.1:{self.port}",
             "X-Demo-Token": self.token()}
        h.update(over)
        return self.req("POST", path, body, {k: v for k, v in h.items() if v is not None})

    def test_identity_header_required(self):
        self.assertEqual(self.req("GET", "/api/state", login=None)[0], 403)
        self.assertEqual(self.req("GET", "/api/state", login="someone@else.test")[0], 403)
        self.assertEqual(self.req("GET", "/api/state")[0], 200)

    def test_csrf_checks(self):
        self.assertEqual(self.post("/api/advance", {"minutes": 10}, **{"X-Demo-Token": "wrong"})[0], 403)
        self.assertEqual(self.post("/api/advance", {"minutes": 10}, Origin="https://evil.test")[0], 403)
        self.assertEqual(self.post("/api/advance", {"minutes": 10}, Origin=None)[0], 403)
        self.assertEqual(self.post("/api/advance", b"minutes=10", **{"Content-Type": "application/x-www-form-urlencoded"})[0], 403)
        self.assertEqual(self.post("/api/advance", {"minutes": 10})[0], 200)

    def test_drop_authorizations_need_confirm(self):
        self.post("/api/scenario", {"name": "waiver_clears"})
        s, b = self.post("/api/reserve/create", {"add_id": "f03", "drop_id": "p12"})
        self.assertEqual(s, 400)
        s, _ = self.post("/api/reserve/create", {"add_id": "f03", "drop_id": "p12", "confirm": True})
        self.assertEqual(s, 200)
        self.assertEqual(self.post("/api/round", {"really": True})[0], 400)
        self.assertEqual(self.post("/api/pause", {"paused": True})[0], 200)
        self.assertEqual(self.post("/api/pause", {"paused": False})[0], 400)        # 恢復要確認

    def test_other_methods_rejected_and_headers_set(self):
        self.assertEqual(self.req("PUT", "/api/state")[0], 405)
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        c.request("GET", "/", headers={"Tailscale-User-Login": LOGIN})
        r = c.getresponse()
        r.read()
        self.assertIn("frame-ancestors 'none'", r.getheader("Content-Security-Policy"))
        self.assertEqual(r.getheader("X-Frame-Options"), "DENY")

    def test_page_marks_demo(self):
        _, html = self.req("GET", "/")
        self.assertIn("DEMO:模擬資料,未連接任何 Yahoo 帳號", html)


if __name__ == "__main__":
    unittest.main()
