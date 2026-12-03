# -*- coding: utf-8 -*-
"""v1.6.1 中継サーバーへの自己登録（複数LINE公式アカウント対応）の検証

R: relay_client.register_channel の応答分類（ローカル HTTP サーバーで実通信）
A: relay_client.AuthRecovery の登録判断（連打しない・猶予・バックオフ・冷却）
P: app._poll_worker の 401 → 自動登録 → 即再ポーリング（relay_client を差し替えて実ループを回す）
"""
import importlib.util
import json
import os
import sys
import threading
import types
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest import mock

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
APP_PATH = os.path.join(BASE_DIR, "app.pyw")
sys.path.insert(0, BASE_DIR)

import relay_client  # noqa: E402

SECRET = "0123456789abcdef0123456789abcdef"
TOKEN = "TOKENabc+/=" + "x" * 100


def _load_app_module(name="appmod_register"):
    spec = importlib.util.spec_from_file_location(name, APP_PATH)
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


# ---------------------------------------------------------------------------
# R: register_channel
# ---------------------------------------------------------------------------
class _ScriptedHandler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def do_POST(self):
        srv = self.server
        n = int(self.headers.get("Content-Length") or 0)
        srv.requests.append({
            "path": self.path,
            "headers": dict(self.headers),
            "body": self.rfile.read(n).decode("utf-8"),
        })
        status, body = srv.reply
        raw = body if isinstance(body, bytes) else json.dumps(body).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)


