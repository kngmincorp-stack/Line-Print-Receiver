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
        self.assertEqual(dlg.minsize(), M.DIALOG_MIN_SIZE)   # v1.6.2: 小さな下限
        self.assertEqual(dlg.resizable(), (True, True))
        tree_h0 = dlg.tree_hist.winfo_height()
        tree_w0 = dlg.tree_hist.winfo_width()
        dlg.geometry(f"{w0 + 300}x{h0 + 300}")
        dlg.update()
        self.assertGreater(dlg.tree_hist.winfo_height(), tree_h0 + 250)
        self.assertGreater(dlg.tree_hist.winfo_width(), tree_w0 + 250)
        # 下限未満へは縮まない
        dlg.geometry("50x50")
        dlg.update()
        self.assertEqual((dlg.winfo_width(), dlg.winfo_height()), M.DIALOG_MIN_SIZE)


def _visible_rows(widget, container):
    """widget の縦方向が container の表示範囲に収まり、横方向も一部は見えているか。"""
    widget.update_idletasks()
    wx, wy = widget.winfo_rootx(), widget.winfo_rooty()
    cx, cy = container.winfo_rootx(), container.winfo_rooty()
    return (wy >= cy and wy + widget.winfo_height() <= cy + container.winfo_height()
            and wx < cx + container.winfo_width() and wx + widget.winfo_width() > cx
            and widget.winfo_ismapped())


def _inside(widget, container):
    """widget が container の表示範囲に完全に収まっているか（画面座標で比較）。"""
    widget.update_idletasks()
    wx, wy = widget.winfo_rootx(), widget.winfo_rooty()
    cx, cy = container.winfo_rootx(), container.winfo_rooty()
    return (wx >= cx and wy >= cy
            and wx + widget.winfo_width() <= cx + container.winfo_width()
            and wy + widget.winfo_height() <= cy + container.winfo_height()
            and widget.winfo_ismapped())


