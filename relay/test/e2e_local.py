# -*- coding: utf-8 -*-
"""中継 Worker のローカル E2E（wrangler dev --local + 模擬 LINE API）。本番には一切触れない。

使い方（wrangler は日本語パスでクラッシュするため ASCII パスへコピーして起動）:
  1. relay/ を D:\\temp\\lpr-relay-dev へコピー
  2. D:\\temp\\lpr-relay-dev\\.dev.vars に
       LINE_CHANNEL_SECRET=<下の LEGACY_SECRET>
       LINE_API_BASE=http://127.0.0.1:18080
       PUBLIC_ORIGIN=http://127.0.0.1:8787   （wrangler.toml の本番値を上書き）
  3. 本スクリプトを起動（模擬 LINE を 18080 で立てる）→ 準備ができたら wrangler dev --local --port 8787
     本スクリプトは Worker の起動を待ってから検査を始める
  python e2e_local.py [worker_url]

秘密はすべて検査用のダミー値。
"""
import base64
import concurrent.futures
import hashlib
import hmac
import json
import os
import sys
import threading
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
import relay_client  # noqa: E402

WORKER = (sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:8787").rstrip("/")
MOCK_PORT = 18080
UA = relay_client.USER_AGENT

LEGACY_SECRET = "1" * 32
LEGACY_DEST = "U" + "1" * 32


def hexid(n):
    return hashlib.sha256(str(n).encode()).hexdigest()[:32]


# 模擬 LINE: token → {"dest", "secret"}（secret は LINE が今署名に使う値）
CHANNELS = {}
for i in range(1, 60):
    CHANNELS[f"tok-{i:03d}-" + "x" * 30] = {"dest": "U" + hexid(f"d{i}"), "secret": hexid(f"s{i}")}
# 特殊トークン
T_5XX = "tok-5xx-" + "x" * 30
T_PROBE_DOWN = "tok-probedown-" + "x" * 30
CHANNELS[T_PROBE_DOWN] = {"dest": "U" + hexid("dpd"), "secret": hexid("spd")}
# レガシーチャネルの token（レガシー Secret の再発行シナリオ用）
T_LEGACY = "tok-legacy-" + "x" * 30
CHANNELS[T_LEGACY] = {"dest": LEGACY_DEST, "secret": LEGACY_SECRET}
MOCK_LOG = []


def tok(i):
    return f"tok-{i:03d}-" + "x" * 30


def sign(secret, body):
    return base64.b64encode(hmac.new(secret.encode(), body, hashlib.sha256).digest()).decode()


class MockLine(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _json(self, status, obj):
        raw = json.dumps(obj).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def _token(self):
        a = self.headers.get("Authorization", "")
        return a[7:] if a.startswith("Bearer ") else ""

    def do_GET(self):
        t = self._token()
        MOCK_LOG.append(("GET", self.path))
        if self.path != "/v2/bot/info":
            return self._json(404, {})
        if t == T_5XX:
            return self._json(500, {"message": "boom"})
        ch = CHANNELS.get(t)
        if not ch:
            return self._json(401, {"message": "Authentication failed"})
        return self._json(200, {"userId": ch["dest"], "basicId": "@x", "displayName": "mock"})

    def do_POST(self):
        t = self._token()
        n = int(self.headers.get("Content-Length") or 0)
        req = json.loads(self.rfile.read(n) or b"{}")
        MOCK_LOG.append(("POST", self.path))
        if self.path != "/v2/bot/channel/webhook/test":
            return self._json(404, {})
        ch = CHANNELS.get(t)
        if not ch:
            return self._json(401, {"message": "Authentication failed"})
        if t == T_PROBE_DOWN:
            return self._json(200, {"success": False, "statusCode": 0, "reason": "COULD_NOT_CONNECT"})
        # 安全装置: 本番 Worker（wrangler.toml の PUBLIC_ORIGIN）へは絶対に送らない
        if not str(req.get("endpoint", "")).startswith(("http://127.0.0.1:", "http://localhost:")):
            MOCK_LOG.append(("REFUSED", "non-local endpoint"))
            return self._json(200, {"success": False, "statusCode": 0, "reason": "COULD_NOT_CONNECT"})
        # LINE と同じく destination 付き空イベントを、チャネルの現在の Secret で署名して送る
        body = json.dumps({"destination": ch["dest"], "events": []}).encode()
        r = urllib.request.Request(req["endpoint"], data=body, method="POST", headers={
            "Content-Type": "application/json", "X-Line-Signature": sign(ch["secret"], body),
            "User-Agent": "LineBotWebhook/2.0"})
        try:
            with urllib.request.urlopen(r, timeout=10) as resp:
                st = resp.status
        except urllib.error.HTTPError as e:
            st = e.code
        except Exception:
            st = 0
        ok = st == 200
        return self._json(200, {"success": ok, "statusCode": st,
                                "reason": "OK" if ok else "ERROR_STATUS_CODE", "detail": str(st)})


# ---------------------------------------------------------------------------
def http(method, path, body=None, headers=None, raw=None):
    h = {"User-Agent": UA}
    h.update(headers or {})
    data = raw if raw is not None else (json.dumps(body).encode() if body is not None else None)
    if data is not None:
        h.setdefault("Content-Type", "application/json")
    r = urllib.request.Request(WORKER + path, data=data, method=method, headers=h)
    try:
        with urllib.request.urlopen(r, timeout=60) as resp:
            return resp.status, json.loads(resp.read() or b"null")
    except urllib.error.HTTPError as e:
        try:
            return e.code, json.loads(e.read() or b"null")
        except Exception:
            return e.code, None


def webhook(secret, dest, events, sig_override=None):
    body = json.dumps({"destination": dest, "events": events}).encode()
    sig = sig_override if sig_override is not None else sign(secret, body)
    return http("POST", "/webhook", raw=body, headers={"X-Line-Signature": sig})


def poll(bearer):
    return http("GET", "/poll", headers={"Authorization": f"Bearer {bearer}"})


def ack(bearer, keys):
    return http("POST", "/ack", body={"keys": keys}, headers={"Authorization": f"Bearer {bearer}"})


def register(secret, token):
    return http("POST", "/register", body={"secret": secret, "accessToken": token})


def img(mid):
    return {"type": "message", "message": {"type": "image", "id": mid},
            "source": {"type": "user", "userId": "U" + "e" * 32}, "webhookEventId": "W" + mid}


RESULTS = []


def check(name, cond, detail=""):
    RESULTS.append((name, bool(cond)))
    print(("PASS " if cond else "FAIL ") + name + (f"  [{detail}]" if detail and not cond else ""))


def ids(poll_resp):
    st, j = poll_resp
    return sorted(e["event"]["message"]["id"] for e in (j or {}).get("events", []) if "message" in e["event"])


def keys(poll_resp):
    return [e["key"] for e in (poll_resp[1] or {}).get("events", [])]


def app_flow(token):
    import importlib.util
    import types
    from unittest import mock
    app_path = os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))),
                            "app.pyw")
    spec = importlib.util.spec_from_file_location("appmod_e2e", app_path)
    M = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(M)
    secret, dest = CHANNELS[token]["secret"], CHANNELS[token]["dest"]

    def fake_app(name):
        app = types.SimpleNamespace(name=name, logs=[], dispatched=[], _relay_fail_counts={},
                                    business_hours={}, AUTH_FAIL_POLL_SEC=1)
        app._log_safe = app.logs.append
        app.var_holiday_respond = types.SimpleNamespace(get=lambda: False)

        def _dispatch(ev):
            app.dispatched.append(ev.get("message", {}).get("id"))
            return "done"
        app._dispatch_event = _dispatch
        app._register_relay_channel = types.MethodType(M.LinePrintReceiver._register_relay_channel, app)
        return app

    st, _ = webhook(secret, dest, [img("PRE")])
    check("A0 webhook before registration is 403 (not stored)", st == 403)
    apps = [fake_app("pc1"), fake_app("pc2")]
    stop = threading.Event()
    with mock.patch.object(M.routing, "poll_interval_seconds", lambda *a, **k: 1):
        ths = [threading.Thread(target=M.LinePrintReceiver._poll_worker,
                                args=(a, WORKER, secret, stop), kwargs={"token": token}, daemon=True)
               for a in apps]
        for t in ths:
            t.start()
        deadline = time.time() + 60
        while time.time() < deadline and not all(
                any("登録しました" in m for m in a.logs) for a in apps):
            time.sleep(0.5)
        check("A1 both PCs auto-registered", all(any("登録しました" in m for m in a.logs) for a in apps),
              [a.logs for a in apps])
        st, _ = webhook(secret, dest, [img("APP1")])
        check("A2 webhook after registration 200", st == 200)
        deadline = time.time() + 30
        while time.time() < deadline and not any("APP1" in a.dispatched for a in apps):
            time.sleep(0.5)
        time.sleep(3)
        stop.set()
        for t in ths:
            t.join(15)
    n = sum(a.dispatched.count("APP1") for a in apps)
    check("A3 event received by the app loop", n >= 1, [a.dispatched for a in apps])
    print(f"INFO A3b APP1 dispatched {n} time(s) across 2 PCs (同一アカウントを2台で受けると両方が"
          "処理し得る: 既存の仕様。多重起動ガードは1台内のみ)")
    check("A4 acked (queue empty)", poll(secret) == (200, {"events": []}))
    joined = "\n".join(m for a in apps for m in a.logs)
    check("A5 no secret/token in app logs", secret not in joined and token not in joined)
    check("A6 no misleading v1.6.0 message", "Channel Secret が正しいか" not in joined)