class TestRegisterChannel(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.srv = ThreadingHTTPServer(("127.0.0.1", 0), _ScriptedHandler)
        cls.srv.requests = []
        cls.srv.reply = (200, {"status": "ok"})
        cls.url = f"http://127.0.0.1:{cls.srv.server_address[1]}"
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()
        cls.srv.server_close()

    def setUp(self):
        self.srv.requests.clear()

    def _call(self, status, body):
        self.srv.reply = (status, body)
        return relay_client.register_channel(self.url + "/", SECRET, TOKEN, timeout=5)

    def _assert_no_secret(self, exc):
        text = str(exc) + repr(exc)
        self.assertNotIn(SECRET, text)
        self.assertNotIn(TOKEN, text)

    def test_r1_ok_new_channel(self):
        self.assertEqual(self._call(200, {"status": "ok", "legacy": False}), {"legacy": False})
        req = self.srv.requests[0]
        self.assertEqual(req["path"], "/register")                   # 末尾スラッシュの二重化なし
        self.assertEqual(req["headers"].get("User-Agent"), relay_client.USER_AGENT)
        self.assertNotIn("Authorization", req["headers"])            # 秘密は本文のみ
        self.assertEqual(json.loads(req["body"]), {"secret": SECRET, "accessToken": TOKEN})

    def test_r2_ok_legacy(self):
        self.assertEqual(self._call(200, {"status": "ok", "legacy": True}), {"legacy": True})

    def test_r3_permanent_rejections(self):
        cases = [
            (400, {"error": "bad_format"}, "bad_format"),
            (413, {"error": "too_large"}, "bad_format"),
            (403, {"error": "token_invalid"}, "token_invalid"),
            (403, {"error": "secret_mismatch"}, "secret_mismatch"),
            (403, {"error": "something_else"}, "token_invalid"),     # 未知の理由は token 扱い
            (403, b"not json", "token_invalid"),
            (404, {"error": "not found"}, "unsupported"),           # 旧 Worker
            (405, b"", "unsupported"),
            (507, {"error": "registry_full"}, "registry_full"),
        ]
        for status, body, reason in cases:
            with self.subTest(status=status, body=body):
                with self.assertRaises(relay_client.RelayRegisterError) as cm:
                    self._call(status, body)
                self.assertEqual(cm.exception.reason, reason)
                self._assert_no_secret(cm.exception)

    def test_r4_transient_is_not_permanent(self):
        for status, body in [(502, {"error": "line_unavailable"}),
                             (502, {"error": "probe_inconclusive"}),
                             (500, b""), (503, b""), (429, b""),
                             (200, b"not json"), (200, {"status": "ng"}), (200, [1, 2])]:
            with self.subTest(status=status, body=body):
                with self.assertRaises(relay_client.RelayError) as cm:
                    self._call(status, body)
                self.assertNotIsInstance(cm.exception, relay_client.RelayRegisterError)
                self._assert_no_secret(cm.exception)

    def test_r5_connection_refused_is_transient(self):
        with self.assertRaises(relay_client.RelayError) as cm:
            relay_client.register_channel("http://127.0.0.1:1", SECRET, TOKEN, timeout=3)
        self.assertNotIsInstance(cm.exception, relay_client.RelayRegisterError)
        self._assert_no_secret(cm.exception)


# ---------------------------------------------------------------------------
# A: AuthRecovery
# ---------------------------------------------------------------------------
class TestAuthRecovery(unittest.TestCase):
    def test_a1_first_failure_registers_immediately(self):
        r = relay_client.AuthRecovery()
        self.assertTrue(r.should_register(0))

    def test_a2_after_ok_grace_then_no_spam(self):
        r = relay_client.AuthRecovery()
        r.record("ok", 100)
        self.assertTrue(r.in_grace(100))
        self.assertTrue(r.in_grace(129.9))
        self.assertFalse(r.in_grace(130))
        self.assertFalse(r.should_register(100 + 599))
        self.assertTrue(r.should_register(100 + 600))

    def test_a3_transient_backoff(self):
        r = relay_client.AuthRecovery()
        r.record("transient", 0)
        self.assertFalse(r.should_register(9))
        self.assertTrue(r.should_register(10))
        r.record("transient", 10)
        self.assertFalse(r.should_register(39))
        self.assertTrue(r.should_register(40))
        for _ in range(10):
            r.record("transient", 1000)
        self.assertFalse(r.should_register(1299))
        self.assertTrue(r.should_register(1300))     # 最大5分間隔

    def test_a4_permanent_cooldown(self):
        for reason in ("token_invalid", "secret_mismatch", "bad_format", "registry_full", "unsupported"):
            r = relay_client.AuthRecovery()
            r.record(reason, 0)
            self.assertFalse(r.should_register(1799), reason)
            self.assertTrue(r.should_register(1800), reason)
            self.assertFalse(r.in_grace(1), reason)

    def test_a5_poll_ok_clears_only_transient(self):
        r = relay_client.AuthRecovery()
        r.record("transient", 0)
        r.on_poll_ok()
        self.assertTrue(r.should_register(1))         # 一時失敗は忘れて即やり直せる
        r.record("secret_mismatch", 0)
        r.on_poll_ok()                                  # 交互の成否で冷却が消えない（LINE 60回/時の保護）
        self.assertFalse(r.should_register(1))
        r.record("ok", 0)
        r.on_poll_ok()
        self.assertFalse(r.should_register(1))


# ---------------------------------------------------------------------------
# P: _poll_worker の自動登録
# ---------------------------------------------------------------------------
class _Clock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t


class TestPollWorkerAutoRegister(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.M = _load_app_module()

    def _fake_app(self):
        M = self.M
        app = types.SimpleNamespace()
        app.logs = []
        app._log_safe = app.logs.append
        app.business_hours = {}
        app.var_holiday_respond = types.SimpleNamespace(get=lambda: False)
        app._relay_fail_counts = {}
        app.dispatched = []

        def _dispatch(ev):
            app.dispatched.append(ev)
            return "done"
        app._dispatch_event = _dispatch
        app.AUTH_FAIL_POLL_SEC = 0
        app._register_relay_channel = types.MethodType(
            M.LinePrintReceiver._register_relay_channel, app)
        return app

    def _run(self, app, poll_script, register_script, max_polls=60, clock_step=5.0, token=TOKEN):
        """poll_script(i) -> dict または例外を投げる。register_script(i) -> dict または例外。"""
        M = self.M
        stop = threading.Event()
        clock = _Clock()
        calls = {"poll": 0, "register": 0, "ack": []}

        def fake_poll(url, secret, timeout=10, ssl_ctx=None):
            i = calls["poll"]
            calls["poll"] += 1
            clock.t += clock_step
            if calls["poll"] >= max_polls:
                stop.set()
            return poll_script(i)

        def fake_register(url, secret, token, ssl_ctx=None, timeout=None):
            i = calls["register"]
            calls["register"] += 1
            return register_script(i)

        def fake_ack(url, secret, keys, timeout=10, ssl_ctx=None):
            calls["ack"].extend(keys)
            return len(keys)

        with mock.patch.object(M.relay_client, "poll_events", fake_poll), \
                mock.patch.object(M.relay_client, "register_channel", fake_register), \
                mock.patch.object(M.relay_client, "ack_events", fake_ack), \
                mock.patch.object(M.routing, "poll_interval_seconds", lambda *a, **k: 0), \
                mock.patch.object(M.time, "monotonic", clock):
            M.LinePrintReceiver._poll_worker(app, "http://relay.invalid", SECRET, stop, token=token)
        return calls

    @staticmethod
    def _evt(i):
        return {"events": [{"key": f"evt:{i}_0000_m{i}",
                            "event": {"type": "message", "message": {"id": f"m{i}", "type": "image"}}}]}

    def test_p1_401_then_register_then_receive(self):
        app = self._fake_app()
        state = {"registered": False}

        def poll(i):
            if not state["registered"]:
                raise relay_client.RelayAuthError("401")
            return self._evt(i) if i == 1 else {"events": []}

        def register(i):
            state["registered"] = True
            return {"legacy": False}

        calls = self._run(app, poll, register, max_polls=5)
        self.assertEqual(calls["register"], 1)
        self.assertEqual(calls["poll"], 5)
        self.assertEqual(len(app.dispatched), 1)                 # 二重処理なし
        self.assertEqual(calls["ack"], ["evt:1_0000_m1"])
        joined = "\n".join(app.logs)
        self.assertIn("登録しました", joined)
        self.assertNotIn("Channel Secret が正しいか", joined)    # v1.6.0 の誤誘導文は出ない
        self.assertNotIn(SECRET, joined)
        self.assertNotIn(TOKEN, joined)

    def test_p2_secret_mismatch_no_spam(self):
        app = self._fake_app()

        def poll(i):
            raise relay_client.RelayAuthError("401")

        def register(i):
            raise relay_client.RelayRegisterError("secret_mismatch")

        # 60 回 × 5 秒 = 300 秒: 冷却 30 分なので登録は 1 回だけ
        calls = self._run(app, poll, register, max_polls=60)
        self.assertEqual(calls["register"], 1)
        joined = "\n".join(app.logs)
        self.assertEqual(joined.count("Channel Secret がこのLINE"), 1)
        self.assertNotIn(SECRET, joined)

    def test_p3_register_ok_but_still_401_no_loop(self):
        app = self._fake_app()

        def poll(i):
            raise relay_client.RelayAuthError("401")

        calls = self._run(app, poll, lambda i: {"legacy": False}, max_polls=100, clock_step=3.0)
        # 300 秒間: 登録は初回のみ（次は 600 秒後）。猶予 30 秒後は案内ログ（抑制付き）
        self.assertEqual(calls["register"], 1)
        joined = "\n".join(app.logs)
        self.assertIn("登録は済んでいます", joined)
        self.assertLessEqual(joined.count("登録は済んでいます"), 5)

    def test_p4_transient_backoff(self):
        app = self._fake_app()

        def poll(i):
            raise relay_client.RelayAuthError("401")

        def register(i):
            raise relay_client.RelayError("502")

        calls = self._run(app, poll, register, max_polls=60, clock_step=5.0)
        # 300 秒間: t=0,10,40,100,220 前後 → 5 回程度。毎ポーリング(60回)ではない
        self.assertGreaterEqual(calls["register"], 4)
        self.assertLessEqual(calls["register"], 6)

    def test_p5_legacy_store_never_registers(self):
        app = self._fake_app()
        calls = self._run(app, lambda i: {"events": []}, lambda i: self.fail("register called"),
                          max_polls=20)
        self.assertEqual(calls["register"], 0)

    def test_p6_503_also_triggers_register(self):
        app = self._fake_app()
        state = {"registered": False}

        def poll(i):
            if not state["registered"]:
                raise relay_client.RelayUnavailableError("503")
            return {"events": []}

        def register(i):
            state["registered"] = True
            return {"legacy": False}

        calls = self._run(app, poll, register, max_polls=4)
        self.assertEqual(calls["register"], 1)

    def test_p8_stopped_during_register_is_silent(self):
        """/register（最大45秒）の最中に受信停止 → 戻っても何もログせず、再ポーリングもしない
        （停止→再起動後に旧スレッドが「登録しました」等を出して新しい受信と混ざるのを防ぐ）"""
        outcomes = [
            lambda: {"legacy": False},
            lambda: {"legacy": True},
            lambda: (_ for _ in ()).throw(relay_client.RelayRegisterError("secret_mismatch")),
            lambda: (_ for _ in ()).throw(relay_client.RelayError("502")),
        ]
        for make in outcomes:
            with self.subTest(outcome=make):
                M = self.M
                app = self._fake_app()
                stop = threading.Event()
                calls = {"poll": 0}

                def poll(url, secret, timeout=10, ssl_ctx=None):
                    calls["poll"] += 1
                    raise relay_client.RelayAuthError("401")

                def register(url, secret, token, ssl_ctx=None, timeout=None):
                    stop.set()          # 登録の応答待ちの間に「停止」が押された
                    return make()

                with mock.patch.object(M.relay_client, "poll_events", poll), \
                        mock.patch.object(M.relay_client, "register_channel", register), \
                        mock.patch.object(M.routing, "poll_interval_seconds", lambda *a, **k: 0):
                    M.LinePrintReceiver._poll_worker(app, "http://relay.invalid", SECRET, stop, token=TOKEN)
                self.assertEqual(calls["poll"], 1)                       # 再ポーリングしない
                regs = [m for m in app.logs if "登録" in m or "認証" in m]
                self.assertEqual(regs, [], app.logs)                     # 登録結果のログを出さない

    def test_p7_unsupported_worker_logs_once(self):
        app = self._fake_app()

        def poll(i):
            raise relay_client.RelayAuthError("401")

        def register(i):
            raise relay_client.RelayRegisterError("unsupported")

        calls = self._run(app, poll, register, max_polls=60)
        self.assertEqual(calls["register"], 1)
        self.assertEqual("\n".join(app.logs).count("自動登録に未対応"), 1)


if __name__ == "__main__":
    unittest.main()
