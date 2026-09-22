# -*- coding: utf-8 -*-
"""app.pyw の起動ガード検証（v1.3.0 レビュー blocking 対応）

B1: --autostart 非表示起動中は更新関連のダイアログを一切出さない
    （不可視モーダルが Tcl ループを塞ぎ、受信自動開始・トレイ・返信
      フラッシュが全停止する無言事故の再現防止テスト）
B2: 名前付き mutex による多重起動ガード
    （2プロセス同時ポーリングによる処方箋の二重印刷・二重返信の防止。
      異常終了後に mutex が OS により解放されることも確認）

※ このテストは Tk ウィンドウ生成・子プロセス起動を行う（Windows 前提）。
"""
import importlib.util
import os
import subprocess
import sys
import time
import unittest

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
APP_PATH = os.path.join(BASE_DIR, "app.pyw")
sys.path.insert(0, BASE_DIR)


def _load_app_module(name="appmod_guards"):
    spec = importlib.util.spec_from_file_location(name, APP_PATH)
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


_app_module = _load_app_module()


class _ForbiddenBox:
    """呼ばれたら即テスト失敗する messagebox 代替（B1: ダイアログ禁止の検証）"""

    def __init__(self):
        self.calls = []

    def __getattr__(self, name):
        def _fail(*args, **kwargs):
            self.calls.append(name)
            raise AssertionError(
                f"messagebox.{name} が非表示/auto 経路で呼ばれた（B1違反）")
        return _fail


class _RecorderBox:
    """呼び出しを記録して固定値を返す messagebox 代替（可視時の正常系検証）"""

    def __init__(self, ret=False):
        self.calls = []
        self._ret = ret

    def __getattr__(self, name):
        def _rec(*args, **kwargs):
            self.calls.append(name)
            return self._ret
        return _rec


class TestB1AutoDialogSuppression(unittest.TestCase):
    """B1: 非表示（--autostart / トレイ格納）中の更新ダイアログ抑止"""

    def setUp(self):
        self.m = _app_module
        self._orig_box = self.m.messagebox

    def tearDown(self):
        self.m.messagebox = self._orig_box

    def _make_app(self, autostart):
        app = self.m.LinePrintReceiver(autostart=autostart)
        app._save_config = lambda: None  # テストで config.json を作らない
        return app

    def test_hidden_auto_update_available_no_dialog(self):
        """非表示起動 + 新版応答の模擬注入 → ダイアログなし・ログのみ"""
        app = self._make_app(autostart=True)
        try:
            self.assertNotEqual(app.root.state(), "normal")  # withdrawn を確認
            box = _ForbiddenBox()
            self.m.messagebox = box

            # 新版応答を模擬注入（auto=True）
            app._on_update_checked("99.9.9", "https://example.invalid/x.zip", True)

            self.assertEqual(box.calls, [])                   # ダイアログゼロ
            self.assertEqual(app._latest_version, "99.9.9")   # 更新情報は保持
            log = app.log_text.get("1.0", "end")
            self.assertIn("新しいバージョン v99.9.9", log)     # ログ案内あり
            self.assertIn("更新を確認", log)                   # 手動適用の導線案内
        finally:
            app.root.destroy()

    def test_hidden_auto_error_and_apply_no_dialog(self):
        """非表示中: 更新エラー通知・_apply_update(auto) でもダイアログなし"""
        app = self._make_app(autostart=True)
        try:
            box = _ForbiddenBox()
            self.m.messagebox = box

            # auto エラー1回目 → 5分後の再試行を予約し穏当なログ（v1.3.2）
            app._on_update_error("simulated network error", True)
            # auto エラー2回目（再試行後の失敗想定）→ 通常ログ・ダイアログなし
            app._on_update_error("simulated network error 2", True)
            app._latest_version = "99.9.9"
            app._latest_zip_url = "https://example.invalid/x.zip"
            app._apply_update(auto=True)                            # auto 適用起点
            # 更新ファイルなし通知も auto ではダイアログなし
            app._on_update_checked("99.9.8", None, True)

            self.assertEqual(box.calls, [])
            log = app.log_text.get("1.0", "end")
            self.assertIn("更新確認を後で再試行します", log)   # 1回目: 再試行案内
            self.assertIn("更新確認エラー", log)               # 2回目: 通常ログ
        finally:
            app.root.destroy()

    def test_visible_auto_still_prompts(self):
        """過小抑止の防止: 可視ウィンドウでは auto 起点でも従来どおり確認ダイアログ"""
        app = self._make_app(autostart=False)
        try:
            app.root.update()  # 可視状態を確定
            self.assertEqual(app.root.state(), "normal")
            box = _RecorderBox(ret=False)  # 「いいえ」を返す
            self.m.messagebox = box

            app._on_update_checked("99.9.9", "https://example.invalid/x.zip", True)

            self.assertIn("askyesno", box.calls)  # ダイアログは出る（従来動作維持）
        finally:
            app.root.destroy()

    def test_quit_app_idempotent(self):
        """非blocking#2: _quit_app 二連打でも例外なし（冪等）"""
        app = self._make_app(autostart=True)
        app._quit_app()
        app._quit_app()  # 2回目が TclError 等を出さないこと