def main():
    srv = ThreadingHTTPServer(("127.0.0.1", MOCK_PORT), MockLine)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    print(f"mock LINE on {MOCK_PORT}; waiting for worker {WORKER} ...")
    for _ in range(120):
        try:
            st, _ = http("GET", "/nope")
            if st == 404:
                break
        except Exception:
            time.sleep(1)
    else:
        print("worker not reachable")
        return 2

    s1, s2 = CHANNELS[tok(1)]["secret"], CHANNELS[tok(2)]["secret"]
    d1, d2 = CHANNELS[tok(1)]["dest"], CHANNELS[tok(2)]["dest"]

    # ---- L: レガシー経路（v2 と同一の振る舞い）----
    st, j = webhook(LEGACY_SECRET, LEGACY_DEST, [img("L1"), img("L2")])
    check("L1 legacy webhook 200 stored=2", st == 200 and j.get("stored") == 2, (st, j))
    st, j = webhook(LEGACY_SECRET, LEGACY_DEST, [img("Lx")], sig_override="A" * 43 + "=")
    check("L2 legacy bad signature 403", st == 403, (st, j))
    st, j = webhook(LEGACY_SECRET, LEGACY_DEST, [img("Lx")], sig_override="")
    check("L3 missing signature 403", st == 403, (st, j))
    pl = poll(LEGACY_SECRET)
    check("L4 legacy poll sees L1,L2", ids(pl) == ["L1", "L2"], pl)
    check("L5 unknown bearer 401", poll(s1)[0] == 401)
    check("L6 no bearer 401", http("GET", "/poll")[0] == 401)
    check("L7 unknown path 404", http("GET", "/register")[0] == 404)

    # ---- G: /register の入力検証・拒否 ----
    check("G1 bad json 400", http("POST", "/register", raw=b"{nope")[0] == 400)
    check("G2 bad secret format 400", register("zz", tok(1))[0] == 400)
    check("G3 bad token format 400", register(s1, "short")[0] == 400)
    check("G4 too large 413", http("POST", "/register", raw=b"{" + b" " * 5000 + b"}")[0] == 413)
    st, j = register(s1, "tok-unknown-" + "x" * 30)
    check("G5 invalid token 403 token_invalid", st == 403 and j.get("error") == "token_invalid", (st, j))
    st, j = register(s1, T_5XX)
    check("G6 LINE 5xx -> 502", st == 502 and j.get("error") == "line_unavailable", (st, j))
    st, j = register(CHANNELS[T_PROBE_DOWN]["secret"], T_PROBE_DOWN)
    check("G7 probe inconclusive -> 502 (not registered)", st == 502 and j.get("error") == "probe_inconclusive", (st, j))
    check("G7b inconclusive left no registration", poll(CHANNELS[T_PROBE_DOWN]["secret"])[0] == 401)
    st, j = register(LEGACY_SECRET, tok(1))
    check("G8 legacy secret -> legacy:true", st == 200 and j == {"status": "ok", "legacy": True}, (st, j))
    st, j = register(s2, tok(1))   # token1 のチャネルに別の Secret
    check("G9 wrong secret -> 403 secret_mismatch", st == 403 and j.get("error") == "secret_mismatch", (st, j))
    check("G9b mismatch left no registration", poll(s2)[0] == 401)
    check("G10 probe junk nonce 404", http("POST", "/webhook?probe=xyz", raw=b"{}")[0] == 404)
    check("G11 probe unknown nonce 404", http("POST", "/webhook?probe=" + "a" * 32, raw=b"{}")[0] == 404)

    # ---- C: 登録 → 受信 → ACK、2 チャネル分離 ----
    st, j = register(s1, tok(1))
    check("C1 register ch1 ok", st == 200 and j == {"status": "ok", "legacy": False}, (st, j))
    st, j = register(s1, tok(1))
    check("C2 re-register same is idempotent", st == 200, (st, j))
    st, j = register(s2, tok(2))
    check("C3 register ch2 ok", st == 200, (st, j))
    check("C4 ch1 queue empty", poll(s1) == (200, {"events": []}))
    st, j = webhook(s1, d1, [img("A1")])
    check("C5 ch1 webhook 200", st == 200 and j.get("stored") == 1, (st, j))
    st, j = webhook(s2, d2, [img("B1")])
    check("C6 ch2 webhook 200", st == 200 and j.get("stored") == 1, (st, j))
    check("C7 ch2 signed with ch1 secret -> 403", webhook(s1, d2, [img("X")])[0] == 403)
    check("C8 claim ch1 dest with ch2 secret -> 403", webhook(s2, d1, [img("X")])[0] == 403)
    check("C9 unknown dest -> 403", webhook(s1, "U" + "9" * 32, [img("X")])[0] == 403)
    p1, p2, pl = poll(s1), poll(s2), poll(LEGACY_SECRET)
    check("C10 ch1 sees only A1", ids(p1) == ["A1"], p1)
    check("C11 ch2 sees only B1", ids(p2) == ["B1"], p2)
    check("C12 legacy unaffected (L1,L2 only)", ids(pl) == ["L1", "L2"], pl)
    st, j = ack(s2, keys(p1))      # 他チャネルのキーを ACK しても消えない
    check("C13 cross-channel ack does not delete", ids(poll(s1)) == ["A1"], (st, j))
    st, j = ack(s1, keys(p1))
    check("C14 ack ch1 -> gone", st == 200 and poll(s1) == (200, {"events": []}), (st, j))
    check("C15 ch2 still has B1", ids(poll(s2)) == ["B1"])
    st, j = http("GET", "/diag", headers={"Authorization": f"Bearer {s1}"})
    dests = {d["diag"].get("destination") for d in (j or {}).get("diagnostics", [])}
    check("C16 ch1 diag only own destination", st == 200 and dests == {d1}, (st, dests))
    st, j = http("GET", "/diag", headers={"Authorization": f"Bearer {LEGACY_SECRET}"})
    dests = {d["diag"].get("destination") for d in (j or {}).get("diagnostics", [])}
    check("C17 legacy diag only legacy destination", st == 200 and dests == {LEGACY_DEST}, (st, dests))

    # ---- S: Secret 再発行（新 Secret 側の webhook を取りこぼさない）----
    old = s1
    new = hexid("s1-reissued")
    CHANNELS[tok(1)]["secret"] = new           # LINE 側で再発行
    st, j = register(old, tok(1))              # 旧 Secret の PC が登録し直そうとする
    check("S1 stale secret re-register rejected", st == 403 and j.get("error") == "secret_mismatch", (st, j))
    st, j = register(new, tok(1))
    check("S2 new secret re-register ok", st == 200, (st, j))
    st, j = webhook(new, d1, [img("A2")])
    check("S3 webhook with new secret 200 (cache refreshed)", st == 200 and j.get("stored") == 1, (st, j))
    check("S4 webhook with old secret 403", webhook(old, d1, [img("X")])[0] == 403)
    check("S5 poll with new secret sees A2", ids(poll(new)) == ["A2"])
    st_old = poll(old)[0]
    print(f"INFO S6 poll with old secret right after re-register -> {st_old} "
          "(同一 isolate はキャッシュ即時削除で 401。他 isolate では最大5分 200 の可能性)")

    # ---- R: レガシーチャネルの Secret を再発行して自己登録（env は旧値のまま）----
    st, j = webhook(LEGACY_SECRET, LEGACY_DEST, [img("L3")])
    check("R0 legacy event before reissue stored", st == 200)
    leg_new = hexid("legacy-reissued")
    CHANNELS[T_LEGACY]["secret"] = leg_new
    st, j = register(leg_new, T_LEGACY)
    check("R1 legacy channel self-registers with new secret", st == 200 and j.get("legacy") is False, (st, j))
    st, j = webhook(leg_new, LEGACY_DEST, [img("L4")])
    check("R2 new-secret webhook goes to ch queue", st == 200 and ids(poll(leg_new)) == ["L4"], (st, j))
    check("R3 old legacy queue intact (L1,L2,L3)", ids(poll(LEGACY_SECRET)) == ["L1", "L2", "L3"])

    # ---- A: アプリの実ループ（_poll_worker + 実 relay_client）。2 台の PC が同時に起動 ----
    app_flow(tok(4))

    # ---- Q: 上限と同時登録 ----
    # 現在の登録: ch1, ch2, legacy-dest, ch4 = 4 件。49 件まで 45 件を登録（tok 5..49）
    for i in range(5, 50):
        st, j = register(CHANNELS[tok(i)]["secret"], tok(i))
        if st != 200:
            check(f"Q0 fill registry #{i}", False, (st, j))
            break
    # 残り 1 枠に 2 チャネルが同時に登録 → ちょうど 1 つだけ成功
    with concurrent.futures.ThreadPoolExecutor(2) as ex:
        futs = [ex.submit(register, CHANNELS[tok(i)]["secret"], tok(i)) for i in (50, 51)]
        sts = sorted(f.result()[0] for f in futs)
    check("Q00 last slot race: exactly one 200, one 507", sts == [200, 507], sts)
    st, j = register(CHANNELS[tok(55)]["secret"], tok(55))
    check("Q1 51st channel -> 507", st == 507 and j.get("error") == "registry_full", (st, j))
    st, j = register(s2, tok(2))
    check("Q2 existing channel update allowed at cap", st == 200, (st, j))
    # 同じチャネルへ正しい Secret と誤った Secret を同時に登録 → 正しい方だけが残る
    with concurrent.futures.ThreadPoolExecutor(4) as ex:
        futs = [ex.submit(register, CHANNELS[tok(5)]["secret"], tok(5)),
                ex.submit(register, hexid("wrong5"), tok(5)),
                ex.submit(register, CHANNELS[tok(5)]["secret"], tok(5)),
                ex.submit(register, hexid("wrong5b"), tok(5))]
        sts = sorted(f.result()[0] for f in futs)
    check("Q3 concurrent right/wrong secret: right ok, wrong 403", sts == [200, 200, 403, 403], sts)
    st, _ = webhook(CHANNELS[tok(5)]["secret"], CHANNELS[tok(5)]["dest"], [img("Q3")])
    check("Q4 after race, correct secret still verifies", st == 200)
    check("Q5 wrong secret not pollable", poll(hexid("wrong5"))[0] == 401)

    # ---- P: アプリの relay_client で実経路 ----
    t9 = tok(56)
    try:
        relay_client.register_channel(WORKER, CHANNELS[t9]["secret"], t9, timeout=30)
        check("P1 relay_client register at cap raises", False)
    except relay_client.RelayRegisterError as e:
        check("P1 relay_client maps 507 -> registry_full", e.reason == "registry_full", e.reason)
    try:
        relay_client.register_channel(WORKER, hexid("bad"), tok(2), timeout=30)
        check("P2 relay_client mismatch raises", False)
    except relay_client.RelayRegisterError as e:
        check("P2 relay_client maps secret_mismatch", e.reason == "secret_mismatch", e.reason)
    res = relay_client.register_channel(WORKER, s2, tok(2), timeout=30)
    check("P3 relay_client ok", res == {"legacy": False}, res)
    data = relay_client.poll_events(WORKER, s2)
    evs = relay_client.parse_poll_response(data)
    check("P4 relay_client poll ch2", [e["message"]["id"] for _, e in evs] == ["B1"], evs)
    check("P5 relay_client ack ch2", relay_client.ack_events(WORKER, s2, [k for k, _ in evs]) == 1)
    try:
        relay_client.poll_events(WORKER, hexid("nobody"))
        check("P6 unknown secret -> RelayAuthError", False)
    except relay_client.RelayAuthError:
        check("P6 unknown secret -> RelayAuthError", True)

    # LINE への呼び出しにトークン以外の秘密が出ていないか（模擬側ログはパスのみ）
    check("M1 mock LINE saw bot/info and webhook/test only",
          {p for _, p in MOCK_LOG} <= {"/v2/bot/info", "/v2/bot/channel/webhook/test"}, MOCK_LOG[:3])

    n_fail = sum(1 for _, ok in RESULTS if not ok)
    print(f"\n{len(RESULTS) - n_fail}/{len(RESULTS)} passed")
    srv.shutdown()
    return 1 if n_fail else 0


if __name__ == "__main__":
    sys.exit(main())
