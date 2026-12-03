# -*- coding: utf-8 -*-
"""中継 Worker の障害隔離テスト（wrangler dev --local + 模擬 LINE。本番には触れない）

F: 登録チャネル側の掃除（ch_events の DELETE）を意図的に失敗させても、レガシー（既存店舗）の
   /webhook は 200 で保存され、/poll・/ack・/diag も動くこと
   注入方法: 停止中の DO の SQLite で ch_events をビューに置き換える（DELETE が必ず失敗する）
O: PUBLIC_ORIGIN 未設定（空）なら /register は 503 not_configured（fail-closed）、レガシーは無影響

使い方（wrangler は日本語パスで落ちるので ASCII の作業フォルダを使う）:
  python e2e_fault_local.py <wrangler.cmd のパス> <ASCII の作業フォルダ>
  例: python e2e_fault_local.py D:\\temp\\lpr-tools\\node_modules\\.bin\\wrangler.cmd D:\\temp\\lpr-fault
"""
import glob
import importlib.util
import os
import shutil
import sqlite3
import subprocess
import sys
import threading
import time
from http.server import ThreadingHTTPServer

HERE = os.path.dirname(os.path.abspath(__file__))
RELAY = os.path.dirname(HERE)
WRANGLER, WORK = sys.argv[1], sys.argv[2]
STATE = os.path.join(WORK, "state")

spec = importlib.util.spec_from_file_location("e2e", os.path.join(HERE, "e2e_local.py"))
e = importlib.util.module_from_spec(spec)
_argv, sys.argv = sys.argv, ["e2e_local.py", "http://127.0.0.1:8787"]
spec.loader.exec_module(e)
sys.argv = _argv

BASE_VARS = ("LINE_CHANNEL_SECRET=" + e.LEGACY_SECRET + "\n"
             "LINE_API_BASE=http://127.0.0.1:" + str(e.MOCK_PORT) + "\n")


def prepare(public_origin):
    os.makedirs(WORK, exist_ok=True)
    shutil.rmtree(os.path.join(WORK, "src"), ignore_errors=True)
    shutil.copytree(os.path.join(RELAY, "src"), os.path.join(WORK, "src"))
    shutil.copy(os.path.join(RELAY, "wrangler.toml"), WORK)
    with open(os.path.join(WORK, ".dev.vars"), "w", encoding="utf-8", newline="\n") as f:
        f.write(BASE_VARS + "PUBLIC_ORIGIN=" + public_origin + "\n")


def start(logname):
    log = open(os.path.join(WORK, logname), "w", encoding="utf-8")
    p = subprocess.Popen([WRANGLER, "dev", "--local", "--port", "8787", "--ip", "127.0.0.1",
                          "--persist-to", STATE], cwd=WORK, stdout=log, stderr=subprocess.STDOUT,
                         env=dict(os.environ, WRANGLER_SEND_METRICS="false"))
    for _ in range(120):
        try:
            if e.http("GET", "/nope")[0] == 404:
                return p
        except Exception:
            time.sleep(1)
    stop(p)
    raise SystemExit("worker not up")


def stop(p):
    subprocess.run(["taskkill", "/F", "/T", "/PID", str(p.pid)], capture_output=True)
    time.sleep(3)


def inject_cleanup_fault():
    files = [f for f in glob.glob(os.path.join(STATE, "v3", "do", "*", "*.sqlite"))
             if os.path.basename(f) != "metadata.sqlite"]
    hit = 0
    for f in files:
        con = sqlite3.connect(f)
        try:
            names = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            if "ch_events" in names:
                con.execute("DROP TABLE ch_events")
                con.execute("CREATE VIEW ch_events AS SELECT 'x' AS channel, 'k' AS key, "
                            "'{}' AS event_json, 0 AS created_at")
                con.commit()
                hit += 1
        finally:
            con.close()
    return hit


def main():
    shutil.rmtree(STATE, ignore_errors=True)
    srv = ThreadingHTTPServer(("127.0.0.1", e.MOCK_PORT), e.MockLine)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    s1 = e.CHANNELS[e.tok(1)]["secret"]
    try:
        # 準備: 新テーブルを作らせる（登録 1 件 + レガシー受信）
        prepare("http://127.0.0.1:8787")
        p = start("fault_1.log")
        e.check("F0 register ch1 (creates channel tables)", e.register(s1, e.tok(1))[0] == 200)
        e.check("F0b legacy webhook ok before fault", e.webhook(e.LEGACY_SECRET, e.LEGACY_DEST,
                                                              [e.img("PRE")])[0] == 200)
        stop(p)
        e.check("F1 fault injected (ch_events -> view)", inject_cleanup_fault() == 1)

        # 障害あり: 起動直後は _lastCleanup=0 なので最初の保存で掃除が走り、ch_events の DELETE が失敗する
        p = start("fault_2.log")
        st, j = e.webhook(e.LEGACY_SECRET, e.LEGACY_DEST, [e.img("F1"), e.img("F2")])
        e.check("F2 legacy webhook 200 stored=2 despite channel-cleanup failure",
                st == 200 and j and j.get("stored") == 2, (st, j))
        pl = e.poll(e.LEGACY_SECRET)
        e.check("F3 legacy poll returns PRE,F1,F2", e.ids(pl) == ["F1", "F2", "PRE"], pl)
        st, j = e.ack(e.LEGACY_SECRET, e.keys(pl))
        e.check("F4 legacy ack ok", st == 200 and e.poll(e.LEGACY_SECRET) == (200, {"events": []}), (st, j))
        st, j = e.http("GET", "/diag", headers={"Authorization": "Bearer " + e.LEGACY_SECRET})
        e.check("F5 legacy diag ok (forced cleanup path)", st == 200, (st, j))
        stop(p)
        with open(os.path.join(WORK, "fault_2.log"), encoding="utf-8", errors="replace") as f:
            e.check("F6 the fault actually fired (cleanup error logged)", "channel cleanup failed" in f.read())

        # PUBLIC_ORIGIN 未設定 → 登録は fail-closed、レガシーは無影響
        shutil.rmtree(STATE, ignore_errors=True)
        prepare("")
        p = start("fault_3.log")
        st, j = e.register(e.CHANNELS[e.tok(2)]["secret"], e.tok(2))
        e.check("O1 PUBLIC_ORIGIN empty -> /register 503 not_configured",
                st == 503 and j and j.get("error") == "not_configured", (st, j))
        e.check("O2 nothing registered", e.poll(e.CHANNELS[e.tok(2)]["secret"])[0] == 401)
        e.check("O3 legacy secret still answers legacy:true", e.register(e.LEGACY_SECRET, e.tok(2))[1] ==
                {"status": "ok", "legacy": True})
        st, j = e.webhook(e.LEGACY_SECRET, e.LEGACY_DEST, [e.img("O1")])
        e.check("O4 legacy webhook unaffected", st == 200 and e.ids(e.poll(e.LEGACY_SECRET)) == ["O1"], (st, j))
        stop(p)
        e.check("O5 mock LINE never asked to call a non-local endpoint",
                all(k != "REFUSED" for k, _ in e.MOCK_LOG))
    finally:
        srv.shutdown()
        shutil.rmtree(STATE, ignore_errors=True)
    fails = [n for n, ok in e.RESULTS if not ok]
    print(f"\n{len(e.RESULTS) - len(fails)}/{len(e.RESULTS)} passed")
    return 1 if fails else 0


if __name__ == "__main__":
    sys.exit(main())
