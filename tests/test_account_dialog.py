# -*- coding: utf-8 -*-
"""v1.6.0 アカウント追加ダイアログ（名前検索・取り違え防止・サイズ変更）の GUI 検証

実際に Tk のダイアログを生成して、Treeview の絞り込み・選択・userId 欄の同期・
OK 時の最終確認を確かめる。config.json は書き換えない（app は偽物を渡す）。
※ Tk ウィンドウを生成する（Windows 前提）。
"""
import importlib.util
import os
import sys
import time
import tkinter as tk
import unittest

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
APP_PATH = os.path.join(BASE_DIR, "app.pyw")
sys.path.insert(0, BASE_DIR)


def _load_app_module(name="appmod_dialog"):
    spec = importlib.util.spec_from_file_location(name, APP_PATH)
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


M = _load_app_module()

UID_A = "Uaaaa0000000000000000000000000001"
UID_B = "Ubbbb0000000000000000000000000002"
UID_C = "Ucccc0000000000000000000000000003"
UID_R = "Urrrr0000000000000000000000000009"


def senders():
    return {
        UID_A: {"display_name": "山田 太郎", "last_received": "2026-12-01 10:00:00"},
        UID_B: {"display_name": "ﾔﾏﾀﾞ花子", "last_received": "2026-12-01 09:00:00"},
        UID_C: {"display_name": "田中", "last_received": "2026-11-30 09:00:00"},
        UID_R: {"display_name": "登録済み", "last_received": "2026-12-02 09:00:00"},
    }


class _Box:
    def __init__(self):
        self.calls = []

    def __getattr__(self, name):
        def _rec(*a, **k):
            self.calls.append(name)
            return None
        return _rec


class _FakeApp:
    def __init__(self, ks):
        self.known_senders = ks
        self.saved = 0
        self.var_token = None

    def _save_config(self):
        self.saved += 1


class DialogTestBase(unittest.TestCase):
    def setUp(self):
        self.root = tk.Tk()
        self.root.geometry("680x760+0+0")
        self._orig_box = M.messagebox
        self.box = _Box()
        M.messagebox = self.box

    def tearDown(self):
        M.messagebox = self._orig_box
        try:
            self.root.destroy()
        except Exception:
            pass

    def make(self, ks=None, app=None):
        dlg = M.AccountDialog(self.root, ks if ks is not None else senders(), {UID_R}, app=app)
        dlg.update()
        return dlg

    def visible(self, dlg):
        return list(dlg.tree_hist.get_children())

    def type_search(self, dlg, text):
        dlg.var_search.set(text)
        dlg.update()

    def select(self, dlg, uid):
        dlg.tree_hist.selection_set(uid)
        dlg.update()


class TestSearchFilter(DialogTestBase):

    def test_initial_all_unregistered_and_count(self):
        dlg = self.make()
        self.assertEqual(self.visible(dlg), [UID_A, UID_B, UID_C])   # 登録済みは出ない・新しい順
        self.assertEqual(dlg._search_count.get(), "全3件")

    def test_filter_kana_and_count(self):
        dlg = self.make()
        self.type_search(dlg, "やまだ")
        self.assertEqual(self.visible(dlg), [UID_B])   # 漢字の「山田」は読みでは当たらない
        self.assertEqual(dlg._search_count.get(), "1件 / 全3件")
        self.type_search(dlg, "山田太郎")
        self.assertEqual(self.visible(dlg), [UID_A])
        self.type_search(dlg, "")
        self.assertEqual(self.visible(dlg), [UID_A, UID_B, UID_C])

    def test_zero_hits_message(self):
        dlg = self.make()
        self.type_search(dlg, "存在しない")
        self.assertEqual(self.visible(dlg), [])
        self.assertIn("該当なし", dlg._search_count.get())

    def test_uid_prefix(self):
        dlg = self.make()
        self.type_search(dlg, "Ucccc")
        self.assertEqual(self.visible(dlg), [UID_C])

    def test_numeric_name_kept_as_string(self):
        """表示名が数字だけでも Treeview の数値化で壊れない（iid と別保持の名前を使う）"""
        ks = {UID_A: {"display_name": "0123", "last_received": "x"}}
        dlg = self.make(ks)
        self.select(dlg, UID_A)
        self.assertEqual(dlg.var_display_name.get(), "0123")