class TestFlowOrder(unittest.TestCase):
    """v1.3.0 フロー変更: 受信 → 印刷 → 保存 の順序と
    「印刷失敗でも保存は必ず実行」をアプリ層で保証するテスト。
    印刷はモック（実プリンター不要）、DL・LINE API はスタブ。"""

    def setUp(self):
        import tempfile as _tf
        self.m = _app_module
        self.tmpdir = _tf.mkdtemp(prefix="lineprint_flowtest_")
        self.app = self.m.LinePrintReceiver(autostart=True)
        self.app.app_dir = self.tmpdir                # saved_files.json をtmpへ（登録アカウント経路）
        self.app._saved_files = {}                    # 実app_dirの記録を持ち込まない
        self.app._save_config = lambda: None          # config.json を作らない
        self.app._get_display_name = lambda uid: "テスト患者"
        self.app._record_sender = lambda uid, name: None
        self.app._send_reply = lambda tok, msg: self.events.append("reply")
        self.app._mark_processed = lambda mid: None   # 永続ファイルを作らない
        self.app._download_image = lambda mid, ts=None: (b"\xff\xd8fakejpg", ".jpg")
        self.app.var_default_folder.set(self.tmpdir)
        self.app.var_print_enabled.set(True)
        self.events = []
        self.printed = []   # v1.5.0: (printer, copies) の呼び出し記録

        # 保存呼び出しを記録しつつ実保存
        orig_save = self.app._save_image
        def rec_save(folder, filename, data):
            self.events.append("save")
            return orig_save(folder, filename, data)
        self.app._save_image = rec_save

        # printing をスタブ化（app モジュール内の参照のみ差し替え）
        import types
        real_print_error = self.m.printing.PrintError
        self._orig_printing = self.m.printing
        self._print_stub = types.SimpleNamespace(
            PrintError=real_print_error,
            list_printers=lambda: [],
            get_default_printer=lambda: "OS-DEFAULT",
            print_image_color=self._fake_print_ok,
        )
        self.m.printing = self._print_stub

    def tearDown(self):
        self.m.printing = self._orig_printing
        try:
            self.app.root.destroy()
        except Exception:
            pass
        import shutil as _sh
        _sh.rmtree(self.tmpdir, ignore_errors=True)

    def _fake_print_ok(self, path, printer, copies):
        assert os.path.isfile(path), "印刷時点で画像ファイルが存在しない"
        self.events.append("print")
        self.printed.append((printer, copies))

    def _fake_print_fail(self, path, printer, copies):
        self.events.append("print")
        raise self._print_stub.PrintError("模擬印刷失敗（プリンター撤去）")

    def _image_event(self, msg_id="FLOW001"):
        import time as _time
        return {
            "type": "message",
            "replyToken": "RT",
            "timestamp": int(_time.time() * 1000),
            "source": {"type": "user", "userId": "Uflowtest"},
            "message": {"type": "image", "id": msg_id},
        }

    def _saved_files(self):
        return [f for f in os.listdir(self.tmpdir) if f.startswith("LINE_")]

    def test_print_before_save_order(self):
        """印刷 → 保存 の順序で実行される"""
        status = self.app._dispatch_event(self._image_event("FLOW001"))
        self.assertEqual(status, "done")
        self.assertEqual([e for e in self.events if e in ("print", "save")],
                         ["print", "save"])
        self.assertEqual(len(self._saved_files()), 1)

    def test_print_failure_still_saves(self):
        """印刷失敗（PrintError）でも保存は必ず実行され、処理は完了扱い"""
        self._print_stub.print_image_color = self._fake_print_fail
        status = self.app._dispatch_event(self._image_event("FLOW002"))
        self.assertEqual(status, "done")               # リトライしない（二重印刷防止）
        self.assertIn("print", self.events)
        self.assertIn("save", self.events)
        self.assertEqual(len(self._saved_files()), 1)  # 画像は消失していない
        self.app.root.update()  # _log_safe は after(0) 経由 → イベント処理後に検証
        self.assertIn("印刷失敗", self.app.log_text.get("1.0", "end"))

    def test_two_printers_each_get_copies(self):
        """v1.5.0: 2台目プリンター設定時は各プリンターへ部数分ずつ印刷し、保存は1回"""
        self.app.accounts = [{"user_id": "Uflowtest", "display_name": "二台印刷",
                              "copies": 1, "printer_name": "PR-A", "printer_name_2": "PR-B"}]
        status = self.app._dispatch_event(self._image_event("FLOW004"))
        self.assertEqual(status, "done")
        self.assertEqual(self.printed, [("PR-A", 1), ("PR-B", 1)])
        self.assertEqual(self.events.count("save"), 1)
        self.assertEqual(len(self._saved_files()), 1)

    def test_two_printers_dedupe_os_default(self):
        """1台目=全体未設定(OSデフォルト) と 2台目=OSデフォルトの実名 は1回のみ印刷"""
        self.app.var_printer.set("")
        self.app.accounts = [{"user_id": "Uflowtest", "display_name": "重複",
                              "copies": 2, "printer_name": "", "printer_name_2": "os-default"}]
        status = self.app._dispatch_event(self._image_event("FLOW005"))
        self.assertEqual(status, "done")
        self.assertEqual(self.printed, [("", 2)])

    def test_first_printer_failure_still_prints_second_and_saves(self):
        """1台目が PrintError でも 2台目の印刷と保存は実行される"""
        def fail_first(path, printer, copies):
            self.events.append("print")
            self.printed.append((printer, copies))
            if printer == "PR-A":
                raise self._print_stub.PrintError("模擬: PR-A 撤去")
        self._print_stub.print_image_color = fail_first
        self.app.accounts = [{"user_id": "Uflowtest", "display_name": "片方故障",
                              "copies": 1, "printer_name": "PR-A", "printer_name_2": "PR-B"}]
        status = self.app._dispatch_event(self._image_event("FLOW006"))
        self.assertEqual(status, "done")
        self.assertEqual(self.printed, [("PR-A", 1), ("PR-B", 1)])
        self.assertEqual(len(self._saved_files()), 1)
        self.app.root.update()
        log = self.app.log_text.get("1.0", "end")
        self.assertIn("印刷失敗 [1/2]", log)
        self.assertIn("印刷完了 [2/2]", log)

    def test_download_failure_aborts_all(self):
        """DL失敗時のみ全工程中止（従来どおり retry）。印刷・保存は実行されない"""
        self.app._download_image = lambda mid, ts=None: (None, None)
        status = self.app._dispatch_event(self._image_event("FLOW003"))
        self.assertEqual(status, "retry")
        self.assertNotIn("print", self.events)
        self.assertNotIn("save", self.events)
        self.assertEqual(self._saved_files(), [])