class TestDialogShrink(DialogTestBase):
    """v1.6.2 ダイアログを初期サイズより小さくしても OK/キャンセルは押せ、他はスクロールで届く"""

    def _buttons(self, dlg):
        return [w for w in dlg._button_bar.winfo_children() if w.winfo_class() == "TButton"]

    def test_natural_size_has_no_scrollbar(self):
        for acc in (None, {"user_id": UID_A, "display_name": "x"}):
            dlg = M.AccountDialog(self.root, senders(), {UID_R}, account=acc)
            dlg.update()
            self.assertFalse(dlg._body.vsb.winfo_ismapped(), repr(acc))
            self.assertFalse(dlg._body.hsb.winfo_ismapped(), repr(acc))
            # 既定サイズ（中身の自然な大きさ）は従来どおり
            self.assertEqual((dlg.winfo_width(), dlg.winfo_height()), dlg._natural_size)
            dlg.destroy()

    def test_small_dialog_keeps_ok_cancel_visible(self):
        for acc in (None, {"user_id": UID_A, "display_name": "x"}):
            dlg = M.AccountDialog(self.root, senders(), {UID_R}, account=acc)
            dlg.update()
            dlg.geometry("%dx%d" % M.DIALOG_MIN_SIZE)
            dlg.update()
            buttons = self._buttons(dlg)
            self.assertEqual([b.cget("text") for b in buttons], ["OK", "キャンセル"])
            for b in buttons:
                self.assertTrue(_inside(b, dlg), b.cget("text"))
            self.assertTrue(dlg._body.vsb.winfo_ismapped())
            dlg.destroy()

    def test_scroll_reaches_bottom_settings(self):
        dlg = self.make()
        dlg.geometry("%dx%d" % M.DIALOG_MIN_SIZE)
        dlg.update()
        target = dlg.combo_acc_printer_2
        self.assertFalse(_visible_rows(target, dlg._body.canvas))
        dlg._body.canvas.yview_moveto(1.0)
        dlg.update()
        self.assertTrue(_visible_rows(target, dlg._body.canvas))

    def test_focus_scrolls_into_view(self):
        """Tab キーで画面外の欄へ移ったら、その欄が見える位置までスクロールする"""
        dlg = self.make()
        dlg.geometry("%dx%d" % M.DIALOG_MIN_SIZE)
        dlg.update()
        self.assertFalse(_visible_rows(dlg.combo_acc_printer_2, dlg._body.canvas))
        dlg.combo_acc_printer_2.focus_force()
        dlg.update()
        self.assertTrue(_visible_rows(dlg.combo_acc_printer_2, dlg._body.canvas))
        # 上の欄へ戻ったら上へスクロールして戻る
        dlg.ent_search.focus_force()
        dlg.update()
        self.assertTrue(_visible_rows(dlg.ent_search, dlg._body.canvas))

    def test_selection_and_ok_still_work_when_small(self):
        """小さくしても取り違え防止（一覧の選択 = userId 欄）と OK の登録は変わらない"""
        dlg = self.make()
        dlg.geometry("%dx%d" % M.DIALOG_MIN_SIZE)
        dlg.update()
        self.type_search(dlg, "田中")
        self.assertEqual(self.visible(dlg), [UID_C])
        dlg._on_search_enter()
        self.assertEqual(dlg.var_user_id.get(), UID_C)
        dlg._on_ok()
        self.assertEqual(dlg.result["user_id"], UID_C)
        self.assertEqual(dlg.result["display_name"], "田中")

    def test_wheel_scrolls_body_but_not_inside_text(self):
        dlg = self.make()
        dlg.geometry("%dx%d" % M.DIALOG_MIN_SIZE)
        dlg.update()
        canvas = dlg._body.canvas
        self.assertEqual(canvas.yview()[0], 0.0)
        frame = dlg.combo_acc_printer.master   # 中身の枠（Text/Treeview 以外）
        M._on_scroll_wheel(_Ev(frame, -120))
        dlg.update()
        self.assertGreater(canvas.yview()[0], 0.0)
        top = canvas.yview()[0]
        M._on_scroll_wheel(_Ev(dlg.txt_reply, -120))   # 返信文の中ではその欄が自分でスクロールする
        M._on_scroll_wheel(_Ev(dlg.tree_hist, -120))
        dlg.update()
        self.assertEqual(canvas.yview()[0], top)

    def test_wheel_does_nothing_when_fits(self):
        dlg = self.make()
        dlg.update()
        M._on_scroll_wheel(_Ev(dlg.combo_acc_printer.master, -120))
        dlg.update()
        self.assertEqual(dlg._body.canvas.yview()[0], 0.0)