class TestSelectionSafety(DialogTestBase):

    def test_reselect_overwrites_auto_name(self):
        """A→B と選び直すと表示名も B になる（userId=B・表示名=A の取り違え防止）"""
        dlg = self.make()
        self.select(dlg, UID_A)
        self.assertEqual((dlg.var_user_id.get(), dlg.var_display_name.get()), (UID_A, "山田 太郎"))
        self.select(dlg, UID_C)
        self.assertEqual((dlg.var_user_id.get(), dlg.var_display_name.get()), (UID_C, "田中"))

    def test_manual_name_kept(self):
        dlg = self.make()
        self.select(dlg, UID_A)
        dlg.var_display_name.set("山田様（受付）")
        self.select(dlg, UID_C)
        self.assertEqual(dlg.var_user_id.get(), UID_C)
        self.assertEqual(dlg.var_display_name.get(), "山田様（受付）")

    def test_selection_kept_while_still_visible(self):
        dlg = self.make()
        self.select(dlg, UID_A)
        self.type_search(dlg, "山田")
        self.assertEqual(dlg.tree_hist.selection(), (UID_A,))
        self.assertEqual(dlg.var_user_id.get(), UID_A)

    def test_selection_cleared_when_filtered_out(self):
        """選択中の相手が絞り込みで消えたら userId 欄も空（見えない相手を登録させない）"""
        dlg = self.make()
        self.select(dlg, UID_A)
        self.type_search(dlg, "田中")
        self.assertEqual(self.visible(dlg), [UID_C])
        self.assertEqual(dlg.tree_hist.selection(), ())
        self.assertEqual(dlg.var_user_id.get(), "")
        self.assertEqual(dlg.var_display_name.get(), "")     # 自動入力の A の名前も消える
        self.assertIn("選択を解除", dlg._search_count.get())
        # 検索を戻しても勝手に A が再選択されることはない
        self.type_search(dlg, "")
        self.assertEqual(dlg.var_user_id.get(), "")
        # この状態で OK → 未選択の警告で登録されない
        dlg._on_ok()
        self.assertIsNone(dlg.result)
        self.assertEqual(self.box.calls, ["showwarning"])

    def test_ok_registers_visible_selection(self):
        dlg = self.make()
        self.type_search(dlg, "やまだ")
        self.select(dlg, UID_B)
        dlg._on_ok()
        self.assertEqual(dlg.result["user_id"], UID_B)
        self.assertEqual(dlg.result["display_name"], "ﾔﾏﾀﾞ花子")

    def test_ok_guard_mismatch(self):
        """何らかの経路で userId 欄と一覧の選択がずれていたら OK で登録しない"""
        dlg = self.make()
        self.select(dlg, UID_A)
        dlg.var_user_id.set(UID_C)     # 不整合を人為的に作る
        dlg._on_ok()
        self.assertIsNone(dlg.result)
        self.assertEqual(self.box.calls, ["showwarning"])
        self.assertEqual(dlg.var_user_id.get(), "")
        self.assertEqual(dlg.tree_hist.selection(), ())   # 一覧の見た目も「選択なし」

    def test_note_cleared_on_reselect(self):
        dlg = self.make()
        self.select(dlg, UID_A)
        self.type_search(dlg, "田中")
        self.assertIn("選択を解除", dlg._search_count.get())
        self.select(dlg, UID_C)
        self.assertEqual(dlg._search_count.get(), "1件 / 全3件")

    def test_enter_selects_single_candidate(self):
        dlg = self.make()
        self.type_search(dlg, "田中")
        dlg._on_search_enter()
        dlg.update()
        self.assertEqual(dlg.var_user_id.get(), UID_C)
        self.assertEqual(dlg.var_display_name.get(), "田中")

    def test_enter_with_multiple_does_nothing(self):
        dlg = self.make()
        self.type_search(dlg, "")
        dlg._on_search_enter()
        dlg.update()
        self.assertEqual(dlg.var_user_id.get(), "")

    def test_focus_on_search(self):
        dlg = self.make()
        dlg.update()
        # ダイアログが前面に来たときにフォーカスを受け取るのは検索欄
        self.assertEqual(dlg.focus_lastfor(), dlg.ent_search)