class TestReplyCooldownRecording(unittest.TestCase):
    """CD8（v1.3.1）: 返信の送信成功時のみ last_reply_at を記録する。
    失敗時に記録すると「返信していないのに10分沈黙する」事故になるため。
    decide_reply_action は 'reply' 固定に差し替え（実時刻・営業時間に非依存）。"""

    def setUp(self):
        import tempfile as _tf
        self.m = _app_module
        self.tmpdir = _tf.mkdtemp(prefix="lineprint_cdtest_")
        self.app = self.m.LinePrintReceiver(autostart=True)
        self.app.app_dir = self.tmpdir            # reply_history.json をtmpへ
        self.app._save_config = lambda: None
        self.app._get_display_name = lambda uid: "テスト患者"
        self.app._record_sender = lambda uid, name: None
        self.app._mark_processed = lambda mid: None
        self.app._download_image = lambda mid, ts=None: (b"fakejpg", ".jpg")
        self.app.var_default_folder.set(self.tmpdir)
        self.app.var_print_enabled.set(False)     # 印刷経路は対象外（printing不要）
        self.app.txt_default_reply.insert("1.0", "ありがとうございます")

        self._orig_decide = self.m.routing.decide_reply_action
        self.m.routing.decide_reply_action = lambda *a, **k: "reply"

    def tearDown(self):
        self.m.routing.decide_reply_action = self._orig_decide
        try:
            self.app.root.destroy()
        except Exception:
            pass
        import shutil as _sh
        _sh.rmtree(self.tmpdir, ignore_errors=True)

    def _image_event(self, msg_id):
        import time as _time
        return {
            "type": "message", "replyToken": "RT",
            "timestamp": int(_time.time() * 1000),
            "source": {"type": "user", "userId": "Ucooldown"},
            "message": {"type": "image", "id": msg_id},
        }

    def test_success_records_last_reply(self):
        """送信成功 → last_reply_at が記録され、ファイルにも永続化される"""
        self.app._send_reply = lambda tok, msg: True
        status = self.app._dispatch_event(self._image_event("CD8OK"))
        self.assertEqual(status, "done")
        self.assertIn("Ucooldown", self.app._reply_history)
        path = os.path.join(self.tmpdir, "reply_history.json")
        self.assertTrue(os.path.isfile(path))    # 再起動跨ぎ永続（CD4のapp側）

    def test_failure_does_not_record(self):
        """送信失敗 → last_reply_at を更新しない（CD8）"""
        self.app._send_reply = lambda tok, msg: False
        status = self.app._dispatch_event(self._image_event("CD8NG"))
        self.assertEqual(status, "done")         # 返信失敗でもパイプラインは完了扱い
        self.assertNotIn("Ucooldown", self.app._reply_history)
        self.assertFalse(os.path.isfile(
            os.path.join(self.tmpdir, "reply_history.json")))