def _wheel_on(widget, notches=1, delta=-120, shift=False):
    """実部品へ Tk の配送経路（bindtags: 部品→クラス→toplevel→all）でホイールを送る。"""
    widget.update()
    px = widget.winfo_rootx() + widget.winfo_width() // 2
    py = widget.winfo_rooty() + widget.winfo_height() // 2
    seq = "<Shift-MouseWheel>" if shift else "<MouseWheel>"
    for _ in range(notches):
        widget.event_generate(seq, delta=delta, rootx=px, rooty=py,
                              x=widget.winfo_width() // 2, y=widget.winfo_height() // 2)
        widget.update()


class TestWheelDoesNotChangeValues(DialogTestBase):
    """B1: スクロール中にポインタの下へ来たプリンター欄・部数欄の値がホイールで変わらない"""

    def test_dialog_combobox_and_spinbox_unchanged(self):
        dlg = self.make()
        dlg.combo_acc_printer.configure(values=[M.GLOBAL_PRINTER_LABEL, "PrinterA", "PrinterB"])
        dlg.combo_acc_printer_2.configure(values=[M.NO_PRINTER_LABEL, "PrinterA", "PrinterB"])
        dlg.geometry("560x320")
        dlg.update()
        spin = [w for w in dlg.combo_acc_printer.master.master.winfo_children()
                if w.winfo_class() == "TLabelframe"]
        spin_copies = None
        for frame in spin:
            for w in frame.winfo_children():
                if w.winfo_class() == "TSpinbox":
                    spin_copies = w
        self.assertIsNotNone(spin_copies)
        dlg.var_copies.set(2)
        for target in (spin_copies, dlg.combo_acc_printer, dlg.combo_acc_printer_2):
            for delta in (-120, 120):
                dlg._body.see(target)
                dlg.update()
                before_y = dlg._body.canvas.yview()[0]
                _wheel_on(target, notches=3, delta=delta)
                _wheel_on(target, notches=2, delta=delta, shift=True)
                self.assertEqual(dlg.var_copies.get(), 2)
                self.assertEqual(dlg.combo_acc_printer.get(), M.GLOBAL_PRINTER_LABEL)
                self.assertEqual(dlg.combo_acc_printer_2.get(), M.NO_PRINTER_LABEL)
        # 値を変えない代わりに枠はスクロールする（上向きでも下向きでも少なくとも一方は動く）
        dlg._body.canvas.yview_moveto(0)
        dlg._body.see(dlg.combo_acc_printer)
        dlg.update()
        y0 = dlg._body.canvas.yview()[0]
        _wheel_on(dlg.combo_acc_printer, notches=2, delta=120)
        self.assertLess(dlg._body.canvas.yview()[0], y0)

    def test_main_general_tab_values_unchanged(self):
        # Windows の Tk はホイールをポインタ下の窓へ配送するので、テスト用の窓を重ねない
        self.root.withdraw()
        tmp = tempfile.mkdtemp(prefix="lpr_wheel_test_")
        orig = M._app_dir
        M._app_dir = lambda: tmp
        try:
            app = M.LinePrintReceiver(autostart=False)
            try:
                app.root.geometry("680x300")
                app._notebook.select(2)
                app.root.update()
                app.combo_printer.configure(values=["PrinterA", "PrinterB", "PrinterC"])
                app.var_printer.set("PrinterB")
                app.var_default_copies.set(3)
                app.var_cooldown_min.set(5)
                app.var_merge_wait.set(120)
                frame = app._scroll_frames[2]
                spins = []

                def walk(w):
                    for c in w.winfo_children():
                        if c.winfo_class() == "TSpinbox":
                            spins.append(c)
                        walk(c)
                walk(frame.inner)
                self.assertEqual(len(spins), 3)    # 部数・返信間隔・まとめ待ち
                # テストでは Tk が2つあり tk.Variable が別の Tk に属するため、部品の値で確かめる
                app.combo_printer.set("PrinterB")
                for sp, v in zip(spins, ("3", "5", "120")):
                    sp.set(v)
                expect = ["PrinterB", "3", "5", "120"]
                for target in [app.combo_printer] + spins:
                    for delta in (-120, 120):
                        frame.see(target)
                        app.root.update()
                        _wheel_on(target, notches=3, delta=delta)
                        _wheel_on(target, notches=1, delta=delta, shift=True)
                        got = [app.combo_printer.get()] + [sp.get() for sp in spins]
                        self.assertEqual(got, expect)
            finally:
                app.root.destroy()
        finally:
            M._app_dir = orig
            shutil.rmtree(tmp, ignore_errors=True)

    def test_dropdown_list_still_scrolls(self):
        """ドロップダウン表示中の一覧（Listbox クラス）のホイール動作は変えない"""
        root = self.root
        self.assertIn("<MouseWheel>", root.bind_class("Listbox"))
        dlg = self.make()
        self.assertIn("_on_value_widget_wheel", root.bind_class("TCombobox", "<MouseWheel>"))
        self.assertIn("_on_value_widget_wheel", root.bind_class("TSpinbox", "<MouseWheel>"))
        self.assertNotIn("ttk::combobox::Scroll", root.bind_class("TCombobox", "<MouseWheel>"))
        self.assertNotIn("ttk::spinbox::MouseWheel", root.bind_class("TSpinbox", "<MouseWheel>"))
        # 実際にドロップダウンを開き、一覧の上でホイール → 一覧がスクロールし、値は変わらない
        cb = dlg.combo_acc_printer
        cb.configure(values=[M.GLOBAL_PRINTER_LABEL] + ["Printer%02d" % i for i in range(40)])
        cb.set(M.GLOBAL_PRINTER_LABEL)
        dlg.update()
        root.tk.call("ttk::combobox::Post", cb._w)
        dlg.update()
        lb = cb._w + ".popdown.f.l"
        def top_of(view):
            return float(view.split()[0] if isinstance(view, str) else view[0])
        y0 = top_of(root.tk.call(lb, "yview"))
        lx = int(root.tk.call("winfo", "rootx", lb)) + 20
        ly = int(root.tk.call("winfo", "rooty", lb)) + 20
        for _ in range(3):
            root.tk.call("event", "generate", lb, "<MouseWheel>", "-delta", -120,
                         "-rootx", lx, "-rooty", ly, "-x", 20, "-y", 20)
            dlg.update()
        self.assertGreater(top_of(root.tk.call(lb, "yview")), y0)
        self.assertEqual(cb.get(), M.GLOBAL_PRINTER_LABEL)
        root.tk.call("ttk::combobox::Unpost", cb._w)
        dlg.update()
        dlg.destroy()


class TestContentResize(DialogTestBase):
    """N1: 中身の希望サイズが後から変わってもスクロール範囲を合わせ直す。注記は見切れない"""

    def test_selection_note_visible_without_scrollbar(self):
        dlg = self.make()
        self.select(dlg, UID_A)
        self.type_search(dlg, "田中")
        self.assertIn("選択を解除しました", dlg._search_count.get())
        dlg.update()
        lbl = dlg.lbl_search_count
        self.assertEqual(lbl.winfo_width(), lbl.winfo_reqwidth())   # 注記が切れていない
        self.assertTrue(_inside(lbl, dlg._body.canvas))
        self.assertFalse(dlg._body.hsb.winfo_ismapped())
        # 窓を少し動かしても（大きさを変えても）横バーは出ない
        dlg.geometry("%dx%d" % (dlg._natural_size[0], dlg._natural_size[1] + 10))
        dlg.update()
        self.assertFalse(dlg._body.hsb.winfo_ismapped())

    def test_relayout_follows_content_change(self):
        dlg = self.make()
        body = dlg._body
        self.assertEqual(body._need, (False, False))
        extra = tk.Frame(body.inner, width=2000, height=10)   # 中身の希望幅だけが増える
        extra.pack()
        deadline = time.time() + 3
        while time.time() < deadline and body._need[1] is False:
            dlg.update()
            time.sleep(0.05)
        self.assertTrue(body._need[1])
        extra.destroy()
        deadline = time.time() + 3
        while time.time() < deadline and body._need[1] is True:
            dlg.update()
            time.sleep(0.05)
        self.assertFalse(body._need[1])


class _Ev:
    def __init__(self, widget, delta, state=0):
        self.widget = widget
        self.delta = delta
        self.state = state
        self.x_root = self.y_root = None   # 指定なし = event.widget を使う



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
        size = dlg._natural_size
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
                ({"width": 1, "height": 1}, M.DIALOG_MIN_SIZE),   # v1.6.2: 下限へ
                ({"width": 99999, "height": 99999}, None)):
            store = _Store({"account_add": bad})
            dlg = M.AccountDialog(self.root, senders(), {UID_R}, size_store=store)
            dlg.update()
            self.assertEqual(dlg.minsize(), M.DIALOG_MIN_SIZE)
            g = dlg.geometry().split("+")[0]
            got = tuple(int(v) for v in g.split("x"))
            if expect is None:   # 画面より大きい値 → 画面内（Windows が作業領域へさらに縮めることがある）
                self.assertLessEqual(got[0], max(mw, sw))
                self.assertLessEqual(got[1], max(mh, sh))
                self.assertGreaterEqual(got, M.DIALOG_MIN_SIZE)
            else:
                self.assertEqual(got, expect, repr(bad))
            dlg.destroy()

    def test_small_size_remembered_and_restored(self):
        """v1.6.2: 初期サイズより小さくしたサイズも記憶し、次に開いたときそのまま復元する"""
        mw, mh = self._natural()
        small = (M.DIALOG_MIN_SIZE[0] + 20, M.DIALOG_MIN_SIZE[1] + 30)
        self.assertLess(small, (mw, mh))
        store = _Store()
        dlg = M.AccountDialog(self.root, senders(), {UID_R}, size_store=store)
        dlg.update()
        dlg.geometry("%dx%d" % small)
        dlg.update()
        dlg.destroy()
        self.assertEqual(store.remembered[-1], ("account_add",) + small)
        dlg = M.AccountDialog(self.root, senders(), {UID_R}, size_store=store)
        dlg.update()
        self.assertEqual((dlg.winfo_width(), dlg.winfo_height()), small)
        dlg.destroy()

    def test_default_fits_small_work_area(self):
        """表示倍率で作業領域が狭い PC でも、既定サイズを画面内に収めて OK が画面外へ出ない"""
        orig = M._work_area
        M._work_area = lambda _w: (0, 0, 1093, 574)    # 1366x768 @125% 相当（タスクバー除く）
        try:
            dlg = M.AccountDialog(self.root, senders(), {UID_R})
            dlg.update()
            limit_h = 574 - M.WINDOW_FRAME_RESERVE[1]
            self.assertLessEqual(dlg.winfo_height(), limit_h)
            self.assertLessEqual(dlg.winfo_y() + dlg.winfo_height(), 574)
            self.assertGreaterEqual(dlg.winfo_y(), 0)
            for b in dlg._button_bar.winfo_children():
                self.assertTrue(_inside(b, dlg))
            dlg.destroy()
        finally:
            M._work_area = orig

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
        self.assertEqual(dlg.minsize(), M.DIALOG_MIN_SIZE)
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
        self.assertEqual(app.root.minsize(), M.MAIN_MIN_SIZE)   # v1.6.2: 小さな下限
        self.assertEqual(app.window_sizes, {})

    def test_v160_config_size_restored(self):
        """v1.6.0/1.6.1 が書いた window_sizes（初期サイズ以上）をそのまま読む"""
        self.write_cfg(dict(self.OLD_CFG, window_sizes={"main": {"width": 700, "height": 800}}))
        app = self.make()
        self.assertEqual(self.size(app), (700, 800))

    def test_small_size_saved_and_restored(self):
        self.write_cfg(self.OLD_CFG)
        app = self.make()
        small = (M.MAIN_MIN_SIZE[0] + 10, M.MAIN_MIN_SIZE[1] + 20)
        app.root.geometry("%dx%d" % small)
        app.root.update()
        app._tray_icon = object()
        app._minimize_to_tray()
        cfg = self.read_cfg()
        self.assertEqual(cfg["window_sizes"]["main"], {"width": small[0], "height": small[1]})
        self.assertEqual(cfg["accounts"][0]["user_id"], UID_A)   # 他の設定は失わない
        self.assertEqual(cfg["channel_secret"], "s")
        app._tray_icon = None
        app.root.destroy()
        self.apps.remove(app)
        app2 = self.make()
        self.assertEqual(self.size(app2), small)

    def test_small_main_keeps_bottom_bar_and_scrolls_to_start_button(self):
        app = self.make()
        app.root.geometry("%dx%d" % M.MAIN_MIN_SIZE)
        app.root.update()
        self.assertEqual(self.size(app), M.MAIN_MIN_SIZE)
        # 下部の「更新を確認」・自動起動チェックは常に見える
        self.assertTrue(_inside(app.btn_check_update_manual, app.root))
        # 5つのタブ見出しがすべて押せる幅
        nb = app._notebook
        self.assertEqual(len(nb.tabs()), 5)
        seen = set()
        for x in range(0, nb.winfo_width(), 4):
            hit = nb.tk.call(nb._w, "identify", "tab", x, 10)
            if hit != "":
                seen.add(int(hit))
        self.assertEqual(seen, {0, 1, 2, 3, 4})
        # 受信の「起動」ボタンはスクロールで届く
        nb.select(0)
        app.root.update()
        frame = app._scroll_frames[0]
        self.assertTrue(frame.vsb.winfo_ismapped())
        self.assertFalse(_inside(app.btn_server_start, frame.canvas))
        frame.see(app.btn_server_start)       # Tab キーで移ったときと同じ処理
        app.root.update()
        self.assertTrue(_inside(app.btn_server_start, frame.canvas))
        frame.canvas.yview_moveto(0)
        app.root.update()
        M._on_scroll_wheel(_Ev(app.btn_server_start.master.master, -120 * 3))   # ホイールでも下へ動く
        app.root.update()
        self.assertGreater(frame.canvas.yview()[0], 0.0)

    def test_default_size_has_no_scrollbars(self):
        """初期サイズでは従来の見た目のまま（スクロールバーを出さない）"""
        app = self.make()
        nb = app._notebook
        for i, frame in enumerate(app._scroll_frames):
            nb.select(frame)
            app.root.update()
            self.assertFalse(frame.vsb.winfo_ismapped(), i)
            self.assertFalse(frame.hsb.winfo_ismapped(), i)

    def test_default_fits_small_work_area(self):
        """1366x768 で表示倍率 150% 相当（論理 911x512）でも初期サイズを画面内に収める"""
        orig = M._work_area
        M._work_area = lambda _w: (0, 0, 911, 472)
        try:
            app = self.make()
            w, h = self.size(app)
            self.assertEqual(w, M.MAIN_WINDOW_SIZE[0])
            self.assertEqual(h, 472 - M.WINDOW_FRAME_RESERVE[1])
            self.assertLessEqual(app.root.winfo_y() + h, 472)
            self.assertTrue(_inside(app.btn_check_update_manual, app.root))
            # 起動直後の大きさのまま終了しても記憶しない（画面に合わせて縮めた値を固定しない）
            app._quit_app()
            self.apps.remove(app)
            self.assertNotIn("main", self.read_cfg().get("window_sizes", {}))
        finally:
            M._work_area = orig

    def test_default_width_grows_to_fit_contents(self):
        """N2: 記憶サイズが無いとき、中身の幅が初期幅に収まらなければ窓幅を広げて横バーを出さない
        （Windows のフォント差・文字サイズ拡大を、初期幅を狭めることで再現する）"""
        orig = M.MAIN_WINDOW_SIZE
        M.MAIN_WINDOW_SIZE = (500, 760)
        try:
            app = self.make()
            self.assertGreater(app.root.winfo_width(), 500)
            for frame in app._scroll_frames:
                app._notebook.select(frame)
                app.root.update()
                self.assertFalse(frame.hsb.winfo_ismapped())
            # 記憶サイズがあるときはその大きさを優先（勝手に広げない）
            app.root.destroy()
            self.apps.remove(app)
            self.write_cfg(dict(self.OLD_CFG, window_sizes={"main": {"width": 450, "height": 500}}))
            app = self.make()
            self.assertEqual(self.size(app), (450, 500))
        finally:
            M.MAIN_WINDOW_SIZE = orig

    def test_default_width_unchanged_when_contents_fit(self):
        app = self.make()
        self.assertEqual(self.size(app), M.MAIN_WINDOW_SIZE)

    def test_autostart_hidden_still_hidden(self):
        """--autostart（トレイ常駐）起動は従来どおり非表示のまま"""
        app = self.make(autostart=True)
        self.assertEqual(app.root.state(), "withdrawn")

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
        nb = app._notebook
        nb.select(1)
        app.root.update()
        h0 = app.tree_accounts.winfo_height()
        w0 = app.tree_accounts.winfo_width()
        app.root.geometry("1100x1100")
        app.root.update()
        self.assertGreater(app.tree_accounts.winfo_height(), h0 + 250)
        self.assertGreater(app.tree_accounts.winfo_width(), w0 + 300)
        app.root.geometry("50x50")      # v1.6.2: 小さな下限までは縮む。それ未満へは縮まない
        app.root.update()
        self.assertEqual(self.size(app), M.MAIN_MIN_SIZE)


if __name__ == "__main__":
    unittest.main(verbosity=2)