class TestFollowersRebuild(DialogTestBase):

    def test_rebuild_keeps_query_and_selection(self):
        ks = senders()
        app = _FakeApp(ks)
        dlg = self.make(ks, app=app)
        self.type_search(dlg, "やまだ")
        self.select(dlg, UID_B)
        uid_new = "Unew00000000000000000000000000000"
        dlg._fetching = True
        dlg._on_followers_fetched({uid_new: "ヤマダ新", UID_C: "田中"}, False)
        dlg.update()
        self.assertEqual(app.saved, 1)
        self.assertEqual(self.visible(dlg), [UID_B, uid_new])  # 受信日時なしの新規は下
        self.assertEqual(dlg.var_search.get(), "やまだ")
        self.assertEqual(dlg.tree_hist.selection(), (UID_B,))
        self.assertEqual(dlg.var_user_id.get(), UID_B)
        self.assertIn("全4件", dlg._search_count.get())


class TestResize(DialogTestBase):

    def test_dialog_minsize_and_grow_goes_to_tree(self):
        dlg = self.make()
        dlg.update()
        w0, h0 = dlg.winfo_width(), dlg.winfo_height()
        self.assertEqual(dlg.minsize(), (w0, h0))
        self.assertEqual(dlg.resizable(), (True, True))
        tree_h0 = dlg.tree_hist.winfo_height()
        tree_w0 = dlg.tree_hist.winfo_width()
        dlg.geometry(f"{w0 + 300}x{h0 + 300}")
        dlg.update()
        self.assertGreater(dlg.tree_hist.winfo_height(), tree_h0 + 250)
        self.assertGreater(dlg.tree_hist.winfo_width(), tree_w0 + 250)
        # 縮めようとしても最小サイズで止まり、OK ボタンが窓内に収まる
        dlg.geometry("200x200")
        dlg.update()
        self.assertGreaterEqual(dlg.winfo_height(), h0)
        self.assertGreaterEqual(dlg.winfo_width(), w0)



# ===========================================================================
# v1.6.0 ウィンドウサイズの記憶
# ===========================================================================
import json
import shutil
import tempfile


class _Store:
    def __init__(self, sizes=None):
        self.sizes = dict(sizes or {})
        self.remembered = []

    def get_window_size(self, key):
        return self.sizes.get(key)

    def remember_window_size(self, key, w, h):
        self.remembered.append((key, w, h))
        self.sizes[key] = {"width": w, "height": h}


class TestDialogSizeMemory(DialogTestBase):

    def _natural(self, edit=False):
        acc = {"user_id": UID_A, "display_name": "x"} if edit else None
        dlg = M.AccountDialog(self.root, senders(), {UID_R}, account=acc)
        dlg.update()
        size = dlg._min_size
        dlg.destroy()
        return size

    def test_unchanged_default_not_remembered(self):
        """一度も動かしていない既定サイズのためだけに記憶（config 書き込み）しない"""
        store = _Store()
        dlg = M.AccountDialog(self.root, senders(), {UID_R}, size_store=store)
        dlg.update()
        dlg.destroy()
        self.assertEqual(store.remembered, [])

    def test_restore_and_remember_on_cancel(self):
        mw, mh = self._natural()
        store = _Store({"account_add": {"width": mw + 100, "height": mh + 150}})
        dlg = M.AccountDialog(self.root, senders(), {UID_R}, size_store=store)
        dlg.update()
        self.assertEqual((dlg.winfo_width(), dlg.winfo_height()), (mw + 100, mh + 150))
        dlg.geometry(f"{mw + 40}x{mh + 60}")
        dlg.update()
        dlg.destroy()          # キャンセル/× と同じ経路
        self.assertEqual(store.remembered[-1], ("account_add", mw + 40, mh + 60))

    def test_add_and_edit_are_separate_keys(self):
        store = _Store()
        dlg = M.AccountDialog(self.root, {}, set(), account={"user_id": UID_A}, size_store=store)
        dlg.update()
        dlg.geometry(f"{dlg.winfo_width() + 30}x{dlg.winfo_height() + 30}")
        dlg.update()
        dlg.destroy()
        self.assertEqual(store.remembered[-1][0], "account_edit")
        dlg = M.AccountDialog(self.root, senders(), set(), size_store=store)
        dlg.update()
        dlg.geometry(f"{dlg.winfo_width() + 30}x{dlg.winfo_height() + 30}")
        dlg.update()
        dlg.destroy()
        self.assertEqual(store.remembered[-1][0], "account_add")

    def test_broken_saved_values_fall_back(self):
        mw, mh = self._natural()
        sw, sh = self.root.winfo_screenwidth(), self.root.winfo_screenheight()
        for bad, expect in (
                ("x", (mw, mh)),
                ({"width": "900", "height": 900}, (mw, mh)),
                ({"width": 0, "height": -5}, (mw, mh)),
                ({"width": 1, "height": 1}, (mw, mh)),
                ({"width": 99999, "height": 99999}, None)):
            store = _Store({"account_add": bad})
            dlg = M.AccountDialog(self.root, senders(), {UID_R}, size_store=store)
            dlg.update()
            self.assertEqual(dlg.minsize(), (mw, mh))
            g = dlg.geometry().split("+")[0]
            got = tuple(int(v) for v in g.split("x"))
            if expect is None:   # 画面より大きい値 → 画面内（Windows が作業領域へさらに縮めることがある）
                self.assertLessEqual(got[0], max(mw, sw))
                self.assertLessEqual(got[1], max(mh, sh))
                self.assertGreaterEqual(got, (mw, mh))
            else:
                self.assertEqual(got, expect, repr(bad))
            dlg.destroy()

    def test_maximized_not_remembered(self):
        store = _Store()
        dlg = M.AccountDialog(self.root, senders(), {UID_R}, size_store=store)
        dlg.update()
        dlg.state("zoomed")
        dlg.update()
        dlg.destroy()
        self.assertEqual(store.remembered, [])

    def test_hidden_parent_not_remembered(self):
        """トレイ格納（親が非表示）のまま閉じられても小さい値・非表示サイズを記憶しない"""
        store = _Store()
        dlg = M.AccountDialog(self.root, senders(), {UID_R}, size_store=store)
        dlg.update()
        self.root.withdraw()
        self.root.update()
        dlg.destroy()
        self.assertEqual(store.remembered, [])

    def test_edit_mode_resizable_reply_grows(self):
        dlg = M.AccountDialog(self.root, {}, set(), account={"user_id": UID_A})
        dlg.update()
        w0, h0 = dlg.winfo_width(), dlg.winfo_height()
        self.assertEqual(dlg.minsize(), (w0, h0))
        t0 = dlg.txt_reply.winfo_height()
        dlg.geometry(f"{w0 + 200}x{h0 + 200}")
        dlg.update()
        self.assertGreater(dlg.txt_reply.winfo_height(), t0 + 150)
        self.assertGreater(dlg.combo_acc_printer.winfo_width(), 200)
        dlg.destroy()