class TestAutoDeleteWorker(unittest.TestCase):
    """v1.3.2 自動削除のアプリ層検証: 実ファイル削除・OFFは残る・
    既に存在しないファイルは記録だけ掃除（AD6）・記録の永続化。"""

    def setUp(self):
        import tempfile as _tf
        self.m = _app_module
        self.tmpdir = _tf.mkdtemp(prefix="lineprint_deltest_")
        self.app = self.m.LinePrintReceiver(autostart=True)
        self.app.app_dir = self.tmpdir          # saved_files.json をtmpへ
        self.app._save_config = lambda: None

    def tearDown(self):
        try:
            self.app.root.destroy()
        except Exception:
            pass
        import shutil as _sh
        _sh.rmtree(self.tmpdir, ignore_errors=True)

    def _make_file(self, name):
        path = os.path.join(self.tmpdir, name)
        with open(path, "wb") as f:
            f.write(b"img")
        return path

    def test_worker_deletes_only_enabled_and_expired(self):
        import time as _time
        now = _time.time()
        self.app.accounts = [
            {"user_id": "Uon", "auto_delete_1day": True},
            {"user_id": "Uoff", "auto_delete_1day": False},
        ]
        old_on = self._make_file("old_on.jpg")      # ON+期限超過 → 削除される
        new_on = self._make_file("new_on.jpg")      # ON+期限未達 → 残る
        old_off = self._make_file("old_off.jpg")    # OFF+期限超過 → 残る
        ghost = os.path.join(self.tmpdir, "ghost.jpg")  # 記録のみ存在 → 記録掃除(AD6)

        sf = {}
        sf = self.m.routing.add_saved_file(sf, old_on, "Uon", now - 25 * 3600)
        sf = self.m.routing.add_saved_file(sf, new_on, "Uon", now - 1 * 3600)
        sf = self.m.routing.add_saved_file(sf, old_off, "Uoff", now - 25 * 3600)
        sf = self.m.routing.add_saved_file(sf, ghost, "Uon", now - 25 * 3600)
        self.app._saved_files = sf

        self.app._auto_delete_worker()  # 同期実行

        self.assertFalse(os.path.isfile(old_on))   # 削除された
        self.assertTrue(os.path.isfile(new_on))    # 期限未達は残る
        self.assertTrue(os.path.isfile(old_off))   # OFFは残る
        # 記録: 削除分・ghost は除去、new_on/old_off は保持
        keys = set(self.app._saved_files.keys())
        self.assertNotIn(os.path.normcase(old_on), keys)
        self.assertNotIn(os.path.normcase(ghost), keys)
        self.assertIn(os.path.normcase(new_on), keys)
        self.assertIn(os.path.normcase(old_off), keys)
        # 永続化ファイルが書かれている（再起動跨ぎ）
        self.assertTrue(os.path.isfile(
            os.path.join(self.tmpdir, "saved_files.json")))

    def test_record_saved_file_only_for_registered(self):
        """保存記録はアプリ側契約: 登録アカウントのみ（未登録は呼ばれない）。
        記録APIが正しくファイルへ永続化されることも確認"""
        target = self._make_file("rec.jpg")
        self.app._record_saved_file(target, "Uon")
        self.assertIn(os.path.normcase(target), self.app._saved_files)
        import json as _json
        with open(os.path.join(self.tmpdir, "saved_files.json"),
                  encoding="utf-8") as f:
            on_disk = _json.load(f)
        self.assertIn(os.path.normcase(target), on_disk)