class TestMainWindowSize(unittest.TestCase):
    """メイン画面のサイズ記憶（一時フォルダの config.json を使用。実 config は触らない）"""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="lpr_size_test_")
        self._orig_dir = M._app_dir
        M._app_dir = lambda: self.tmp
        self.apps = []

    def tearDown(self):
        M._app_dir = self._orig_dir
        for app in self.apps:
            try:
                app.root.destroy()
            except Exception:
                pass
        shutil.rmtree(self.tmp, ignore_errors=True)

    def write_cfg(self, cfg):
        with open(os.path.join(self.tmp, "config.json"), "w", encoding="utf-8") as f:
            json.dump(cfg, f, ensure_ascii=False)

    def read_cfg(self):
        with open(os.path.join(self.tmp, "config.json"), encoding="utf-8") as f:
            return json.load(f)

    def make(self, autostart=False):
        app = M.LinePrintReceiver(autostart=autostart)
        self.apps.append(app)
        app.root.update()
        return app

    def size(self, app):
        return app.root.winfo_width(), app.root.winfo_height()

    OLD_CFG = {"channel_secret": "s", "accounts": [{"user_id": UID_A, "display_name": "A"}],
               "default_copies": 2, "known_senders": {UID_B: {"display_name": "B",
                                                              "last_received": "x"}}}

    def test_old_config_opens_default_size(self):
        self.write_cfg(self.OLD_CFG)
        app = self.make()
        self.assertEqual(self.size(app), M.MAIN_WINDOW_SIZE)
        self.assertEqual(app.root.minsize(), M.MAIN_WINDOW_SIZE)
        self.assertEqual(app.window_sizes, {})

    def test_no_config_opens_default_size_and_writes_nothing_on_tray(self):
        app = self.make()
        self.assertEqual(self.size(app), M.MAIN_WINDOW_SIZE)
        app._tray_icon = object()        # トレイ有りの経路
        app._minimize_to_tray()
        self.assertFalse(os.path.exists(os.path.join(self.tmp, "config.json")))

    def test_resize_then_tray_saves_and_restores(self):
        self.write_cfg(self.OLD_CFG)
        app = self.make()
        app.root.geometry("900x1000")
        app.root.update()
        app._tray_icon = object()
        app._minimize_to_tray()
        cfg = self.read_cfg()
        self.assertEqual(cfg["window_sizes"]["main"], {"width": 900, "height": 1000})
        # 既存項目は巻き戻らない
        self.assertEqual(cfg["default_copies"], 2)
        self.assertEqual(cfg["accounts"][0]["user_id"], UID_A)
        app._tray_icon = None
        app.root.destroy()
        self.apps.remove(app)
        app2 = self.make()
        self.assertEqual(self.size(app2), (900, 1000))

    def test_other_save_paths_keep_window_sizes(self):
        self.write_cfg(dict(self.OLD_CFG, window_sizes={
            "main": {"width": 800, "height": 900},
            "account_add": {"width": 700, "height": 650},
            "account_edit": {"width": 600, "height": 620}}))
        app = self.make(autostart=True)
        app._record_sender("Unew0000000000000000000000000000", "新しい人")  # 受信履歴の自動記録
        cfg = self.read_cfg()
        self.assertEqual(cfg["window_sizes"]["account_add"], {"width": 700, "height": 650})
        self.assertEqual(cfg["window_sizes"]["account_edit"], {"width": 600, "height": 620})
        self.assertEqual(cfg["window_sizes"]["main"], {"width": 800, "height": 900})
        self.assertIn("Unew0000000000000000000000000000", cfg["known_senders"])

    def test_autostart_hidden_quit_does_not_record(self):
        self.write_cfg(dict(self.OLD_CFG, window_sizes={"main": {"width": 800, "height": 900}}))
        app = self.make(autostart=True)
        app._quit_app()
        self.apps.remove(app)
        self.assertEqual(self.read_cfg()["window_sizes"]["main"], {"width": 800, "height": 900})

    def test_tray_hidden_quit_keeps_last_normal_size(self):
        self.write_cfg(self.OLD_CFG)
        app = self.make()
        app.root.geometry("850x950")
        app.root.update()
        app.root.withdraw()             # トレイ格納中
        app.root.update()
        app._quit_app()                  # トレイの「終了」/ updater 経由の終了と同じ関数
        self.apps.remove(app)
        self.assertEqual(self.read_cfg()["window_sizes"]["main"], {"width": 850, "height": 950})

    def test_iconify_and_zoom_not_recorded(self):
        self.write_cfg(self.OLD_CFG)
        app = self.make()
        app.root.geometry("820x880")
        app.root.update()
        app.root.iconify()
        app.root.update()
        app.root.deiconify()
        app.root.update()
        app.root.state("zoomed")
        app.root.update()
        app._quit_app()                  # 最大化のまま閉じる
        self.apps.remove(app)
        self.assertEqual(self.read_cfg()["window_sizes"]["main"], {"width": 820, "height": 880})

    def test_corrupt_config_not_overwritten_by_size_save(self):
        path = os.path.join(self.tmp, "config.json")
        with open(path, "w", encoding="utf-8") as f:
            f.write("{ broken json")
        app = self.make()
        app.root.geometry("900x900")
        app.root.update()
        app._tray_icon = object()
        app._minimize_to_tray()
        with open(path, encoding="utf-8") as f:
            self.assertEqual(f.read(), "{ broken json")

    def test_broken_main_size_falls_back(self):
        for bad in ({"main": {"width": -1, "height": "x"}}, {"main": [1, 2]}, "broken", 5):
            self.write_cfg(dict(self.OLD_CFG, window_sizes=bad))
            app = self.make()
            self.assertEqual(self.size(app), M.MAIN_WINDOW_SIZE, repr(bad))
            self.assertEqual(app.var_default_copies.get(), 2)   # 他の設定の読込は止まらない
            app.root.destroy()
            self.apps.remove(app)

    def test_main_grow_goes_to_lists(self):
        app = self.make()
        nb = app.tree_accounts.master.master.master
        nb.select(app.tree_accounts.master.master)
        app.root.update()
        h0 = app.tree_accounts.winfo_height()
        w0 = app.tree_accounts.winfo_width()
        app.root.geometry("1100x1100")
        app.root.update()
        self.assertGreater(app.tree_accounts.winfo_height(), h0 + 250)
        self.assertGreater(app.tree_accounts.winfo_width(), w0 + 300)
        app.root.geometry("100x100")    # 最小未満へは縮まない
        app.root.update()
        self.assertEqual(self.size(app), M.MAIN_WINDOW_SIZE)


if __name__ == "__main__":
    unittest.main(verbosity=2)