class TestB2SingletonMutex(unittest.TestCase):
    """B2: 名前付き mutex による多重起動ガード"""

    CHILD_CODE = (
        "import importlib.util, sys, time\n"
        "spec = importlib.util.spec_from_file_location('appmod_child', sys.argv[1])\n"
        "m = importlib.util.module_from_spec(spec)\n"
        "spec.loader.exec_module(m)\n"
        "ok = m._acquire_singleton_mutex()\n"
        "print('ACQUIRED' if ok else 'BLOCKED', flush=True)\n"
        "if ok and len(sys.argv) > 2 and sys.argv[2] == 'hold':\n"
        "    time.sleep(60)\n"
    )

    def setUp(self):
        self.m = _app_module
        self.m._release_singleton_mutex()

    def tearDown(self):
        self.m._release_singleton_mutex()

    def _run_child(self, hold=False, wait=True):
        args = [sys.executable, "-c", self.CHILD_CODE, APP_PATH]
        if hold:
            args.append("hold")
        if wait:
            r = subprocess.run(args, capture_output=True, text=True, timeout=60)
            return r.stdout.strip()
        p = subprocess.Popen(args, stdout=subprocess.PIPE, text=True, bufsize=1)
        line = p.stdout.readline().strip()
        return p, line

    def test_first_acquire_succeeds_and_same_process_second_blocked(self):
        self.assertTrue(self.m._acquire_singleton_mutex())
        self.assertFalse(self.m._acquire_singleton_mutex())  # 同一プロセス2回目もFalse

    def test_second_process_blocked_then_released(self):
        """本体保持中は別プロセスがBLOCKED、解放後はACQUIRED"""
        self.assertTrue(self.m._acquire_singleton_mutex())
        self.assertEqual(self._run_child(), "BLOCKED")
        self.m._release_singleton_mutex()
        self.assertEqual(self._run_child(), "ACQUIRED")  # 子は終了時にOS解放

    def test_mutex_released_after_process_kill(self):
        """1つ目の異常終了（kill）後に mutex が解放され正常起動できる"""
        p, line = self._run_child(hold=True, wait=False)
        try:
            self.assertEqual(line, "ACQUIRED")
            self.assertFalse(self.m._acquire_singleton_mutex())  # 保持中はブロック
            p.kill()
            p.wait(timeout=15)
            time.sleep(0.5)  # OSのハンドル後始末待ち
            self.assertTrue(self.m._acquire_singleton_mutex())   # kill後は取得可能
        finally:
            if p.poll() is None:
                p.kill()


if __name__ == "__main__":
    unittest.main(verbosity=2)
