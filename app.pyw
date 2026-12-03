"""LINE Print Receiver - メインアプリケーション

LINE で画像を受信 → カラー印刷 → 保存先フォルダへ保存 → 定型文自動返信。
受信は Cloudflare Worker 中継のポーリング方式（v1.3.0 で ngrok 方式は廃止）。
振り分けロジックは routing.py（純粋関数）、印刷は printing.py、
中継クライアントは relay_client.py に分離。
"""
import ctypes
import os
import ssl
import subprocess
import sys
import json
import threading
import time
import tempfile
import urllib.request
import urllib.error
import urllib.parse
import winreg
import zipfile
from datetime import datetime

# SSL証明書の設定（PyInstaller EXE対応）
try:
    import certifi
    _ssl_ctx = ssl.create_default_context(cafile=certifi.where())
except Exception:
    _ssl_ctx = ssl._create_unverified_context()

import tkinter as tk
from tkinter import ttk, filedialog, scrolledtext, messagebox

import routing
import printing
import pdf_merge
import relay_client

try:
    import pystray
    from PIL import Image, ImageDraw
    HAS_TRAY = True
except ImportError:
    HAS_TRAY = False

# ---------------------------------------------------------------------------
CONFIG_FILE = "config.json"
PROCESSED_FILE = "processed_ids.json"  # 二重印刷防止用の処理済みmessageId永続化
PENDING_FILE = "pending_replies.json"  # 営業時間外の保留返信キュー（永続化）
REPLY_HISTORY_FILE = "reply_history.json"  # 送信者毎の最終返信時刻（クールダウン用・永続化）
SAVED_FILES_FILE = "saved_files.json"      # 保存ファイル記録（1日後自動削除用・永続化）
AUTO_DELETE_CHECK_INTERVAL_MS = 60 * 60 * 1000  # 自動削除チェック間隔（1時間）
MERGE_CHECK_INTERVAL_MS = 5 * 1000              # PDFまとめ窓の確定チェック間隔（v1.4.0）
GLOBAL_PRINTER_LABEL = "（全体設定に従う）"  # アカウント毎プリンターの既定選択肢
NO_PRINTER_LABEL = "（なし）"                # v1.5.0: 2台目プリンターの既定選択肢
PENDING_FLUSH_INTERVAL_MS = 60 * 1000  # 保留返信のフラッシュ間隔（1分）
FOLLOWERS_FETCH_CAP = 500              # 友だち一覧の表示名解決の上限（レート配慮）
VERSION_FILE = "VERSION"
LINE_API_BASE = "https://api.line.me"
LINE_DATA_API_BASE = "https://api-data.line.me"
DEFAULT_REPO = "kngmincorp-stack/Line-Print-Receiver"
# 中継サーバー（Cloudflare Worker）。config.json の relay_url で上書き可
DEFAULT_RELAY_URL = "https://line-print-relay.omotenashi-ph.workers.dev"
# ポーリング間隔は routing.poll_interval_seconds で動的決定（v1.3.3 営業時間連動）
FALLBACK_SAVE_DIRNAME = "received"  # 保存先が完全未設定の場合の最終フォールバック
MAIN_WINDOW_SIZE = (680, 760)       # メイン画面の既定（初期）サイズ（v1.6.0 で可変化）
# v1.6.2: 初期サイズより小さくもできる。下限は「5つのタブ見出しと下部の『更新を確認』・
# 自動起動チェックが見え、タブの中身が数行見える」大きさ。収まらない中身はスクロールで届く
MAIN_MIN_SIZE = (380, 220)
# v1.6.2: アカウント追加/編集の下限。OK/キャンセルは常に下端に見え、他はスクロールで届く
DIALOG_MIN_SIZE = (300, 160)
# タイトルバーと枠の分（DPI 非対応アプリの論理ピクセル。Windows 10/11 で 約 31+8 / 8+8）。
# 作業領域からこれを引いた大きさまでを、窓の中身の最大として扱う
WINDOW_FRAME_RESERVE = (16, 40)


def _app_dir():
    if getattr(sys, "frozen", False):
        return os.path.dirname(sys.executable)
    return os.path.dirname(os.path.abspath(__file__))


def _read_version() -> str:
    """VERSIONファイルを読み込む（PyInstaller _internal/ とapp_dir両方を確認）"""
    candidates = []
    if getattr(sys, 'frozen', False) and hasattr(sys, '_MEIPASS'):
        candidates.append(os.path.join(sys._MEIPASS, VERSION_FILE))
    candidates.append(os.path.join(_app_dir(), VERSION_FILE))
    for path in candidates:
        try:
            with open(path, "r", encoding="utf-8") as f:
                ver = f.read().strip()
                if ver:
                    return ver
        except Exception:
            continue
    return "0.0.0"


def _safe_filename(name: str) -> str:
    """ファイル名に使えない文字を除去"""
    return "".join(c if c not in r'\/:*?"<>|' else "_" for c in name)


# ---------------------------------------------------------------------------
# スタートアップ登録（HKCU Run キー / Cloud Printer 同方式）
# ---------------------------------------------------------------------------
_RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
_RUN_VALUE = "LinePrintReceiver"


def _startup_command() -> str:
    """スタートアップ登録用の起動コマンド（--autostart でトレイ常駐起動）"""
    if getattr(sys, 'frozen', False):
        return f'"{sys.executable}" --autostart'
    script = os.path.abspath(__file__)
    interp = sys.executable
    # コンソール窓を出さないよう pythonw を優先
    pythonw = os.path.join(os.path.dirname(interp), "pythonw.exe")
    if os.path.isfile(pythonw):
        interp = pythonw
    return f'"{interp}" "{script}" --autostart'


def _is_startup_registered() -> bool:
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, _RUN_KEY) as key:
            value, _ = winreg.QueryValueEx(key, _RUN_VALUE)
            return bool(value)
    except OSError:
        return False


def _set_startup_registered(enabled: bool):
    with winreg.OpenKey(winreg.HKEY_CURRENT_USER, _RUN_KEY, 0,
                        winreg.KEY_SET_VALUE) as key:
        if enabled:
            winreg.SetValueEx(key, _RUN_VALUE, 0, winreg.REG_SZ, _startup_command())
        else:
            try:
                winreg.DeleteValue(key, _RUN_VALUE)
            except OSError:
                pass


# ---------------------------------------------------------------------------
# 多重起動ガード（B2: 名前付きmutexによるシングルトン）
# トレイ格納で不可視のまま受信継続中に再起動されると、2プロセスが同時
# ポーリングし ACK 前の窓で同一イベントを両取得 → 処方箋の二重印刷・
# 患者への二重返信になるため、2つ目のインスタンスは起動させない。
# ---------------------------------------------------------------------------
_MUTEX_NAME = "LinePrintReceiver_SingleInstance"
_ERROR_ALREADY_EXISTS = 183
_singleton_mutex_handle = None


def _acquire_singleton_mutex() -> bool:
    """名前付きmutexを取得。既存インスタンスがあれば False。

    - Global\\ 名前空間を優先（コーディネータ指定）、権限等で作成不可なら
      Local\\ にフォールバック
    - mutex はプロセス終了（異常終了含む）で OS が自動解放する
    - API 自体が失敗した場合は起動を妨げない（fail-open。受信できない方が重大）
    """
    global _singleton_mutex_handle
    if _singleton_mutex_handle:
        return False  # 同一プロセス内の再取得は「既に起動」扱い
    try:
        kernel32 = ctypes.windll.kernel32
        for name in (f"Global\\{_MUTEX_NAME}", f"Local\\{_MUTEX_NAME}"):
            handle = kernel32.CreateMutexW(None, False, name)
            if not handle:
                continue  # 作成不可 → 次の名前空間へ
            if kernel32.GetLastError() == _ERROR_ALREADY_EXISTS:
                kernel32.CloseHandle(handle)
                return False
            _singleton_mutex_handle = handle
            return True
        return True  # どの名前空間でも作成できない環境 → fail-open
    except Exception:
        return True


def _release_singleton_mutex():
    """mutexを明示解放（テスト用。通常はプロセス終了でOSが解放）。"""
    global _singleton_mutex_handle
    if _singleton_mutex_handle:
        try:
            ctypes.windll.kernel32.CloseHandle(_singleton_mutex_handle)
        except Exception:
            pass
        _singleton_mutex_handle = None


# ---------------------------------------------------------------------------
# 小さくした窓でも中身へ届くためのスクロール枠（v1.6.2）
# ---------------------------------------------------------------------------
def _work_area(widget):
    """主モニターの作業領域 (left, top, right, bottom)（タスクバーを除く）。

    このアプリは DPI 非対応のため、Windows が表示倍率に合わせて縮めた論理座標で返る
    （Tk の winfo_screenwidth/height と同じ座標系）。取得できなければ画面全体、画面も不明なら None。
    """
    try:
        screen = (widget.winfo_screenwidth(), widget.winfo_screenheight())
    except Exception:
        screen = None
    rect = None
    try:
        from ctypes import wintypes
        rc = wintypes.RECT()
        if ctypes.windll.user32.SystemParametersInfoW(0x0030, 0, ctypes.byref(rc), 0):  # SPI_GETWORKAREA
            rect = (rc.left, rc.top, rc.right, rc.bottom)
    except Exception:
        rect = None
    return routing.sanitize_work_area(rect, screen)


# マウスホイールを自分で処理する部品（この上では枠全体をスクロールしない）。
# Listbox はドロップダウン表示中のプリンター一覧も含む（一覧のスクロールは従来どおり）
_WHEEL_SELF_SCROLL_CLASSES = {"Text", "Treeview", "Listbox", "TScrollbar", "Scrollbar"}
# ホイールで値を変えさせない部品（値は変えず、枠のスクロールに回す）
_WHEEL_NO_VALUE_CHANGE_CLASSES = ("TCombobox", "TSpinbox")
CONTENT_WATCH_INTERVAL_MS = 300   # 中身の希望サイズの変化を見る間隔


class ScrollableFrame(ttk.Frame):
    """中身が枠に収まらないときだけスクロールバーを出す枠。中身は self.inner に置く。

    枠が中身より大きいときは中身を枠いっぱいに広げる（expand 指定の部品は従来どおり伸びる）。
    中身が収まっている間はスクロールバーを出さないので、従来の見た目のまま。
    """

    def __init__(self, master, **kw):
        super().__init__(master, **kw)
        try:
            bg = ttk.Style(self).lookup("TFrame", "background")
        except Exception:
            bg = ""
        self.canvas = tk.Canvas(self, highlightthickness=0, borderwidth=0)
        if bg:
            try:
                self.canvas.configure(background=bg)
            except tk.TclError:
                pass
        self.vsb = ttk.Scrollbar(self, orient="vertical", command=self.canvas.yview)
        self.hsb = ttk.Scrollbar(self, orient="horizontal", command=self.canvas.xview)
        self.canvas.configure(yscrollcommand=self.vsb.set, xscrollcommand=self.hsb.set)
        self.canvas.grid(row=0, column=0, sticky="nsew")
        self.rowconfigure(0, weight=1)
        self.columnconfigure(0, weight=1)
        self.inner = ttk.Frame(self.canvas)
        self._item = self.canvas.create_window(0, 0, window=self.inner, anchor="nw")
        self._need = (False, False)
        self._last_req = None
        self.bind("<Configure>", lambda _e: self.relayout(), add="+")
        root = self._root()
        if not getattr(root, "_lpr_scroll_bound", False):
            root.bind_all("<MouseWheel>", _on_scroll_wheel, add="+")
            root.bind_all("<Shift-MouseWheel>", _on_scroll_wheel, add="+")
            root.bind_all("<FocusIn>", _on_scroll_focus, add="+")
            # プリンター欄（Combobox）・部数などの数値欄（Spinbox）は、ttk の既定ではフォーカスが
            # 無くてもホイールで値が変わる。枠をスクロールしているうちにポインタの下へ来ると、
            # 印刷先・部数が無言で変わってしまうので、ホイールでは値を変えず枠のスクロールに回す
            # （クラスの既定動作を置き換える。all より先に走るので "break" で止める）
            for cls in _WHEEL_NO_VALUE_CHANGE_CLASSES:
                root.bind_class(cls, "<MouseWheel>", _on_value_widget_wheel)
            root._lpr_scroll_bound = True
        # 中身の希望サイズが後から変わったとき（注記・状態表示の文字が伸びた等）に合わせ直す。
        # Tk には「希望サイズが変わった」イベントが無いため、変化したときだけ relayout する
        self._watch_id = self.after(CONTENT_WATCH_INTERVAL_MS, self._watch_content)

    def _watch_content(self):
        self._watch_id = None
        try:
            if not self.winfo_exists():
                return
            req = (self.inner.winfo_reqwidth(), self.inner.winfo_reqheight())
            if self._last_req is not None and req != self._last_req:
                self.relayout()
            self._watch_id = self.after(CONTENT_WATCH_INTERVAL_MS, self._watch_content)
        except (tk.TclError, RuntimeError):
            return

    def destroy(self):
        # 予約した監視を取り消してから壊す（残すと破棄後に「invalid command name」が出る）
        if getattr(self, "_watch_id", None):
            try:
                self.after_cancel(self._watch_id)
            except (tk.TclError, RuntimeError):
                pass
            self._watch_id = None
        super().destroy()

    def fit_request(self):
        """枠の希望サイズを中身の自然な大きさにする（ダイアログの初期サイズ計算用）。"""
        self.inner.update_idletasks()
        self.canvas.configure(width=self.inner.winfo_reqwidth(),
                              height=self.inner.winfo_reqheight())

    def relayout(self):
        try:
            aw, ah = self.winfo_width(), self.winfo_height()
            rw, rh = self.inner.winfo_reqwidth(), self.inner.winfo_reqheight()
            vbw, hbh = self.vsb.winfo_reqwidth(), self.hsb.winfo_reqheight()
        except tk.TclError:
            return
        self._last_req = (rw, rh)
        if aw <= 1 or ah <= 1:
            return
        need_v, need_h = routing.scrollbars_needed(aw, ah, rw, rh, vbw, hbh)
        vw = aw - (vbw if need_v else 0)
        vh = ah - (hbh if need_h else 0)
        iw, ih = max(vw, rw), max(vh, rh)
        self.canvas.itemconfigure(self._item, width=iw, height=ih)
        self.canvas.configure(scrollregion=(0, 0, iw, ih))
        if need_v:
            self.vsb.grid(row=0, column=1, sticky="ns")
        else:
            self.vsb.grid_remove()
            self.canvas.yview_moveto(0)
        if need_h:
            self.hsb.grid(row=1, column=0, sticky="ew")
        else:
            self.hsb.grid_remove()
            self.canvas.xview_moveto(0)
        self._need = (need_v, need_h)

    def scroll(self, steps, horizontal=False):
        need_v, need_h = self._need
        if horizontal and need_h:
            self.canvas.xview_scroll(steps, "units")
        elif not horizontal and need_v:
            self.canvas.yview_scroll(steps, "units")

    def see(self, widget):
        """widget が見える位置までスクロールする（Tab キーで画面外の欄へ移ったとき）。"""
        need_v, need_h = self._need
        if not (need_v or need_h):
            return
        try:
            self.update_idletasks()
            iw = int(float(self.canvas.itemcget(self._item, "width")))
            ih = int(float(self.canvas.itemcget(self._item, "height")))
            cw, ch = self.canvas.winfo_width(), self.canvas.winfo_height()
            x = widget.winfo_rootx() - self.inner.winfo_rootx()
            y = widget.winfo_rooty() - self.inner.winfo_rooty()
            w, h = widget.winfo_width(), widget.winfo_height()
            left, top = self.canvas.canvasx(0), self.canvas.canvasy(0)
        except (tk.TclError, ValueError):
            return
        if need_v and ih > 0:
            if y < top:
                self.canvas.yview_moveto(y / ih)
            elif y + h > top + ch:
                self.canvas.yview_moveto(max(0, min(y, y + h - ch)) / ih)
        if need_h and iw > 0:
            if x < left:
                self.canvas.xview_moveto(x / iw)
            elif x + w > left + cw:
                self.canvas.xview_moveto(max(0, min(x, x + w - cw)) / iw)


def _as_widget(ref, base):
    if isinstance(ref, (tk.Misc,)):
        return ref
    try:
        return base.nametowidget(ref)
    except Exception:
        return None


def _scroll_owner_of(widget):
    w = widget
    while w is not None:
        if isinstance(w, ScrollableFrame):
            return w
        w = getattr(w, "master", None)
    return None


def _on_scroll_wheel(event):
    """マウスホイールで、ポインタの下にあるスクロール枠を動かす（Text/一覧の上では動かさない）。"""
    try:
        widget = event.widget
        if not isinstance(widget, tk.Misc):
            return
        if isinstance(event.x_root, int) and isinstance(event.y_root, int):
            under = _as_widget(widget.winfo_containing(event.x_root, event.y_root), widget)
            if under is not None:
                widget = under
        if widget.winfo_class() in _WHEEL_SELF_SCROLL_CLASSES:
            return
        owner = _scroll_owner_of(widget)
        if owner is not None:
            _scroll_by_wheel(owner, event)
    except Exception:
        pass


def _scroll_by_wheel(owner, event):
    delta = int(event.delta or 0)
    if delta == 0:
        return
    steps = -int(delta / 120) or (-1 if delta > 0 else 1)
    try:
        shift = bool(int(event.state or 0) & 0x0001)
    except (TypeError, ValueError):
        shift = False
    owner.scroll(steps, horizontal=shift)


def _on_value_widget_wheel(event):
    """Combobox/Spinbox の上のホイール: 値は変えず、入っているスクロール枠を動かす。

    "break" を返して、ttk 既定の値変更と all の _on_scroll_wheel（二重スクロール）を止める。
    スクロール枠の外にある Combobox/Spinbox では何もしない（値は変わらない）。
    """
    try:
        widget = event.widget
        if isinstance(widget, tk.Misc):
            owner = _scroll_owner_of(widget)
            if owner is not None:
                _scroll_by_wheel(owner, event)
    except Exception:
        pass
    return "break"


def _on_scroll_focus(event):
    try:
        widget = event.widget
        if not isinstance(widget, tk.Misc):
            return
        owner = _scroll_owner_of(widget)
        if owner is not None and widget is not owner.inner:
            owner.see(widget)
    except Exception:
        pass


# ---------------------------------------------------------------------------
# アカウント追加/編集ダイアログ
# ---------------------------------------------------------------------------
class AccountDialog(tk.Toplevel):
    """登録アカウントの追加/編集ダイアログ。

    追加時は受信履歴（known_senders）から選択して userId を確定する
    （userId 手打ち不要のUX）。編集時は userId 固定。
    """

    def __init__(self, parent, known_senders, registered_ids, account=None, app=None,
                 size_store=None):
        super().__init__(parent)
        self.title("アカウント編集" if account else "アカウント追加（受信履歴から選択）")
        # v1.6.0: サイズ変更可。v1.6.2: 初期サイズより小さくもできる（下限 DIALOG_MIN_SIZE）
        self.resizable(True, True)
        self.transient(parent)
        self.grab_set()

        self.result = None
        self._opened_size = None
        self._is_edit = account is not None
        self._app = app                      # 友だち一覧取得・known_sendersマージ用
        # v1.6.0: サイズ記憶（get_window_size / remember_window_size を持つ物。None なら記憶しない）
        self._size_store = size_store
        self._size_key = "account_edit" if self._is_edit else "account_add"
        self._min_size = None
        self._natural_size = None
        self._registered_ids = set(registered_ids or [])
        self._fetching = False
        self._history_rows = []  # [(user_id, display_name, last_received)]
        self._row_names = {}     # user_id -> 表示名（Treeview の values は数値化されるため別に保持）
        self._auto_name = ""     # v1.6.0: 一覧選択で自動入力した表示名（手で書き換えたら保持する判定用）
        self._selection_note = ""  # 絞り込みで選択を解除したときの注記

        acc = account or {}
        self.var_user_id = tk.StringVar(value=acc.get("user_id", ""))
        self.var_display_name = tk.StringVar(value=acc.get("display_name", ""))
        # config.json 手編集で copies が非数値でもダイアログが開けるよう安全にパース
        self.var_copies = tk.IntVar(
            value=min(99, routing.normalize_copies(acc.get("copies", 1))))
        self.var_save_folder = tk.StringVar(value=acc.get("save_folder", ""))
        self._reply_initial = acc.get("reply_message", "")
        # v1.3.0: アカウント毎プリンター（非文字列でも落ちないよう安全にパース）
        raw_printer = acc.get("printer_name")
        self._printer_initial = raw_printer.strip() if isinstance(raw_printer, str) else ""
        # v1.5.0: 2台目プリンター（同じ画像を各プリンターに部数分ずつ印刷）
        raw_printer_2 = acc.get("printer_name_2")
        self._printer_2_initial = raw_printer_2.strip() if isinstance(raw_printer_2, str) else ""
        self.var_print_enabled = tk.BooleanVar(
            value=routing.coerce_bool(acc.get("print_enabled"), default=True))
        # v1.3.2: 保存から1日後の自動削除（デフォルトOFF）
        self.var_auto_delete = tk.BooleanVar(
            value=routing.coerce_bool(acc.get("auto_delete_1day"), default=False))

        if not self._is_edit:
            # 未登録のみ・新しい受信が上（v1.6.0: routing.build_history_rows に集約）
            self._set_history_rows(routing.build_history_rows(known_senders, self._registered_ids))

        self._build_ui()
        self._center()
        if not self._is_edit:
            # v1.6.0: 開いたらすぐ名前を打てるよう検索欄にフォーカス
            self.ent_search.focus_set()
            self.after_idle(self._focus_search)

    def _build_ui(self):
        pad = {"padx": 8, "pady": 3}
        # v1.6.2: 中身はスクロール枠へ。OK/キャンセルは枠の外の下端に置き、小さくしても隠れない
        self._body = ScrollableFrame(self)
        self._body.pack(fill="both", expand=True)
        body = self._body.inner

        if not self._is_edit:
            frm_hist = ttk.LabelFrame(body, text="受信履歴（未登録のアカウント）")
            frm_hist.pack(fill="both", expand=True, padx=10, pady=(10, 4))

            # v1.6.0: 名前検索（入力のたびに絞り込み。空欄で全件）
            row_search = ttk.Frame(frm_hist)
            row_search.pack(side="top", fill="x", padx=6, pady=(6, 0))
            ttk.Label(row_search, text="名前で検索:").pack(side="left")
            self.var_search = tk.StringVar()
            # v1.6.2: 件数・注記を先に右端へパックし、長い注記（選択を解除しました）が出たときは
            # 検索欄の方を縮める（注記が見切れたり、中身の幅が広がって横スクロールが出たりしない）。
            # 検索欄は横いっぱいに広がるので、希望幅（width）を小さくしても通常の見た目は同じ
            self.ent_search = ttk.Entry(row_search, textvariable=self.var_search, width=12)
            self._search_count = tk.StringVar(value="")
            self.lbl_search_count = ttk.Label(row_search, textvariable=self._search_count)
            self.lbl_search_count.pack(side="right")
            self.ent_search.pack(side="left", fill="x", expand=True, padx=(4, 8))
            ttk.Label(frm_hist,
                      text="※ 表示名の一部、または userId の先頭（4文字以上）で探せます。"
                           "ひらがな/カタカナ・全角/半角・大文字/小文字は区別しません。"
                           "空白で区切ると、すべての語を含む相手に絞り込みます（漢字は読みでは探せません）。",
                      foreground="gray", justify="left", wraplength=520).pack(
                side="top", anchor="w", padx=6, pady=(2, 0))

            cols = ("name", "last", "uid")
            # browse = 単一選択（Ctrl+クリックで「選択なし」にできないようにする）
            self.tree_hist = ttk.Treeview(frm_hist, columns=cols, show="headings", height=6,
                                          selectmode="browse")
            self.tree_hist.heading("name", text="表示名")
            self.tree_hist.heading("last", text="最終受信")
            self.tree_hist.heading("uid", text="userId")
            self.tree_hist.column("name", width=150, minwidth=80)
            self.tree_hist.column("last", width=130, minwidth=110, stretch=False)
            self.tree_hist.column("uid", width=220, minwidth=100)
            sb = ttk.Scrollbar(frm_hist, orient="vertical", command=self.tree_hist.yview)
            self.tree_hist.configure(yscrollcommand=sb.set)
            self.tree_hist.pack(side="left", fill="both", expand=True, padx=(6, 0), pady=6)
            sb.pack(side="right", fill="y", pady=6)

            self.tree_hist.bind("<<TreeviewSelect>>", self._on_history_select)
            self._populate_history()
            self.var_search.trace_add("write", lambda *_a: self._populate_history())
            self.ent_search.bind("<Return>", self._on_search_enter)
            self.ent_search.bind("<KP_Enter>", self._on_search_enter)

            row_fetch = ttk.Frame(body)
            row_fetch.pack(fill="x", padx=12, pady=(2, 0))
            self._btn_fetch = ttk.Button(row_fetch, text="友だち一覧から取得",
                                         command=self._fetch_followers)
            self._btn_fetch.pack(side="left")
            self._fetch_status = tk.StringVar(value="")
            ttk.Label(row_fetch, textvariable=self._fetch_status,
                      foreground="gray").pack(side="left", padx=(8, 0))

            self._lbl_no_history = None
            if not self._history_rows:
                self._lbl_no_history = ttk.Label(
                    body, text="※ 受信履歴がありません。相手から画像/メッセージを受信するか、\n"
                               "　「友だち一覧から取得」をお試しください。",
                    foreground="#c62828", justify="left")
                self._lbl_no_history.pack(padx=12, anchor="w")

        frm = ttk.LabelFrame(body, text="アカウント設定")
        frm.pack(fill="x", padx=10, pady=4)

        # v1.3.0: 配置順は 保存先 → 部数 → 返信文 → プリンター・印刷ON/OFF
        # （処理フロー 受信→印刷→保存 の設定を1つの流れで指定できるように）
        ttk.Label(frm, text="userId:").grid(row=0, column=0, sticky="e", **pad)
        ent_uid = ttk.Entry(frm, textvariable=self.var_user_id, width=44, state="readonly")
        ent_uid.grid(row=0, column=1, columnspan=2, sticky="ew", **pad)

        ttk.Label(frm, text="表示名:").grid(row=1, column=0, sticky="e", **pad)
        ttk.Entry(frm, textvariable=self.var_display_name, width=44).grid(
            row=1, column=1, columnspan=2, sticky="ew", **pad)

        ttk.Label(frm, text="保存先フォルダ:").grid(row=2, column=0, sticky="e", **pad)
        ttk.Entry(frm, textvariable=self.var_save_folder, width=36).grid(
            row=2, column=1, sticky="ew", **pad)
        ttk.Button(frm, text="参照...", width=8, command=self._browse_folder).grid(
            row=2, column=2, **pad)
        ttk.Label(frm, text="※ 空欄 = 全体設定（デフォルト設定）の保存先を使用",
                  foreground="gray").grid(row=3, column=1, columnspan=2, sticky="w", padx=8)

        ttk.Label(frm, text="印刷部数:").grid(row=4, column=0, sticky="e", **pad)
        ttk.Spinbox(frm, from_=1, to=99, textvariable=self.var_copies, width=6).grid(
            row=4, column=1, sticky="w", **pad)

        ttk.Checkbutton(frm, text="保存から1日後にファイルを自動削除する",
                        variable=self.var_auto_delete).grid(
            row=5, column=1, columnspan=2, sticky="w", **pad)
        frm.columnconfigure(1, weight=1)

        frm2 = ttk.LabelFrame(body, text="定型文返信メッセージ（空欄 = 返信しない）")
        # v1.6.0: 追加時は広げた分を候補一覧へ、編集時（一覧なし）は返信文欄へ回す
        if self._is_edit:
            frm2.pack(fill="both", expand=True, padx=10, pady=4)
        else:
            frm2.pack(fill="x", padx=10, pady=4)
        self.txt_reply = tk.Text(frm2, font=("MS UI Gothic", 9), height=3, wrap="word", width=56)
        self.txt_reply.pack(fill="both", expand=True, padx=6, pady=6)
        self.txt_reply.insert("1.0", self._reply_initial or "")

        # v1.3.0: アカウント毎プリンター設定
        frm3 = ttk.LabelFrame(body, text="印刷")
        frm3.pack(fill="x", padx=10, pady=4)

        ttk.Label(frm3, text="プリンター1:").grid(row=0, column=0, sticky="e", **pad)
        printers = printing.list_printers()
        values = [GLOBAL_PRINTER_LABEL] + printers
        # 保存済みのプリンターが現在の一覧に無い場合（入替後等）も選択状態を保てるよう追加
        if self._printer_initial and self._printer_initial not in printers:
            values.append(self._printer_initial)
        self.combo_acc_printer = ttk.Combobox(frm3, values=values, state="readonly", width=38)
        self.combo_acc_printer.grid(row=0, column=1, sticky="ew", **pad)
        self.combo_acc_printer.set(self._printer_initial or GLOBAL_PRINTER_LABEL)

        # v1.5.0: 2台目プリンター（「（なし）」= 1台のみ。同じ画像を各プリンターに部数分ずつ印刷）
        ttk.Label(frm3, text="プリンター2:").grid(row=1, column=0, sticky="e", **pad)
        values_2 = [NO_PRINTER_LABEL] + printers
        if self._printer_2_initial and self._printer_2_initial not in printers:
            values_2.append(self._printer_2_initial)
        self.combo_acc_printer_2 = ttk.Combobox(frm3, values=values_2, state="readonly", width=38)
        self.combo_acc_printer_2.grid(row=1, column=1, sticky="ew", **pad)
        self.combo_acc_printer_2.set(self._printer_2_initial or NO_PRINTER_LABEL)
        ttk.Label(frm3, text="※ プリンター2を選ぶと、同じ画像を両方のプリンターから部数分ずつ印刷します",
                  foreground="gray").grid(row=2, column=1, sticky="w", padx=6, pady=(0, 2))

        ttk.Checkbutton(frm3, text="印刷する（OFF = 保存・返信のみ）",
                        variable=self.var_print_enabled).grid(
            row=3, column=1, sticky="w", **pad)
        frm3.columnconfigure(1, weight=1)

        bf = ttk.Frame(self)
        # 下端に固定（パックの順番を本体より前にして、窓が小さくても先に場所を取る）
        bf.pack(side="bottom", pady=(6, 10), before=self._body)
        self._button_bar = bf
        ttk.Button(bf, text="OK", width=10, command=self._on_ok).pack(side="left", padx=8)
        ttk.Button(bf, text="キャンセル", width=10, command=self.destroy).pack(side="left", padx=8)

    # --- 受信履歴一覧と名前検索（v1.6.0） ---
    def _set_history_rows(self, rows):
        self._history_rows = list(rows)
        self._row_names = {uid: name for uid, name, _last in self._history_rows}

    def _focus_search(self):
        if self._ui_alive():
            try:
                self.ent_search.focus_set()
            except Exception:
                pass

    def _populate_history(self):
        """Treeview への流し込みはここだけ（初期表示・検索・友だち一覧取得後）。

        選択中の相手が絞り込み後も一覧にあれば選択を保つ。一覧から外れたら選択を解除し、
        userId 欄も空にする（見えていない相手が userId 欄に残ったまま OK で登録される経路を作らない）。
        """
        rows = routing.filter_history_rows(self._history_rows, self.var_search.get())
        keep = self.var_user_id.get()
        children = self.tree_hist.get_children()
        if children:
            self.tree_hist.delete(*children)
        for uid, name, last in rows:
            self.tree_hist.insert("", "end", iid=uid, values=(name, last, uid))
        self._selection_note = ""
        if keep and self.tree_hist.exists(keep):
            self.tree_hist.selection_set(keep)
            self.tree_hist.see(keep)
        elif keep:
            self._clear_selected_account()
            self._selection_note = "（選択していた相手が一覧から外れたため選択を解除しました）"
        self._update_search_count(len(rows))

    def _update_search_count(self, shown):
        total = len(self._history_rows)
        query_active = bool(routing.split_search_terms(self.var_search.get()))
        if not query_active:
            text, color = f"全{total}件", ""
        elif shown == 0:
            text, color = f"該当なし（全{total}件）", "#c62828"
        else:
            text, color = f"{shown}件 / 全{total}件", ""
        self._search_count.set(text + self._selection_note)
        self.lbl_search_count.configure(
            foreground=color or ("#c62828" if self._selection_note else ""))

    def _clear_selected_account(self):
        self.var_user_id.set("")
        if self._auto_name and self.var_display_name.get() == self._auto_name:
            self.var_display_name.set("")  # 自動入力のままの名前は前の相手のものなので消す
        self._auto_name = ""

    def _on_search_enter(self, _event=None):
        kids = self.tree_hist.get_children()
        if len(kids) == 1:
            self.tree_hist.selection_set(kids[0])
            self.tree_hist.see(kids[0])
            self._on_history_select()  # 仮想イベントを待たずに即反映
        else:
            self.bell()
        return "break"

    def _on_history_select(self, _event=None):
        """userId 欄は常に一覧の選択と一致させる（選択なしなら空）。"""
        sel = self.tree_hist.selection()
        if not sel:
            if self.var_user_id.get():
                self._clear_selected_account()
            return
        uid = sel[0]
        name = self._row_names.get(uid, uid[:8])
        self.var_user_id.set(uid)
        if self._selection_note:  # 選び直したら「選択を解除しました」の注記は消す
            self._selection_note = ""
            self._update_search_count(len(self.tree_hist.get_children()))
        # v1.6.0: 表示名欄が空、または前回自動で入れた名前のままなら新しい相手の名前で上書き。
        # 手で書き換えた名前は保持する（A→B と選び直して userId=B・表示名=A になる取り違え対策）。
        current = self.var_display_name.get()
        if not current.strip() or (self._auto_name and current == self._auto_name):
            self.var_display_name.set(name)
            self._auto_name = name

    # --- 友だち一覧からの取得（v1.2.0） ---
    def _fetch_followers(self):
        """GET /v2/bot/followers/ids で友だち一覧を取得し、表示名を解決して
        受信履歴（known_senders）へマージする。

        注意: この API は LINE 認証済み（青バッジ）/プレミアムアカウント限定。
        未認証アカウントでは 403 等になるため、エラーで落とさず日本語で案内する。
        """
        if self._fetching or self._app is None:
            return
        token = self._app.var_token.get().strip()
        if not token:
            messagebox.showwarning(
                "友だち一覧",
                "先に「LINE API設定」タブで Channel Access Token を設定してください。",
                parent=self)
            return
        self._fetching = True
        self._btn_fetch.configure(state="disabled")
        self._fetch_status.set("友だち一覧を取得中...")
        threading.Thread(target=self._fetch_followers_worker,
                         args=(token,), daemon=True).start()

    def _ui_alive(self) -> bool:
        try:
            return bool(self.winfo_exists())
        except Exception:
            return False

    def _fetch_followers_worker(self, token: str):
        try:
            # --- followers/ids（ページネーション: next start token 対応） ---
            user_ids = []
            start = None
            while True:
                url = f"{LINE_API_BASE}/v2/bot/followers/ids?limit=1000"
                if start:
                    url += f"&start={urllib.parse.quote(start)}"
                req = urllib.request.Request(url, headers={
                    "Authorization": f"Bearer {token}"})
                with urllib.request.urlopen(req, timeout=20, context=_ssl_ctx) as resp:
                    data = json.loads(resp.read())
                ids = data.get("userIds", [])
                if isinstance(ids, list):
                    user_ids.extend([u for u in ids if isinstance(u, str)])
                start = data.get("next")
                if not start or len(user_ids) >= FOLLOWERS_FETCH_CAP:
                    break
        except urllib.error.HTTPError as e:
            if e.code in (400, 403, 404):
                # 未認証アカウント → エラーで落とさず案内（仕様）
                self.after(0, self._show_followers_unavailable)
            else:
                self.after(0, self._on_fetch_error, f"HTTP {e.code}")
            return
        except Exception as e:
            self.after(0, self._on_fetch_error, str(e))
            return

        # --- 表示名解決（レート配慮で逐次 + 進捗表示） ---
        targets = user_ids[:FOLLOWERS_FETCH_CAP]
        resolved = {}
        total = len(targets)
        for i, uid in enumerate(targets):
            if not self._ui_alive():
                return
            name = self._app._get_display_name(uid)
            resolved[uid] = name or uid[:8]
            if (i + 1) % 5 == 0 or i + 1 == total:
                self.after(0, self._set_fetch_status_safe,
                           f"表示名を取得中... {i + 1}/{total}")
        capped = len(user_ids) > FOLLOWERS_FETCH_CAP
        self.after(0, self._on_followers_fetched, resolved, capped)

    def _set_fetch_status_safe(self, text: str):
        if self._ui_alive():
            self._fetch_status.set(text)

    def _show_followers_unavailable(self):
        self._fetching = False
        if not self._ui_alive():
            return
        self._btn_fetch.configure(state="normal")
        self._fetch_status.set("")
        messagebox.showinfo(
            "友だち一覧",
            "この機能はLINE認証済みアカウント限定です。\n\n"
            "未認証アカウントの場合は、相手に一度メッセージ（画像やテキスト）を\n"
            "送ってもらうと受信履歴に自動記録されます。\n"
            "また、新規の友だち追加も自動で受信履歴に記録されます。",
            parent=self)

    def _on_fetch_error(self, err: str):
        self._fetching = False
        if not self._ui_alive():
            return
        self._btn_fetch.configure(state="normal")
        self._fetch_status.set("")
        messagebox.showerror("友だち一覧", f"取得に失敗しました: {err}", parent=self)

    def _on_followers_fetched(self, resolved: dict, capped: bool):
        self._fetching = False
        if not self._ui_alive():
            return
        self._btn_fetch.configure(state="normal")

        # known_senders へマージ（既存の最終受信日時は保持）
        if self._app is not None:
            ks = self._app.known_senders
            for uid, name in resolved.items():
                prev = ks.get(uid) if isinstance(ks.get(uid), dict) else {}
                ks = routing.update_known_senders(
                    ks, uid, name, prev.get("last_received", ""))
            self._app.known_senders = ks
            self._app._save_config()

        # ダイアログの履歴一覧を再構築（未登録のみ）。入力中の検索語の絞り込みは保つ
        merged = self._app.known_senders if self._app is not None else {}
        self._set_history_rows(routing.build_history_rows(merged, self._registered_ids))
        self._populate_history()
        if self._history_rows and self._lbl_no_history is not None:
            self._lbl_no_history.pack_forget()
        self.after_idle(self._body.relayout)  # 中身の高さが変わったのでスクロール範囲を合わせる

        note = f"友だち {len(resolved)}名 を一覧へ反映しました"
        if capped:
            note += f"（{FOLLOWERS_FETCH_CAP}名で打ち切り）"
        self._fetch_status.set(note)

    def _browse_folder(self):
        d = filedialog.askdirectory(parent=self, title="保存先フォルダを選択")
        if d:
            self.var_save_folder.set(d)

    def _on_ok(self):
        uid = self.var_user_id.get().strip()
        if not uid:
            messagebox.showwarning("入力エラー", "受信履歴からアカウントを選択してください。", parent=self)
            return
        if not self._is_edit:
            # v1.6.0: 一覧で選択中の相手と userId 欄が一致するときだけ登録（取り違え防止の最終確認）
            sel = self.tree_hist.selection()
            if len(sel) != 1 or sel[0] != uid:
                if sel:
                    self.tree_hist.selection_remove(*sel)  # 一覧も「選択なし」に揃える
                self._clear_selected_account()
                messagebox.showwarning(
                    "入力エラー",
                    "一覧で選択中のアカウントと userId 欄が一致しません。\n"
                    "一覧からもう一度選択してください。", parent=self)
                return
        name = self.var_display_name.get().strip() or uid[:8]
        try:
            copies = max(1, int(self.var_copies.get()))
        except Exception:
            copies = 1
        printer = self.combo_acc_printer.get().strip()
        if printer == GLOBAL_PRINTER_LABEL:
            printer = ""  # 空 = 全体設定のプリンターにフォールバック
        printer_2 = self.combo_acc_printer_2.get().strip()
        if printer_2 == NO_PRINTER_LABEL:
            printer_2 = ""  # 空 = 2台目なし
        self.result = {
            "user_id": uid,
            "display_name": name,
            "copies": copies,
            "save_folder": self.var_save_folder.get().strip(),
            "reply_message": self.txt_reply.get("1.0", "end-1c"),
            "printer_name": printer,
            "printer_name_2": printer_2,
            "print_enabled": bool(self.var_print_enabled.get()),
            "auto_delete_1day": bool(self.var_auto_delete.get()),
        }
        self.destroy()

    def _center(self):
        self.update_idletasks()
        self._body.fit_request()
        self.update_idletasks()
        # 既定（初期）サイズ = 中身の自然な大きさ（v1.6.0 と同じ）
        nat_w = max(self.winfo_reqwidth(), 560)
        nat_h = self.winfo_reqheight()
        self._natural_size = (nat_w, nat_h)
        # v1.6.2: 下限は小さな固定値。収まらない中身はスクロール、OK/キャンセルは常に見える
        self._min_size = DIALOG_MIN_SIZE
        self.minsize(*DIALOG_MIN_SIZE)
        # v1.6.0: 前回閉じたときのサイズで開く（位置は従来どおり親の中央）
        saved = None
        if self._size_store is not None:
            try:
                saved = self._size_store.get_window_size(self._size_key)
            except Exception:
                saved = None
        # v1.6.2: 作業領域（タスクバーを除く画面）に収める。表示倍率 125%/150% の
        # ノートPCでは既定サイズが画面より高く、OK/キャンセルが画面外へ出ていた
        work = _work_area(self)
        w, h = routing.normalize_window_size(
            saved, (nat_w, nat_h), DIALOG_MIN_SIZE,
            routing.client_size_limit(work, WINDOW_FRAME_RESERVE))
        x = self.master.winfo_rootx() + (self.master.winfo_width() - w) // 2
        y = self.master.winfo_rooty() + (self.master.winfo_height() - h) // 2
        x, y = routing.clamp_window_position(
            x, y, w + WINDOW_FRAME_RESERVE[0], h + WINDOW_FRAME_RESERVE[1], work)
        self.geometry(f"{w}x{h}+{x}+{y}")
        self._opened_size = (w, h)

    def _remember_size(self):
        """閉じる直前のサイズを記憶（通常表示・下限以上のときだけ。最大化/非表示は記憶しない）。"""
        if self._size_store is None or self._min_size is None:
            return
        try:
            state = self.state()
            viewable = bool(self.winfo_viewable())
            w, h = self.winfo_width(), self.winfo_height()
        except tk.TclError:
            return
        if not routing.should_record_window_size(state, viewable, w, h, self._min_size):
            return
        try:
            unchanged = ((w, h) == getattr(self, "_opened_size", None)
                         and self._size_store.get_window_size(self._size_key) is None)
        except Exception:
            unchanged = False
        if not unchanged:  # 一度も動かしていない既定サイズのためだけに config を書かない
            try:
                self._size_store.remember_window_size(self._size_key, w, h)
            except Exception:
                pass

    def destroy(self):
        # OK・キャンセル・×・親の終了、どの閉じ方でも通る
        self._remember_size()
        super().destroy()


# ---------------------------------------------------------------------------
# メインアプリケーション
# ---------------------------------------------------------------------------
class LinePrintReceiver:
    def __init__(self, autostart: bool = False):
        self.root = tk.Tk()
        self._autostart = autostart
        if autostart:
            # スタートアップ起動はウィンドウ非表示（トレイ常駐）で開始
            self.root.withdraw()
        # バージョンはウィンドウタイトルに表示（下部バーには出さない）
        self._version = _read_version()
        self.root.title(f"LINE Print Receiver v{self._version}")
        self.root.geometry("%dx%d" % MAIN_WINDOW_SIZE)
        # v1.6.0: サイズ変更可。広げた分は登録アカウント一覧・ログへ
        # v1.6.2: 初期サイズより小さくもできる（下限 MAIN_MIN_SIZE。収まらない中身はスクロール）
        self.root.resizable(True, True)
        self.root.minsize(*MAIN_MIN_SIZE)

        style = ttk.Style()
        try:
            style.theme_use("winnative")
        except Exception:
            pass
        default_font = ("MS UI Gothic", 9)
        style.configure(".", font=default_font)
        style.configure("TLabelframe.Label", font=("MS UI Gothic", 9, "bold"))

        self.app_dir = _app_dir()
        self.config_path = os.path.join(self.app_dir, CONFIG_FILE)
        self._config_lock = threading.Lock()

        self._receiving = False           # 受信稼働中か（トレイアイコン状態にも使用）

        # タスクトレイ（v1.3.0）
        self._tray_icon = None
        self._tray_hint_shown = False
        self._quitting = False            # _quit_app の冪等化ガード

        # 中継（ポーリング）方式
        self._poll_stop = None            # threading.Event（稼働中のみ）
        self._poll_thread = None
        self._relay_fail_counts = {}      # KVキー -> 連続処理失敗回数
        self._relay_url = DEFAULT_RELAY_URL
        self._processed_lock = threading.Lock()
        self._processed_ids = self._load_processed_ids()

        # 営業時間・保留返信（v1.2.0）
        self.business_hours = routing.default_business_hours()
        self._pending_lock = threading.Lock()
        self._pending_replies = self._load_pending_replies()
        self._flush_running = False

        # 返信クールダウン（v1.3.1）: userId -> 最終返信時刻(ISO)
        self._reply_history_lock = threading.Lock()
        self._reply_history = self._load_reply_history()

        # 保存ファイルの1日後自動削除（v1.3.2）: normcaseパス -> {ts, user_id}
        self._saved_files_lock = threading.Lock()
        self._saved_files = self._load_saved_files()
        self._auto_delete_running = False

        # 複数枚画像→PDF統合（v1.4.0）: userId -> {paths, last_received}
        # メモリ内のみ（再起動で消えても画像は保存済み。PDF化されないだけ）
        self._merge_lock = threading.Lock()
        self._merge_groups = {}

        # データ
        self.accounts: list = []          # 登録アカウント（dictのリスト）
        self.known_senders: dict = {}     # 受信履歴 userId -> {display_name, last_received}
        # v1.6.0 ウィンドウサイズの記憶 {"main"|"account_add"|"account_edit": {width, height}}。
        # 受信スレッドの _save_config からも読まれるため、変更時は辞書ごと差し替える（in-place 変更しない）
        self.window_sizes: dict = {}
        self._main_opened_size = None     # 起動時に開いたサイズ（未変更なら記憶しない）
        self._main_work_area = None       # 起動時の作業領域（初回表示で画面内へ収める用）
        self._main_first_map_done = False
        # 起動時の大きさが反映される前の Configure（中身の幅を測るときに出る）を記憶しないための印
        self._main_size_ready = False
        self._config_load_failed = False  # config.json が読めなかった（壊れている）
        self._saved_window_sizes = {}     # 最後に読み書きした window_sizes（変化時だけ保存する判定用）

        # 更新（UIには出さない。内蔵デフォルトリポジトリで無言チェック）
        self._latest_version = None
        self._latest_zip_url = None
        self._github_repo = DEFAULT_REPO

        # tkinter vars
        self.var_secret = tk.StringVar()
        self.var_token = tk.StringVar()
        self.var_server_status = tk.StringVar(value="停止中")
        self.var_status = tk.StringVar(value="受信停止中")

        # 全体設定（未登録アカウント = デフォルト設定）
        self.var_default_folder = tk.StringVar()
        self.var_default_copies = tk.IntVar(value=1)
        self.var_printer = tk.StringVar()
        self.var_print_enabled = tk.BooleanVar(value=True)
        self.var_holiday_respond = tk.BooleanVar(value=False)  # 祝日も対応（応答）する
        self.var_cooldown_min = tk.IntVar(value=routing.REPLY_COOLDOWN_DEFAULT_MIN)
        self.var_auto_mark_read = tk.BooleanVar(value=True)    # 自動既読（v1.3.2）
        # 複数枚画像→PDF統合（v1.4.0。デフォルトON）
        self.var_merge_pdf = tk.BooleanVar(value=True)
        self.var_merge_wait = tk.IntVar(value=routing.MERGE_WAIT_DEFAULT_SEC)
        self._default_reply_text = ""

        # 自動既読のエラー抑制（v1.3.2）
        self._mark_read_4xx_logged = False
        self._mark_read_err_streak = 0
        # 起動時更新確認の再試行（1回のみ）
        self._update_retry_scheduled = False

        self._load_config()
        self._build_ui()
        # v1.6.0: 前回の通常表示サイズで開く（位置は従来どおり OS 任せ）
        # v1.6.2: 作業領域（タスクバーを除く画面）に収める。表示倍率 125%/150% のノートPCでは
        # 既定の高さ 760 が画面より高く、下端（つまみ・ボタン）が画面外に出て変更できなかった
        self._main_work_area = _work_area(self.root)
        default = MAIN_WINDOW_SIZE
        if "main" not in self.window_sizes:
            # v1.6.2: 記憶サイズが無いとき、タブの中身の幅が初期幅に収まらなければ（フォント差・
            # 文字サイズ拡大）その分だけ広げ、何も触っていない状態で横スクロールバーを出さない
            default = (max(MAIN_WINDOW_SIZE[0], self._natural_main_width()), MAIN_WINDOW_SIZE[1])
        w, h = routing.normalize_window_size(
            self.window_sizes.get("main"), default, MAIN_MIN_SIZE,
            routing.client_size_limit(self._main_work_area, WINDOW_FRAME_RESERVE))
        self.root.geometry(f"{w}x{h}")
        self._main_opened_size = (w, h)
        self.root.after_idle(self._mark_main_size_ready)  # 上の geometry の反映後に立つ
        self.root.bind("<Configure>", self._on_root_configure, add="+")
        self.root.bind("<Map>", self._on_root_first_map, add="+")

    # -----------------------------------------------------------------------
    # UI構築
    # -----------------------------------------------------------------------
    def _build_ui(self):
        notebook = ttk.Notebook(self.root)
        notebook.pack(fill="both", expand=True, padx=6, pady=(6, 0))
        self._notebook = notebook
        self._scroll_frames = []   # v1.6.2: 小さくしたときスクロールで中身へ届くタブ

        self._build_tab_line(notebook)
        self._build_tab_accounts(notebook)
        self._build_tab_general(notebook)
        self._build_tab_hours(notebook)
        self._build_tab_log(notebook)
        self._build_bottom_bar()

    # --- タブ1: LINE API設定 ---
    def _natural_main_width(self) -> int:
        """全タブの中身が横スクロールなしで収まるメイン画面の幅（窓の中身の幅）。"""
        try:
            self.root.update_idletasks()
            for frame in self._scroll_frames:
                frame.canvas.configure(width=frame.inner.winfo_reqwidth())
            self.root.update_idletasks()
            return int(self.root.winfo_reqwidth())
        except tk.TclError:
            return MAIN_WINDOW_SIZE[0]

    def _add_scroll_tab(self, nb, text):
        """v1.6.2: スクロール枠のタブを追加して、中身を置く枠を返す。"""
        frame = ScrollableFrame(nb)
        nb.add(frame, text=text)
        self._scroll_frames.append(frame)
        return frame.inner

    def _build_tab_line(self, nb):
        tab = self._add_scroll_tab(nb, " LINE API設定 ")

        frm = ttk.LabelFrame(tab, text="Messaging API")
        frm.pack(fill="x", padx=8, pady=(8, 4))

        ttk.Label(frm, text="Channel Secret:").grid(row=0, column=0, sticky="w", padx=6, pady=3)
        self.ent_secret = ttk.Entry(frm, textvariable=self.var_secret, width=50, show="*")
        self.ent_secret.grid(row=0, column=1, padx=6, pady=3, sticky="ew")

        ttk.Label(frm, text="Channel Access Token:").grid(row=1, column=0, sticky="w", padx=6, pady=3)
        self.ent_token = ttk.Entry(frm, textvariable=self.var_token, width=50, show="*")
        self.ent_token.grid(row=1, column=1, padx=6, pady=3, sticky="ew")

        self.var_show_keys = tk.BooleanVar(value=False)
        ttk.Checkbutton(frm, text="表示", variable=self.var_show_keys,
                        command=self._toggle_show_keys).grid(row=0, column=2, rowspan=2, padx=6)
        frm.columnconfigure(1, weight=1)

        frm2 = ttk.LabelFrame(tab, text="受信（中継サーバー方式・ngrok不要）")
        frm2.pack(fill="x", padx=8, pady=4)

        ttk.Label(frm2, text="Webhook URL:").grid(row=0, column=0, sticky="w", padx=6, pady=3)
        self.var_webhook_url = tk.StringVar(
            value=self._relay_url.rstrip("/") + "/webhook")
        ttk.Entry(frm2, textvariable=self.var_webhook_url, state="readonly", width=45).grid(
            row=0, column=1, columnspan=2, padx=6, pady=3, sticky="ew")

        ttk.Label(frm2, text="状態:").grid(row=1, column=0, sticky="w", padx=6, pady=3)
        ttk.Label(frm2, textvariable=self.var_server_status).grid(row=1, column=1, sticky="w", padx=6, pady=3)

        btn_frame = ttk.Frame(frm2)
        btn_frame.grid(row=1, column=2, padx=6, pady=3, sticky="e")
        self.btn_server_start = ttk.Button(btn_frame, text="起動", width=8, command=self._start_server)
        self.btn_server_start.pack(side="left", padx=2)
        self.btn_server_stop = ttk.Button(btn_frame, text="停止", width=8,
                                          command=self._stop_server, state="disabled")
        self.btn_server_stop.pack(side="left", padx=2)
        frm2.columnconfigure(1, weight=1)

        frm3 = ttk.LabelFrame(tab, text="使い方")
        frm3.pack(fill="both", expand=True, padx=8, pady=4)

        guide = (
            "1. LINE Developers (developers.line.biz) でMessaging APIチャネル作成\n"
            "2. 「チャネル基本設定」→ Channel Secret をコピー → 上に貼り付け\n"
            "3. 「Messaging API設定」→ Channel Access Token を発行・コピー → 上に貼り付け\n"
            "4. LINE Developers「Messaging API設定」→「Webhookの利用」をON\n"
            "5. 「全体設定」タブで保存先フォルダ・プリンターを設定\n"
            "6. 「起動」→ Webhook URLは自動設定されます\n"
            "7. 画像受信 → カラー印刷 → 保存先フォルダへ保存 → 自動返信"
        )
        ttk.Label(frm3, text=guide, justify="left", wraplength=620).pack(padx=8, pady=6, anchor="nw")

    # --- タブ2: アカウント設定 ---
    def _build_tab_accounts(self, nb):
        tab = self._add_scroll_tab(nb, " アカウント設定 ")

        btn_frame = ttk.Frame(tab)
        btn_frame.pack(fill="x", padx=8, pady=(8, 2))
        ttk.Button(btn_frame, text="追加（受信履歴から）...", command=self._add_account).pack(side="left", padx=(0, 4))
        ttk.Button(btn_frame, text="編集...", command=self._edit_account).pack(side="left", padx=4)
        ttk.Button(btn_frame, text="削除", command=self._delete_account).pack(side="left", padx=4)

        tree_frame = ttk.Frame(tab)
        tree_frame.pack(fill="both", expand=True, padx=8, pady=(2, 4))

        cols = ("name", "copies", "folder", "printer", "reply", "autodel")
        self.tree_accounts = ttk.Treeview(tree_frame, columns=cols, show="headings", height=12)
        self.tree_accounts.heading("name", text="表示名")
        self.tree_accounts.heading("copies", text="部数")
        self.tree_accounts.heading("folder", text="保存先")
        self.tree_accounts.heading("printer", text="プリンター")
        self.tree_accounts.heading("reply", text="返信文")
        self.tree_accounts.heading("autodel", text="1日削除")
        self.tree_accounts.column("name", width=110, minwidth=80)
        self.tree_accounts.column("copies", width=44, minwidth=40, anchor="center", stretch=False)
        self.tree_accounts.column("folder", width=200, minwidth=120)
        self.tree_accounts.column("printer", width=110, minwidth=70)
        self.tree_accounts.column("reply", width=56, minwidth=50, anchor="center", stretch=False)
        self.tree_accounts.column("autodel", width=60, minwidth=54, anchor="center", stretch=False)

        sb = ttk.Scrollbar(tree_frame, orient="vertical", command=self.tree_accounts.yview)
        self.tree_accounts.configure(yscrollcommand=sb.set)
        self.tree_accounts.pack(side="left", fill="both", expand=True)
        sb.pack(side="right", fill="y")

        self.tree_accounts.bind("<Double-1>", lambda e: self._edit_account())

        ttk.Label(tab, text="※ 未登録アカウントからの受信は「全体設定」タブのデフォルト設定で処理されます。\n"
                            "※ 「追加」を押すと受信履歴（過去に画像を送ってきた相手）から選択できます。",
                  foreground="gray", justify="left").pack(padx=10, pady=(0, 8), anchor="w")

        self._refresh_accounts_tree()

    # --- タブ3: 全体設定 ---
    def _build_tab_general(self, nb):
        tab = self._add_scroll_tab(nb, " 全体設定 ")

        # v1.3.0: 未登録アカウント設定として1つの流れに統合
        # （上から: 保存先 → 印刷部数 → 返信文 → 印刷項目）
        frm = ttk.LabelFrame(tab, text="未登録アカウントの設定（デフォルト設定）")
        frm.pack(fill="x", padx=8, pady=(8, 4))

        ttk.Label(frm, text="保存先フォルダ:").grid(row=0, column=0, sticky="e", padx=6, pady=3)
        ttk.Entry(frm, textvariable=self.var_default_folder, width=44).grid(
            row=0, column=1, sticky="ew", padx=6, pady=3)
        ttk.Button(frm, text="参照...", width=8,
                   command=lambda: self._browse_into(self.var_default_folder)).grid(row=0, column=2, padx=6)

        ttk.Label(frm, text="印刷部数:").grid(row=1, column=0, sticky="e", padx=6, pady=3)
        ttk.Spinbox(frm, from_=1, to=99, textvariable=self.var_default_copies, width=6).grid(
            row=1, column=1, sticky="w", padx=6, pady=3)

        ttk.Label(frm, text="返信文:").grid(row=2, column=0, sticky="ne", padx=6, pady=3)
        self.txt_default_reply = tk.Text(frm, font=("MS UI Gothic", 9), height=3, wrap="word")
        self.txt_default_reply.grid(row=2, column=1, columnspan=2, sticky="ew", padx=6, pady=3)
        self.txt_default_reply.insert("1.0", self._default_reply_text or "")
        ttk.Label(frm, text="※ 空欄 = 返信しない", foreground="gray").grid(
            row=3, column=1, sticky="w", padx=6, pady=(0, 4))

        # v1.3.1: 返信クールダウン
        ttk.Label(frm, text="同じ相手への返信間隔:").grid(row=4, column=0, sticky="e", padx=6, pady=3)
        row_cd = ttk.Frame(frm)
        row_cd.grid(row=4, column=1, sticky="w", padx=6, pady=3)
        ttk.Spinbox(row_cd, from_=0, to=120, textvariable=self.var_cooldown_min,
                    width=6).pack(side="left")
        ttk.Label(row_cd, text="分（0 = 毎回返信。複数枚まとめて送る相手への連続返信を防ぎます）",
                  foreground="gray").pack(side="left", padx=(6, 0))

        ttk.Separator(frm, orient="horizontal").grid(
            row=5, column=0, columnspan=3, sticky="ew", padx=6, pady=4)

        ttk.Label(frm, text="プリンター:").grid(row=6, column=0, sticky="e", padx=6, pady=3)
        self.combo_printer = ttk.Combobox(frm, textvariable=self.var_printer, state="readonly", width=42)
        self.combo_printer.grid(row=6, column=1, sticky="ew", padx=6, pady=3)
        ttk.Button(frm, text="再読込", width=8, command=self._reload_printers).grid(row=6, column=2, padx=6)
        ttk.Label(frm, text="※ 未選択 = OSの通常使うプリンター", foreground="gray").grid(
            row=7, column=1, sticky="w", padx=6, pady=(0, 2))

        ttk.Checkbutton(frm, text="受信した画像を自動印刷する（カラー）",
                        variable=self.var_print_enabled).grid(
            row=8, column=1, columnspan=2, sticky="w", padx=6, pady=(0, 2))

        ttk.Checkbutton(frm, text="受信メッセージに自動で既読を付ける",
                        variable=self.var_auto_mark_read).grid(
            row=9, column=1, columnspan=2, sticky="w", padx=6, pady=(0, 6))
        frm.columnconfigure(1, weight=1)
        self._reload_printers(initial=True)

        # v1.4.0: 複数枚画像のPDFまとめ（全アカウント共通）
        frm_pdf = ttk.LabelFrame(tab, text="複数枚画像のPDFまとめ")
        frm_pdf.pack(fill="x", padx=8, pady=4)

        ttk.Checkbutton(frm_pdf, text="同じ送信者の複数枚画像を1つのPDFにまとめる",
                        variable=self.var_merge_pdf).grid(
            row=0, column=0, columnspan=3, sticky="w", padx=6, pady=(4, 2))

        ttk.Label(frm_pdf, text="まとめ待ち時間:").grid(
            row=1, column=0, sticky="e", padx=6, pady=(0, 4))
        ttk.Spinbox(frm_pdf, from_=routing.MERGE_WAIT_MIN_SEC,
                    to=routing.MERGE_WAIT_MAX_SEC, increment=10,
                    textvariable=self.var_merge_wait, width=6).grid(
            row=1, column=1, sticky="w", padx=2, pady=(0, 4))
        ttk.Label(frm_pdf, text="秒（最後の受信からこの時間で確定。10〜600秒）",
                  foreground="gray").grid(row=1, column=2, sticky="w", padx=4, pady=(0, 4))
        ttk.Label(frm_pdf, text="※ 画像は受信毎に即印刷・即保存され、待ち時間の経過後に"
                                "2枚以上あればPDFへまとめます（1枚のみは画像のまま）。",
                  foreground="gray", justify="left").grid(
            row=2, column=0, columnspan=3, sticky="w", padx=6, pady=(0, 4))
        frm_pdf.columnconfigure(2, weight=1)

        ttk.Label(tab, text="処理の流れ: 画像受信 → カラー印刷 → 保存先フォルダへ保存 → 自動返信\n"
                            "（印刷に失敗しても保存は必ず実行されます）",
                  foreground="gray", justify="left").pack(padx=10, pady=(2, 0), anchor="w")

        ttk.Button(tab, text="設定を保存", command=self._save_settings_clicked).pack(
            padx=8, pady=8, anchor="e")

    # --- タブ4: 営業時間 ---
    def _build_tab_hours(self, nb):
        tab = self._add_scroll_tab(nb, " 営業時間 ")

        ttk.Label(tab, text="営業時間外に届いた画像は「印刷・保存」だけ即実行し、\n"
                            "定型文返信は翌営業日（営業時間開始後）にまとめて送信します。",
                  justify="left").pack(padx=10, pady=(10, 4), anchor="w")

        frm = ttk.LabelFrame(tab, text="曜日毎の営業時間")
        frm.pack(fill="x", padx=8, pady=4)

        self.bh_vars = {}
        day_labels = [("mon", "月"), ("tue", "火"), ("wed", "水"), ("thu", "木"),
                      ("fri", "金"), ("sat", "土"), ("sun", "日")]
        bh = routing.normalize_business_hours(self.business_hours)
        for i, (key, label) in enumerate(day_labels):
            d = bh[key]
            v_open = tk.BooleanVar(value=d["open"])
            v_start = tk.StringVar(value=d["start"])
            v_end = tk.StringVar(value=d["end"])
            self.bh_vars[key] = (v_open, v_start, v_end)

            ttk.Checkbutton(frm, text=f"{label}曜日  営業", variable=v_open).grid(
                row=i, column=0, sticky="w", padx=(10, 16), pady=2)
            ttk.Entry(frm, textvariable=v_start, width=7, justify="center").grid(
                row=i, column=1, padx=2, pady=2)
            ttk.Label(frm, text="〜").grid(row=i, column=2, padx=2)
            ttk.Entry(frm, textvariable=v_end, width=7, justify="center").grid(
                row=i, column=3, padx=2, pady=2)
        ttk.Label(frm, text="※ 時刻は HH:MM 形式（例 09:00）。不正な値は 09:00〜18:00 に自動補正されます。\n"
                            "※ 開始時刻ちょうどは営業中、終了時刻ちょうどは営業外の扱いです。",
                  foreground="gray", justify="left").grid(
            row=len(day_labels), column=0, columnspan=4, sticky="w", padx=10, pady=(4, 6))

        # v1.3.0: 祝日対応
        frm_holiday = ttk.LabelFrame(tab, text="祝日")
        frm_holiday.pack(fill="x", padx=8, pady=4)
        ttk.Checkbutton(frm_holiday, text="祝日も対応（応答）する",
                        variable=self.var_holiday_respond).pack(padx=10, pady=(6, 0), anchor="w")
        holiday_note = ("※ OFF（推奨）: 日本の祝日は休業扱いとなり、返信は翌営業日にまとめて送信します。\n"
                        "　 保存・印刷は祝日でも即時実行されます。\n"
                        "※ ON: 祝日も上の曜日設定どおりに返信します。")
        if not routing.HAS_JPHOLIDAY:
            holiday_note += "\n※ 祝日データ（jpholiday）が見つからないため、現在は祝日を判定できません。"
        ttk.Label(frm_holiday, text=holiday_note, foreground="gray",
                  justify="left").pack(padx=10, pady=(2, 6), anchor="w")

        note = ttk.LabelFrame(tab, text="ご注意（LINE公式アカウントのメッセージ枠）")
        note.pack(fill="x", padx=8, pady=4)
        ttk.Label(note, text="・営業時間内の即時返信（Reply）は無料・無制限です。\n"
                             "・営業時間外に保留した返信の送信（Push）は、無料プランの月200通枠を消費します。\n"
                             "・同じ相手からの同一文面の保留返信は1通に集約されます。\n"
                             "・保留から7日を超えた返信は送信せず破棄されます（ログに記録）。",
                  justify="left").pack(padx=10, pady=6, anchor="w")

        ttk.Button(tab, text="設定を保存", command=self._save_settings_clicked).pack(
            padx=8, pady=8, anchor="e")

    # --- タブ5: ログ ---
    def _build_tab_log(self, nb):
        tab = ttk.Frame(nb)
        nb.add(tab, text=" ログ ")

        self.log_text = scrolledtext.ScrolledText(
            tab, font=("MS Gothic", 9), state="disabled", wrap="word")
        self.log_text.pack(fill="both", expand=True, padx=6, pady=6)

    def _build_bottom_bar(self):
        # -- ステータスバー --
        # （表示は「更新を確認」ボタンと自動起動チェックのみ。技術用語は出さない）
        bar = ttk.Frame(self.root)
        # v1.6.2: 窓を小さくしても隠れないよう下端に固定（パック順をタブより前にして先に場所を取る）
        bar.pack(side="bottom", fill="x", padx=6, pady=4, before=self._notebook)

        lbl_status = ttk.Label(bar, textvariable=self.var_status)

        self.btn_check_update_manual = ttk.Button(
            bar, text="更新を確認", command=self._manual_check_update)
        self.btn_check_update_manual.pack(side="right", padx=(0, 4))

        self.var_startup = tk.BooleanVar(value=_is_startup_registered())
        ttk.Checkbutton(bar, text="Windows起動時に自動起動",
                        variable=self.var_startup,
                        command=self._on_startup_toggled).pack(side="right", padx=(0, 12))
        # 状態の文字は最後にパック（幅が足りないときはボタンより先に文字が切れる）
        lbl_status.pack(side="left", padx=4)

    def _on_startup_toggled(self):
        """スタートアップ登録チェックボックスの切り替え"""
        enabled = self.var_startup.get()
        try:
            _set_startup_registered(enabled)
            if enabled:
                self._log("スタートアップに登録しました（Windows起動時にトレイ常駐で自動起動・受信開始）")
            else:
                self._log("スタートアップ登録を解除しました")
        except Exception as e:
            self.var_startup.set(_is_startup_registered())
            messagebox.showerror("エラー", f"スタートアップ登録の変更に失敗しました:\n{e}")

    # -----------------------------------------------------------------------
    # UI操作
    # -----------------------------------------------------------------------
    def _toggle_show_keys(self):
        show = "" if self.var_show_keys.get() else "*"
        self.ent_secret.configure(show=show)
        self.ent_token.configure(show=show)

    def _browse_into(self, var: tk.StringVar):
        d = filedialog.askdirectory(title="フォルダを選択")
        if d:
            var.set(d)

    def _reload_printers(self, initial=False):
        printers = printing.list_printers()
        current = self.var_printer.get()
        self.combo_printer["values"] = [""] + printers
        if current and current not in printers:
            if not initial:
                self._log(f"注意: 保存されていたプリンター '{current}' が見つかりません。")
        if not initial:
            self._log(f"プリンター一覧を再読込しました（{len(printers)}台）")

    def _save_settings_clicked(self):
        self._save_config()
        self._log("設定を保存しました。")

    # --- アカウント CRUD ---
    def _refresh_accounts_tree(self):
        for item in self.tree_accounts.get_children():
            self.tree_accounts.delete(item)
        for acc in self.accounts:
            reply = (acc.get("reply_message") or "").strip()
            raw_printer = acc.get("printer_name")
            printer = raw_printer.strip() if isinstance(raw_printer, str) else ""
            raw_printer_2 = acc.get("printer_name_2")
            printer_2 = raw_printer_2.strip() if isinstance(raw_printer_2, str) else ""
            if not routing.coerce_bool(acc.get("print_enabled"), default=True):
                printer_disp = "印刷しない"
            else:
                printer_disp = printer or "(全体)"
                if printer_2:
                    printer_disp += " + " + printer_2  # v1.5.0: 2台印刷
            self.tree_accounts.insert("", "end", values=(
                acc.get("display_name", ""),
                acc.get("copies", 1),
                acc.get("save_folder", "") or "（全体設定）",
                printer_disp,
                "あり" if reply else "なし",
                "ON" if routing.coerce_bool(acc.get("auto_delete_1day"),
                                            default=False) else "OFF",
            ))

    def _selected_account_index(self):
        sel = self.tree_accounts.selection()
        if not sel:
            return None
        return list(self.tree_accounts.get_children()).index(sel[0])

    def _add_account(self):
        registered = {a.get("user_id", "") for a in self.accounts}
        dlg = AccountDialog(self.root, dict(self.known_senders), registered, app=self,
                            size_store=self)
        self.root.wait_window(dlg)
        if dlg.result:
            if dlg.result["user_id"] in registered:
                self._save_if_window_sizes_changed()
                messagebox.showwarning("重複", "このuserIdは既に登録されています。")
                return
            self.accounts.append(dlg.result)
            self._refresh_accounts_tree()
            self._save_config()
            self._log(f"アカウント登録: {dlg.result['display_name']}")
        else:
            self._save_if_window_sizes_changed()  # キャンセルでもサイズは記憶する

    def _edit_account(self):
        idx = self._selected_account_index()
        if idx is None:
            messagebox.showinfo("選択", "編集するアカウントを選択してください。")
            return
        dlg = AccountDialog(self.root, {}, set(), account=self.accounts[idx], size_store=self)
        self.root.wait_window(dlg)
        if dlg.result:
            self.accounts[idx] = dlg.result
            self._refresh_accounts_tree()
            self._save_config()
            self._log(f"アカウント更新: {dlg.result['display_name']}")
        else:
            self._save_if_window_sizes_changed()  # キャンセルでもサイズは記憶する

    def _delete_account(self):
        idx = self._selected_account_index()
        if idx is None:
            messagebox.showinfo("選択", "削除するアカウントを選択してください。")
            return
        acc = self.accounts[idx]
        if not messagebox.askyesno("確認", f"[{acc.get('display_name', '')}] を削除しますか？\n"
                                           "（以後は未登録アカウントとして処理されます）"):
            return
        del self.accounts[idx]
        self._refresh_accounts_tree()
        self._save_config()
        self._log(f"アカウント削除: {acc.get('display_name', '')}")

    # -----------------------------------------------------------------------
    # ログ
    # -----------------------------------------------------------------------
    def _log(self, msg: str):
        ts = datetime.now().strftime("%H:%M:%S")
        line = f"[{ts}] {msg}\n"
        self.log_text.configure(state="normal")
        self.log_text.insert("end", line)
        self.log_text.see("end")
        self.log_text.configure(state="disabled")

    def _log_safe(self, msg: str):
        try:
            self.root.after(0, self._log, msg)
        except Exception:
            # 終了処理中（root破棄後）に例外ハンドラ内から呼ばれても
            # ワーカースレッドを死なせない（v1.3.2 耐性総点検）
            pass

    # -----------------------------------------------------------------------
    # 設定 保存/読込
    # -----------------------------------------------------------------------
    def _load_config(self):
        if not os.path.isfile(self.config_path):
            return
        try:
            with open(self.config_path, "r", encoding="utf-8") as f:
                cfg = json.load(f)
            self.var_secret.set(cfg.get("channel_secret", ""))
            self.var_token.set(cfg.get("channel_access_token", ""))
            # 旧キー port / ngrok_auth_token / receive_mode / yakushimaru_folder は
            # v1.3.0 で廃止（後方互換のため存在しても無視して読み飛ばす）
            self._relay_url = (cfg.get("relay_url") or "").strip() or DEFAULT_RELAY_URL
            self.business_hours = routing.normalize_business_hours(
                cfg.get("business_hours"))
            self.var_holiday_respond.set(
                routing.coerce_bool(cfg.get("respond_on_holidays"), default=False))
            self.var_cooldown_min.set(routing.normalize_cooldown_minutes(
                cfg.get("reply_cooldown_minutes")))
            self.var_auto_mark_read.set(
                routing.coerce_bool(cfg.get("auto_mark_read"), default=True))
            # PDFまとめ（v1.4.0）: 不正値は 120秒/ON に正規化
            self.var_merge_pdf.set(
                routing.coerce_bool(cfg.get("merge_pdf_enabled"), default=True))
            self.var_merge_wait.set(routing.normalize_merge_wait_seconds(
                cfg.get("merge_pdf_wait_seconds")))
            self.accounts = [a for a in cfg.get("accounts", []) if isinstance(a, dict)]
            self.var_default_folder.set(cfg.get("default_save_folder", ""))
            try:
                self.var_default_copies.set(max(1, int(cfg.get("default_copies", 1))))
            except Exception:
                self.var_default_copies.set(1)
            self._default_reply_text = cfg.get("default_reply_message", "")
            self.var_printer.set(cfg.get("printer_name", ""))
            # 文字列"false"等の手編集にも耐性を持たせる（アカウント個別と同一規約）
            self.var_print_enabled.set(
                routing.coerce_bool(cfg.get("print_enabled", True), default=True))
            ks = cfg.get("known_senders", {})
            self.known_senders = ks if isinstance(ks, dict) else {}
            # 後方互換で読むが UI には出さない
            self._github_repo = cfg.get("github_repo", DEFAULT_REPO) or DEFAULT_REPO
            # v1.6.0: ウィンドウサイズ（無い・壊れた値は捨てる。既定サイズで開く）
            self.window_sizes = routing.sanitize_window_sizes(cfg.get("window_sizes"))
            self._saved_window_sizes = dict(self.window_sizes)
        except Exception:
            self._config_load_failed = True

    def _collect_config(self) -> dict:
        try:
            default_copies = max(1, int(self.var_default_copies.get()))
        except Exception:
            default_copies = 1
        return {
            "channel_secret": self.var_secret.get(),
            "channel_access_token": self.var_token.get(),
            "relay_url": self._relay_url,
            "accounts": list(self.accounts),
            "default_save_folder": self.var_default_folder.get(),
            "default_copies": default_copies,
            "default_reply_message": self.txt_default_reply.get("1.0", "end-1c")
                if hasattr(self, "txt_default_reply") else self._default_reply_text,
            "printer_name": self.var_printer.get(),
            "print_enabled": self.var_print_enabled.get(),
            "respond_on_holidays": bool(self.var_holiday_respond.get()),
            "reply_cooldown_minutes": self._get_cooldown_minutes(),
            "auto_mark_read": bool(self.var_auto_mark_read.get()),
            "merge_pdf_enabled": bool(self.var_merge_pdf.get()),
            "merge_pdf_wait_seconds": self._get_merge_wait_seconds(),
            "known_senders": dict(self.known_senders),
            "github_repo": self._github_repo,
            "business_hours": self._collect_business_hours(),
            "window_sizes": routing.sanitize_window_sizes(self.window_sizes),
        }

    def _collect_business_hours(self) -> dict:
        """営業時間タブのUI値から business_hours を構築（UI未構築時は現値）。"""
        if not hasattr(self, "bh_vars"):
            return routing.normalize_business_hours(self.business_hours)
        raw = {}
        for key, (v_open, v_start, v_end) in self.bh_vars.items():
            try:
                raw[key] = {
                    "open": bool(v_open.get()),
                    "start": v_start.get().strip(),
                    "end": v_end.get().strip(),
                }
            except Exception:
                pass
        bh = routing.normalize_business_hours(raw)
        self.business_hours = bh
        return bh

    def _save_config(self):
        cfg = self._collect_config()
        with self._config_lock:
            try:
                with open(self.config_path, "w", encoding="utf-8") as f:
                    json.dump(cfg, f, ensure_ascii=False, indent=2)
                self._saved_window_sizes = cfg["window_sizes"]
            except Exception:
                pass

    # -----------------------------------------------------------------------
    # ウィンドウサイズの記憶（v1.6.0）
    # -----------------------------------------------------------------------
    def get_window_size(self, key):
        return self.window_sizes.get(key)

    def remember_window_size(self, key, width, height):
        """メモリ上のサイズを更新（ディスクへは次の _save_config で書く）。辞書ごと差し替える。"""
        entry = {"width": int(width), "height": int(height)}
        if self.window_sizes.get(key) == entry:
            return
        new = dict(self.window_sizes)
        new[key] = entry
        self.window_sizes = new

    def _mark_main_size_ready(self):
        self._main_size_ready = True

    def _record_main_size(self):
        """メイン画面が通常表示のときだけ現在サイズを記憶（最大化・最小化・トレイ格納中は記憶しない）。"""
        try:
            state = self.root.state()
            viewable = bool(self.root.winfo_viewable())
            w, h = self.root.winfo_width(), self.root.winfo_height()
        except tk.TclError:
            return
        if not routing.should_record_window_size(state, viewable, w, h, MAIN_MIN_SIZE):
            return
        if not self._main_size_ready:
            if (w, h) != self._main_opened_size:
                return  # 起動時の大きさが反映される前の途中経過（v1.6.2）
            self._main_size_ready = True
        if (w, h) == self._main_opened_size and "main" not in self.window_sizes:
            return  # 起動時の大きさのまま（一度も変えていない）なら記憶しない
        self.remember_window_size("main", w, h)

    def _on_root_configure(self, event):
        if event.widget is self.root:
            self._record_main_size()

    def _on_root_first_map(self, event):
        """初めて画面に出たとき（通常起動、または --autostart 後にトレイから開いたとき）1回だけ、
        窓の下端・右端が作業領域からはみ出していれば内側へ動かす（v1.6.2）。"""
        if event.widget is not self.root or self._main_first_map_done:
            return
        self._main_first_map_done = True
        self.root.after_idle(self._keep_main_on_screen)

    def _keep_main_on_screen(self):
        work = self._main_work_area
        if work is None:
            return
        try:
            if self.root.state() != "normal":
                return
            fx, fy = self.root.winfo_x(), self.root.winfo_y()
            cx, cy = self.root.winfo_rootx(), self.root.winfo_rooty()
            w, h = self.root.winfo_width(), self.root.winfo_height()
        except tk.TclError:
            return
        side = max(cx - fx, 0)
        outer_w = w + 2 * side
        outer_h = h + max(cy - fy, 0) + side
        nx, ny = routing.clamp_window_position(fx, fy, outer_w, outer_h, work)
        if (nx, ny) != (fx, fy):
            try:
                self.root.geometry(f"+{nx}+{ny}")
            except tk.TclError:
                pass

    def _save_if_window_sizes_changed(self):
        """サイズだけが変わったときの保存。config.json が読めなかった起動では書かない
        （壊れた設定をサイズ保存のついでに既定値で上書きする経路を増やさない）。"""
        if self._config_load_failed:
            return
        if routing.sanitize_window_sizes(self.window_sizes) != self._saved_window_sizes:
            self._save_config()

    # -----------------------------------------------------------------------
    # 処理済み messageId（二重印刷防止・永続化）
    # -----------------------------------------------------------------------
    def _load_processed_ids(self) -> list:
        path = os.path.join(self.app_dir, PROCESSED_FILE)
        try:
            with open(path, "r", encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, list):
                return [x for x in data if isinstance(x, str)]
        except Exception:
            pass
        return []

    def _mark_processed(self, message_id: str):
        with self._processed_lock:
            self._processed_ids = relay_client.add_processed(
                self._processed_ids, message_id)
            try:
                path = os.path.join(self.app_dir, PROCESSED_FILE)
                with open(path, "w", encoding="utf-8") as f:
                    json.dump(self._processed_ids, f, ensure_ascii=False)
            except Exception:
                pass  # 永続化失敗してもメモリ上のdedupは機能する

    def _is_processed(self, message_id: str) -> bool:
        with self._processed_lock:
            return relay_client.is_processed(self._processed_ids, message_id)

    # -----------------------------------------------------------------------
    # 返信クールダウン履歴（v1.3.1）
    # -----------------------------------------------------------------------
    def _get_cooldown_minutes(self) -> int:
        try:
            return routing.normalize_cooldown_minutes(self.var_cooldown_min.get())
        except Exception:
            return routing.REPLY_COOLDOWN_DEFAULT_MIN

    def _load_reply_history(self) -> dict:
        path = os.path.join(self.app_dir, REPLY_HISTORY_FILE)
        try:
            with open(path, "r", encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, dict):
                return {k: v for k, v in data.items()
                        if isinstance(k, str) and isinstance(v, str)}
        except Exception:
            pass
        return {}

    def _get_last_reply_at(self, user_id: str):
        with self._reply_history_lock:
            return self._reply_history.get(user_id)

    def _record_reply_sent(self, user_id: str):
        """返信（Reply/Push）の送信成功時のみ呼ぶ。失敗時は更新しない（CD8）。"""
        if not user_id:
            return
        with self._reply_history_lock:
            self._reply_history = routing.update_reply_history(
                self._reply_history, user_id,
                datetime.now().isoformat(timespec="seconds"))
            try:
                path = os.path.join(self.app_dir, REPLY_HISTORY_FILE)
                with open(path, "w", encoding="utf-8") as f:
                    json.dump(self._reply_history, f, ensure_ascii=False, indent=1)
            except Exception:
                pass  # 永続化失敗してもメモリ上のクールダウンは機能する

    # -----------------------------------------------------------------------
    # 保存ファイルの1日後自動削除（v1.3.2）
    # -----------------------------------------------------------------------
    def _load_saved_files(self) -> dict:
        path = os.path.join(self.app_dir, SAVED_FILES_FILE)
        try:
            with open(path, "r", encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, dict):
                return {k: v for k, v in data.items()
                        if isinstance(k, str) and isinstance(v, dict)}
        except Exception:
            pass
        return {}

    def _save_saved_files_locked(self):
        """_saved_files_lock 保持中に呼ぶこと。"""
        try:
            path = os.path.join(self.app_dir, SAVED_FILES_FILE)
            with open(path, "w", encoding="utf-8") as f:
                json.dump(self._saved_files, f, ensure_ascii=False, indent=1)
        except Exception:
            pass

    def _record_saved_file(self, saved_path: str, user_id: str):
        """登録アカウントの保存分を記録（チェック状態に関わらず全登録分を記録。
        後から自動削除ONにした場合も過去分に効くようにするため）。"""
        import time as _time
        with self._saved_files_lock:
            self._saved_files = routing.add_saved_file(
                self._saved_files, saved_path, user_id, _time.time())
            self._save_saved_files_locked()

    def _auto_delete_tick(self):
        """起動10秒後+1時間毎の自動削除チェック（実削除はワーカーへ）。"""
        self.root.after(AUTO_DELETE_CHECK_INTERVAL_MS, self._auto_delete_tick)
        try:
            if self._auto_delete_running:
                return
            with self._saved_files_lock:
                if not self._saved_files:
                    return
            self._auto_delete_running = True
            threading.Thread(target=self._auto_delete_worker, daemon=True).start()
        except Exception as e:
            self._log(f"自動削除チェックエラー（次回再試行）: {e}")

    def _auto_delete_worker(self):
        import time as _time
        try:
            with self._saved_files_lock:
                snapshot = dict(self._saved_files)

            to_delete, to_forget = routing.select_files_to_delete(
                snapshot, list(self.accounts), _time.time())

            removed_paths = list(to_forget)
            for path, _uid in to_delete:
                try:
                    if os.path.isfile(path):
                        # 安全設計: フルパス完全一致のファイルのみ。フォルダは削除しない
                        os.remove(path)
                        self._log_safe(f"自動削除: {os.path.basename(path)}（保存から1日経過）")
                        removed_paths.append(path)
                    else:
                        # 既に存在しない → 記録だけ掃除
                        removed_paths.append(path)
                except Exception as e:
                    # 失敗 → ファイル・記録とも保持して次回再試行
                    self._log_safe(f"自動削除失敗（次回再試行）: {path} ({e})")

            # 手動削除等で既に存在しないファイルの記録も掃除。
            # isfile 判定はロック外で実施（切断NAS等でブロックしても
            # 保存記録待ちのパイプラインを止めない）。記録の除去だけロック内
            stale = []
            for p in snapshot:
                if any(os.path.normcase(p) == os.path.normcase(r)
                       for r in removed_paths):
                    continue  # 既に除去予定
                try:
                    if not os.path.isfile(p):
                        stale.append(p)
                except Exception:
                    pass

            with self._saved_files_lock:
                sf = routing.remove_saved_entries(self._saved_files, removed_paths)
                if stale:
                    sf = routing.remove_saved_entries(sf, stale)
                self._saved_files = sf
                self._save_saved_files_locked()
        except Exception as e:
            self._log_safe(f"自動削除処理エラー（次回再試行）: {e}")
        finally:
            self._auto_delete_running = False

    # -----------------------------------------------------------------------
    # 複数枚画像→1つのPDF統合（v1.4.0）
    # 画像は現行どおり受信毎に即保存・即印刷。最後の受信からN秒でグループを
    # 確定し、2枚以上ならPDFへ統合 → 成功時のみ元画像を削除する。
    # グループ状態はメモリ内のみ（再起動で消えても画像は保存済み）。
    # -----------------------------------------------------------------------
    def _get_merge_wait_seconds(self) -> int:
        try:
            return routing.normalize_merge_wait_seconds(self.var_merge_wait.get())
        except Exception:
            return routing.MERGE_WAIT_DEFAULT_SEC

    def _register_merge_image(self, user_id: str, saved_path: str,
                              event_ts_ms=None):
        """保存済み画像をまとめ窓グループへ登録（新着毎にタイマーリセット）。

        - .jpg/.jpeg/.png 以外（.gif/.webp等）は登録しない（PDF化で残フレームが
          失われるため現行どおり画像のまま残す）
        - バックログ分割: 直前画像とのイベント送信時刻差がまとめ待ち秒数を
          超える場合（PC停止明けの一括処理等）、既存グループを即確定してから
          新グループを開始する（数日離れた別処方箋の混合防止）
        - いかなる失敗でも例外を外へ出さない（画像は保存済み。統合は付加機能で
          あり、受信パイプラインを止めない）
        """
        try:
            if not self.var_merge_pdf.get():
                return
            if not routing.is_mergeable_image(saved_path):
                return  # 対象外形式 → 現行どおり画像のまま（グループにも入れない）
            import time as _time
            split = None
            with self._merge_lock:
                self._merge_groups, split = routing.split_backlog_group(
                    self._merge_groups, user_id, event_ts_ms,
                    self._get_merge_wait_seconds())
                self._merge_groups = routing.add_to_merge_group(
                    self._merge_groups, user_id, saved_path, _time.time(),
                    event_ts_ms=event_ts_ms)
            if split:
                # 別回の送信と判定した前グループを即確定（窓を待たない）
                threading.Thread(
                    target=self._merge_finalize_worker,
                    args=([(routing.normalize_user_id(user_id), split)],),
                    daemon=True).start()
        except Exception as e:
            self._log_safe(f"PDFまとめ登録エラー（画像は保存済みのまま）: {e}")

    def _merge_check_tick(self):
        """5秒毎のまとめ窓確定チェック（メインスレッド。実統合はワーカーへ）。

        次周期の予約を先頭で行い、以降で何が起きてもタイマー連鎖が
        途切れないようにする（v1.3.2 耐性総点検と同方式）。
        """
        self.root.after(MERGE_CHECK_INTERVAL_MS, self._merge_check_tick)
        try:
            if not self.var_merge_pdf.get():
                # OFFに切り替えられた → 未確定グループは統合せず破棄
                # （画像は保存済みのまま = 完全に現行挙動へ復帰）
                with self._merge_lock:
                    self._merge_groups = {}
                return
            import time as _time
            wait = self._get_merge_wait_seconds()
            with self._merge_lock:
                due, keep = routing.select_groups_to_finalize(
                    self._merge_groups, _time.time(), wait)
                # 確定分をロック内で原子的に取り出す → 以後の新着は新グループ
                # （確定処理中のレースでも取りこぼし・二重統合なし）
                self._merge_groups = keep
            if due:
                threading.Thread(target=self._merge_finalize_worker,
                                 args=(due,), daemon=True).start()
        except Exception as e:
            self._log(f"PDFまとめチェックエラー（次回再試行）: {e}")

    def _merge_finalize_worker(self, due):
        """確定グループ群を順に統合（ワーカースレッド）。"""
        for user_id, group in due:
            try:
                self._finalize_merge_group(user_id, group)
            except Exception as e:
                # 想定外でも元画像は保存済みのまま残る（無言死禁止）
                self._log_safe(f"PDF統合エラー（元画像はそのまま残ります）: {e}")

    def _finalize_merge_group(self, user_id: str, group: dict):
        """1グループを統合: 2枚以上→PDF生成→成功時のみ元画像削除→記録付け替え。

        1枚のみ（または既にファイルが無い）場合は何もしない = 現行どおり画像のまま。
        """
        raw_paths = group.get("paths", []) if isinstance(group, dict) else []
        paths = [p for p in raw_paths if isinstance(p, str) and os.path.isfile(p)]
        if len(paths) < 2:
            return

        pdf_name = routing.build_pdf_filename(paths[0], len(paths))
        out_path = os.path.join(os.path.dirname(paths[0]), pdf_name)
        try:
            actual = pdf_merge.merge_images_to_pdf(paths, out_path)
        except pdf_merge.PdfMergeError as e:
            self._log_safe(f"PDF統合失敗（元画像はそのまま残ります）: {e}")
            return

        # 元画像削除前ガード: 生成PDFの実在+サイズ>0 を確認してから削除に進む
        # （PDFが確認できない状態で元画像を消す経路を残さない）
        try:
            pdf_ok = os.path.isfile(actual) and os.path.getsize(actual) > 0
        except Exception:
            pdf_ok = False
        if not pdf_ok:
            self._log_safe(f"PDF統合の生成確認に失敗（元画像はそのまま残ります）: {actual}")
            return

        # 統合成功 → 元画像を削除（失敗した分は残置してログ = 無言で消さない/残さない）
        deleted = []
        for p in paths:
            try:
                os.remove(p)
                deleted.append(p)
            except Exception as e:
                self._log_safe(f"PDF統合後の元画像削除に失敗（画像はそのまま残ります）: "
                               f"{os.path.basename(p)} ({e})")

        # saved_files.json の付け替え（v1.3.2 自動削除との整合）:
        # 実際に削除できた元画像の記録のみ除去し、PDFを新規登録（保存時刻=生成時刻）。
        # 削除に失敗して残った画像の記録は保持（自動削除デーモンが後で掃除できる）
        try:
            import time as _time
            registered = routing.find_account(self.accounts, user_id) is not None
            with self._saved_files_lock:
                sf = routing.remove_saved_entries(self._saved_files, deleted)
                if registered:
                    sf = routing.add_saved_file(sf, actual, user_id, _time.time())
                self._saved_files = sf
                self._save_saved_files_locked()
        except Exception as e:
            self._log_safe(f"PDF統合の保存記録更新エラー（PDF・画像は影響なし）: {e}")

        self._log_safe(f"PDF統合完了: {os.path.basename(actual)}（全{len(paths)}枚を1つのPDFにまとめました）")

    def _flush_merge_groups_on_exit(self):
        """アプリ終了時に未確定グループを即時フラッシュ（待ち時間を待たず確定）。

        フラッシュ失敗でも終了はブロックしない（画像は保存済みなので損失なし）。
        """
        with self._merge_lock:
            groups = self._merge_groups
            self._merge_groups = {}
        if not groups:
            return
        try:
            if not self.var_merge_pdf.get():
                return  # OFF なら統合せず破棄（現行挙動）
        except Exception:
            return
        for user_id, group in groups.items():
            try:
                self._finalize_merge_group(user_id, group)
            except Exception:
                pass  # 終了を止めない（画像は保存済み）

    # -----------------------------------------------------------------------
    # 保留返信キュー（営業時間外の返信繰り延べ / v1.2.0）
    # -----------------------------------------------------------------------
    def _load_pending_replies(self) -> list:
        path = os.path.join(self.app_dir, PENDING_FILE)
        try:
            with open(path, "r", encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, list):
                return [p for p in data if isinstance(p, dict)]
        except Exception:
            pass
        return []

    def _save_pending_replies_locked(self):
        """_pending_lock 保持中に呼ぶこと。"""
        try:
            path = os.path.join(self.app_dir, PENDING_FILE)
            with open(path, "w", encoding="utf-8") as f:
                json.dump(self._pending_replies, f, ensure_ascii=False, indent=1)
        except Exception:
            pass  # 永続化失敗してもメモリ上のキューは機能する

    def _queue_pending_reply(self, user_id: str, message: str):
        """保留返信キューへ追加（同一 userId+本文 は1通に集約）。"""
        if not user_id or not (message or "").strip():
            return
        with self._pending_lock:
            before = len(self._pending_replies)
            self._pending_replies = routing.add_pending_reply(
                self._pending_replies, user_id, message,
                datetime.now().isoformat(timespec="seconds"))
            added = len(self._pending_replies) > before
            self._save_pending_replies_locked()
        if added:
            self._log_safe(f"返信を保留キューに追加しました（{user_id[:8]}...）")
        else:
            self._log_safe("同一内容の保留返信があるため集約しました（送信は1通のみ）")

    def _pending_flush_tick(self):
        """1分毎の保留返信フラッシュ（メインスレッド。実送信はワーカーへ）。

        次周期の予約を先頭で行い、以降で何が起きてもタイマー連鎖が
        途切れないようにする（v1.3.2 耐性総点検）。
        """
        self.root.after(PENDING_FLUSH_INTERVAL_MS, self._pending_flush_tick)
        try:
            if self._flush_running:
                return
            token = self.var_token.get().strip()
            if not token:
                return
            with self._pending_lock:
                if not self._pending_replies:
                    return
            self._flush_running = True
            threading.Thread(target=self._flush_pending_worker,
                             args=(token,), daemon=True).start()
        except Exception as e:
            self._log(f"保留返信チェックエラー（次回再試行）: {e}")

    def _flush_pending_worker(self, token: str):
        try:
            with self._pending_lock:
                snapshot = list(self._pending_replies)

            to_send, to_discard, keep = routing.select_pending_to_send(
                snapshot, datetime.now(), self.business_hours,
                respond_on_holidays=self.var_holiday_respond.get())

            for p in to_discard:
                uid = str(p.get("user_id", ""))[:8]
                self._log_safe(f"保留返信を破棄しました（7日超過または不正）: {uid}...")

            failed = []
            sent = 0
            for p in to_send:
                if self._send_push(token, p.get("user_id", ""), p.get("message", "")):
                    sent += 1
                    # Push 成功もクールダウン対象（直後の営業時間内受信に連続返信しない → CD7）
                    self._record_reply_sent(p.get("user_id", ""))
                else:
                    failed.append(p)  # 次回フラッシュでリトライ
            if sent:
                self._log_safe(f"保留していた返信を {sent}件 送信しました（Push）")

            with self._pending_lock:
                # フラッシュ中に新規追加された分を失わないようマージ
                snapshot_keys = {(p.get("user_id"), p.get("message")) for p in snapshot}
                new_items = [p for p in self._pending_replies
                             if (p.get("user_id"), p.get("message")) not in snapshot_keys]
                self._pending_replies = keep + failed + new_items
                self._save_pending_replies_locked()
        except Exception as e:
            self._log_safe(f"保留返信フラッシュエラー: {e}")
        finally:
            self._flush_running = False

    def _send_push(self, token: str, user_id: str, text: str) -> bool:
        """Push API でテキストを送信。成功 True / 失敗 False（ログのみ）。

        注意: Push は無料プラン月200通枠を消費（Reply は無制限）。
        """
        if not token or not user_id or not (text or "").strip():
            return False
        url = f"{LINE_API_BASE}/v2/bot/message/push"
        payload = json.dumps({
            "to": user_id,
            "messages": [{"type": "text", "text": text}]
        }).encode()
        req = urllib.request.Request(url, data=payload, headers={
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json"
        })
        try:
            with urllib.request.urlopen(req, timeout=15, context=_ssl_ctx):
                pass
            return True
        except urllib.error.HTTPError as e:
            body = e.read().decode(errors="replace")
            self._log_safe(f"保留返信のPush送信エラー ({e.code}): {body[:120]}")
            return False
        except Exception as e:
            self._log_safe(f"保留返信のPush送信エラー: {e}")
            return False

    # -----------------------------------------------------------------------
    # Webhookサーバー
    # -----------------------------------------------------------------------
    def _start_server(self, auto: bool = False):
        """受信開始。auto=True（起動時自動開始）はダイアログを出さずログのみ。"""
        secret = self.var_secret.get().strip()
        token = self.var_token.get().strip()
        if not secret or not token:
            if auto:
                self._log("受信開始不可: Channel Secret / Access Token が未設定です")
            else:
                messagebox.showwarning("警告", "Channel Secret と Channel Access Token を入力してください。")
            return

        if not self.var_default_folder.get().strip():
            # 保存先未設定でも起動は許可（最終フォールバックあり）。
            if auto:
                self._log(f"注意: 未登録者用保存先が未設定のため、画像はアプリフォルダ内 "
                          f"'{FALLBACK_SAVE_DIRNAME}' に保存されます")
            elif not messagebox.askyesno(
                    "確認",
                    "未登録者用の保存先フォルダが未設定です。\n"
                    f"この場合、画像はアプリフォルダ内の '{FALLBACK_SAVE_DIRNAME}' に保存されます。\n"
                    "このまま起動しますか？"):
                return

        self._save_config()

        if self.var_print_enabled.get():
            pname = self.var_printer.get().strip() or "(OSデフォルト)"
            print_note = f"自動印刷: ON / プリンター: {pname}"
        else:
            print_note = "自動印刷: OFF（保存・返信のみ実施）"

        # ---- 中継サーバー方式（v1.3.0 で一本化・ngrok廃止）----
        relay_url = self._relay_url.rstrip("/")
        webhook_url = relay_url + "/webhook"
        self.var_webhook_url.set(webhook_url)

        self.btn_server_start.configure(state="disabled")
        self.btn_server_stop.configure(state="normal")
        self.var_server_status.set("受信中")
        self.var_status.set("受信中")
        self._log("受信を開始しました（3秒間隔で確認）")
        self._log(print_note)

        self._relay_fail_counts = {}
        self._poll_stop = threading.Event()

        # LINE Webhook URL の自動設定（v1.3.2: 起動直後のネットワーク未接続に
        # 備え、バックオフ付きで成功まで再試行するワーカーへ変更）
        threading.Thread(
            target=self._webhook_register_worker,
            args=(token, webhook_url, self._poll_stop), daemon=True).start()

        # ポーリング開始
        self._poll_thread = threading.Thread(
            target=self._poll_worker,
            args=(relay_url, secret, self._poll_stop),
            kwargs={"token": token}, daemon=True)
        self._poll_thread.start()

        self._receiving = True
        self._update_tray_icon()

    def _webhook_register_worker(self, token: str, webhook_url: str,
                                 stop_event: threading.Event):
        """Webhook URL 自動登録をバックオフ付きで成功まで再試行（v1.3.2）。

        10→30→60→120→300秒（以後最大5分間隔）。受信停止で中断。
        ネットワーク未接続（getaddrinfo failed 等）は穏当なログのみ。
        4xx（トークン不正等）は再試行しても直らないためエラーログして終了。
        """
        attempt = 0
        while not stop_event.is_set():
            result = self._set_line_webhook_url(token, webhook_url)
            if result != "retry":
                return  # "ok"（成功）または "fatal"（再試行無意味）
            if attempt == 0:
                self._log_safe("ネットワーク接続を待っています…（接続後にLINE連携を自動設定します）")
            delay = relay_client.backoff_seconds(attempt)
            attempt += 1
            stop_event.wait(delay)

    def _set_line_webhook_url(self, token: str, webhook_url: str) -> str:
        """LINE Messaging API の Webhook URL を設定。

        Returns: "ok"=成功 / "fatal"=4xx等で再試行しても直らない / "retry"=一時エラー
        """
        url = f"{LINE_API_BASE}/v2/bot/channel/webhook/endpoint"
        payload = json.dumps({"endpoint": webhook_url}).encode()
        req = urllib.request.Request(url, data=payload, method="PUT", headers={
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
        })
        try:
            with urllib.request.urlopen(req, timeout=15, context=_ssl_ctx):
                pass
            self._log_safe(f"LINE Webhook URL 自動設定完了: {webhook_url}")
            return "ok"
        except urllib.error.HTTPError as e:
            if e.code in (408, 429) or e.code >= 500:
                # レート制限・タイムアウト・サーバー側エラーは一時的 → 再試行
                return "retry"
            body = e.read().decode(errors="replace")
            self._log_safe(f"LINE Webhook URL設定エラー ({e.code}): {body[:120]}\n"
                           "（Channel Access Token を確認してください）")
            return "fatal"
        except Exception:
            # ネットワーク未接続等 → ワーカー側がバックオフ再試行（生エラーは出さない）
            return "retry"

    def _stop_server(self):
        was_receiving = self._receiving
        # 中継ポーリング停止
        if self._poll_stop is not None:
            self._poll_stop.set()
            self._poll_stop = None
            self._poll_thread = None

        self.btn_server_start.configure(state="normal")
        self.btn_server_stop.configure(state="disabled")
        self.var_server_status.set("停止中")
        self.var_status.set("受信停止中")
        self._receiving = False
        self._update_tray_icon()
        if was_receiving:
            self._log("受信を停止しました")
        self._save_config()

    # -----------------------------------------------------------------------
    # 中継サーバー ポーリング
    # -----------------------------------------------------------------------
    # 認証失敗が続いている間の確認間隔（中継の無料枠を守る。登録直後の猶予中は通常間隔）
    AUTH_FAIL_POLL_SEC = 30

    def _register_relay_channel(self, relay_url: str, secret: str, token: str,
                                recovery, now: float, stop_event=None) -> bool:
        """中継サーバーへこのLINEアカウントを自動登録（v1.6.1）。成功なら True（すぐ再ポーリング）。

        ログの抑制: 一時失敗は1回目と以後5回毎、恒久的な拒否は毎回（30分に1回まで）。
        Secret / Token はログに出さない。
        /register は最大45秒かかり、その間に受信停止（→再起動）され得る。戻った時点で
        stop_event が立っていたら、結果に関係なくログも記録もせず False を返す
        （旧スレッドのログが新しい受信のログと混ざらないように）。
        """
        def _stopped():
            return stop_event is not None and stop_event.is_set()

        try:
            res = relay_client.register_channel(relay_url, secret, token, ssl_ctx=_ssl_ctx)
        except relay_client.RelayRegisterError as e:
            if _stopped():
                return False
            recovery.record(e.reason, now)
            msg = {
                "token_invalid": "中継サーバーへの登録に失敗しました: Channel Access Token が"
                                 "LINEに拒否されました。LINE Developers の値を貼り直して「起動」し直してください。",
                "secret_mismatch": "中継サーバーへの登録に失敗しました: Channel Secret がこのLINE"
                                   "アカウント（Channel Access Token のアカウント）のものと一致しません。"
                                   "LINE Developers の「チャネル基本設定」の値を貼り直して「起動」し直してください。",
                "bad_format": "中継サーバーへの登録に失敗しました: Channel Secret / Channel Access Token "
                              "の形式が正しくありません（前後の空白や貼り間違いを確認してください）。",
                "registry_full": "中継サーバーの登録数が上限に達しています。管理者へ連絡してください。",
                "unsupported": "中継サーバーが複数アカウントの自動登録に未対応です"
                               "（中継サーバーの更新が必要です。管理者へ連絡してください）。",
            }.get(e.reason, "中継サーバーへの登録に失敗しました。管理者へ連絡してください。")
            self._log_safe(msg)
            return False
        except Exception:
            if _stopped():
                return False
            recovery.record("transient", now)
            n = recovery.transient_count
            if n == 1 or n % 5 == 0:
                self._log_safe("中継サーバーへのアカウント登録を完了できませんでした"
                               "（通信またはLINE側の一時的な問題。自動で再試行します）。")
            return False
        if _stopped():
            return False
        if res.get("legacy"):
            # 共通設定のチャネルなのに poll が 401 → 通常起きない（設定の食い違い）
            recovery.record("legacy", now)
            self._log_safe("中継サーバーの認証に失敗しました（共通設定のアカウント）。管理者へ連絡してください。")
            return False
        recovery.record("ok", now)
        self._log_safe("中継サーバーにこのLINEアカウントを登録しました（受信を開始します）。")
        return True

    def _poll_worker(self, relay_url: str, secret: str, stop_event: threading.Event,
                     token: str = ""):
        """中継サーバーをポーリング → 各イベントを処理 → 処理完了後にACK。

        間隔は営業時間連動（v1.3.3）: 営業時間内=3秒 / 時間外・祝日休業=60秒。
        毎周期で再計算するため、営業開始後の最初の周期から3秒間隔に自動復帰する
        （中継Durable Objectの稼働時間を無料枠内に抑えるため）。
        連続エラーは初回 + 20回毎のみログ（Cloud Printer の 10060 対策と同様の抑制）。

        v1.6.1: 認証失敗（401/503）は、このLINEアカウントが中継サーバーに未登録のことが多い
        （中継は複数アカウント対応・自己登録方式）。token があれば自動で /register し、
        成功したらすぐ再ポーリングする。判断は relay_client.AuthRecovery（連打しない）。
        """
        err_streak = 0
        last_interval = routing.POLL_INTERVAL_OPEN_SEC
        recovery = relay_client.AuthRecovery()
        while not stop_event.is_set():
            auth_failing = False
            try:
                data = relay_client.poll_events(
                    relay_url, secret, timeout=10, ssl_ctx=_ssl_ctx)
                if err_streak >= 1:
                    self._log_safe("中継サーバーへの接続が回復しました。")
                err_streak = 0
                recovery.on_poll_ok()

                events = relay_client.parse_poll_response(data)
                if events:
                    results = []
                    for key, event in events:
                        if stop_event.is_set():
                            break
                        try:
                            status = self._dispatch_event(event)
                        except Exception as e:
                            self._log_safe(f"処理エラー: {e}")
                            status = "retry"
                        results.append((key, status))

                    ack_keys, self._relay_fail_counts = relay_client.select_ack_keys(
                        results, self._relay_fail_counts)
                    given_up = [k for k, s in results
                                if s == "retry" and k in ack_keys]
                    for k in given_up:
                        self._log_safe(f"イベントの処理を{relay_client.MAX_FAILS}回失敗したため諦めます: {k}")
                    if ack_keys:
                        try:
                            relay_client.ack_events(
                                relay_url, secret, ack_keys,
                                timeout=10, ssl_ctx=_ssl_ctx)
                        except Exception as e:
                            # ACK失敗 → 次回再取得されるが処理済みdedupで二重印刷はしない
                            self._log_safe(f"処理済み通知(ACK)に失敗（次回再試行）: {e}")
            except (relay_client.RelayAuthError, relay_client.RelayUnavailableError) as e:
                now = time.monotonic()
                if token and recovery.should_register(now):
                    if stop_event.is_set():
                        break
                    registered = self._register_relay_channel(
                        relay_url, secret, token, recovery, now, stop_event=stop_event)
                    if stop_event.is_set():
                        break      # 登録待ちの間に停止された → 何もせず抜ける
                    if registered:
                        err_streak = 0
                        continue   # 登録できた → 待たずに再ポーリング
                    auth_failing = True
                elif recovery.in_grace(now):
                    pass   # 登録直後: 中継側キャッシュの追随待ち（最大10秒程度）。静かに再試行
                else:
                    auth_failing = True
                    err_streak += 1
                    if err_streak == 1 or err_streak % 20 == 0:
                        if isinstance(e, relay_client.RelayUnavailableError) and not token:
                            self._log_safe("中継サーバーの初期設定が未完了です（管理者へ連絡してください）。")
                        elif recovery.last_result in ("ok", "legacy"):
                            self._log_safe("中継サーバーの認証に失敗しています（登録は済んでいます）。"
                                           "Channel Secret が最新か確認してください。")
                        elif recovery.last_result is None:
                            self._log_safe("中継サーバーの認証に失敗しました。"
                                           "Channel Access Token を入力して「起動」し直してください。")
                        # 登録失敗中は _register_relay_channel が理由を案内済み（重ねて出さない）
            except Exception as e:
                err_streak += 1
                if err_streak == 1 or err_streak % 20 == 0:
                    self._log_safe(f"中継サーバー接続エラー（{err_streak}回目）: {e}")
            # 営業時間連動の間隔再計算（v1.3.3）。判定失敗時も安全側(3秒)
            try:
                interval = routing.poll_interval_seconds(
                    datetime.now(), self.business_hours,
                    respond_on_holidays=self.var_holiday_respond.get())
            except Exception:
                interval = routing.POLL_INTERVAL_OPEN_SEC
            if interval != last_interval:
                if interval >= routing.POLL_INTERVAL_CLOSED_SEC:
                    self._log_safe(f"営業時間外のため受信確認を{interval}秒間隔にしました"
                                   "（受信は最大1分程度遅れます）")
                else:
                    self._log_safe(f"営業時間になったため受信確認を{interval}秒間隔に戻しました")
                last_interval = interval
            if auth_failing:
                # 認証が通らない間は間隔を空ける（イベントは中継に残るので消えない）
                stop_event.wait(max(interval, self.AUTH_FAIL_POLL_SEC))
            else:
                stop_event.wait(interval)
        self._log_safe("中継ポーリングを停止しました。")

    # -----------------------------------------------------------------------
    # イベント処理（中継ポーリング経由。署名検証は中継サーバー側で実施済み）
    # -----------------------------------------------------------------------
    def _dispatch_event(self, event) -> str:
        """1イベントを処理する。

        Returns:
            "done" : 画像パイプライン完了（印刷/返信の個別失敗は含む）
            "skip" : 処理対象外（非画像・処理済みdedup等）
            "retry": 一時失敗（画像DL/保存失敗）→ 中継モードではACKせず再試行
        """
        ok, reason = routing.classify_event(event)
        if not ok:
            # 画像以外は保存・印刷・返信を一切発火させない。
            # ただし text 等の message イベントと follow（友だち追加）は
            # 受信履歴への記録のみ行う（登録ダイアログのUXと整合）。
            etype = event.get("type") if isinstance(event, dict) else ""
            if routing.should_record_sender(event):
                try:
                    _, uid, _ = routing.extract_event_fields(event)
                    name = self._get_display_name(uid)
                    self._record_sender(uid, name)
                    if etype == "follow":
                        self._log_safe(
                            f"友だち追加: {name or uid[:8]} を受信履歴に記録しました")
                except Exception as e:
                    self._log_safe(f"受信履歴記録エラー: {e}")
            if etype == "unfollow":
                # 記録からは削除しない（ログのみ）
                _, uid, _ = routing.extract_event_fields(event)
                self._log_safe(f"友だち解除を受信: {uid[:8]}...（受信履歴は保持）")
            if etype == "message":
                # 自動既読（v1.3.2）: text/sticker 等の非画像 message にも既読を付ける
                # （redelivery は余剰API呼び出し防止のため除外）
                dc = event.get("deliveryContext")
                if not (isinstance(dc, dict) and dc.get("isRedelivery")):
                    self._mark_as_read(routing.extract_mark_as_read_token(event))
                self._log_safe(f"スキップ: {reason}")
            return "skip"

        msg_id, _, _ = routing.extract_event_fields(event)
        if self._is_processed(msg_id):
            # at-least-once 配送での再配達・ACK失敗後の再取得 → 二重印刷防止
            self._log_safe(f"処理済みのためスキップ (msg: {msg_id})")
            return "skip"

        # 自動既読（v1.3.2）: dedup 判定後に実行（処理済み再取得・再配達での
        # 余剰API呼び出し防止）。失敗してもパイプラインに影響させない
        self._mark_as_read(routing.extract_mark_as_read_token(event))

        completed = self._process_image_event(event)
        if not completed:
            return "retry"
        self._mark_processed(msg_id)
        return "done"

    def _process_image_event(self, event: dict) -> bool:
        """1画像の処理フロー（v1.3.0 順序変更）:
        受信（DL）→ カラー印刷（一時ファイルから・部数指定）→
        保存先フォルダへ保存 → 定型文返信（設定時のみ）。
        **印刷に失敗しても保存は必ず実行**（画像消失防止が最優先）。
        印刷失敗・返信失敗は個別にログし、他工程を止めない。

        Returns:
            True  = パイプライン完了（印刷/返信の個別失敗は完了扱い）
            False = 一時失敗（画像DL失敗・未印刷での保存失敗）→ 再試行対象
        """
        msg_id, user_id, reply_token = routing.extract_event_fields(event)

        # --- 表示名取得（失敗時は userId 先頭8文字） ---
        display_name = self._get_display_name(user_id)
        if not display_name:
            display_name = user_id[:8] if user_id else "不明"

        # --- 受信履歴に自動記録 ---
        self._record_sender(user_id, display_name)

        # --- 振り分け決定（純粋関数） ---
        decision = routing.resolve_routing(
            user_id,
            list(self.accounts),
            default_save_folder=self.var_default_folder.get(),
            default_copies=self._get_default_copies(),
            default_reply_message=self._get_default_reply(),
            default_printer_name=self.var_printer.get(),
        )
        plan = routing.plan_pipeline(
            decision,
            print_enabled=self.var_print_enabled.get(),
        )

        who = decision.account_name or display_name
        kind = "登録" if decision.is_registered else "未登録"
        self._log_safe(f"画像受信: {who} [{kind}] (msg: {msg_id})")

        # --- ダウンロード（失敗時のみ全工程中止 = 再試行対象）---
        image_data, ext = self._download_image(
            msg_id, event.get("timestamp") if isinstance(event, dict) else None)
        if image_data is None:
            return False

        ts = datetime.now().strftime("%Y%m%d_%H%M%S")
        filename = f"LINE_{_safe_filename(display_name)}_{ts}_{msg_id[:8]}{ext}"

        # --- カラー印刷（v1.3.0 フロー変更: 印刷 → 保存。一時ファイルから印刷）---
        printed_attempted = False
        tmp_path = None
        if plan.do_print:
            try:
                fd, tmp_path = tempfile.mkstemp(prefix="lineprint_", suffix=ext)
                with os.fdopen(fd, "wb") as f:
                    f.write(image_data)
            except Exception as e:
                tmp_path = None
                self._log_safe(f"一時ファイル作成失敗のため印刷をスキップ（保存は実行）: {e}")
            if tmp_path:
                printed_attempted = True
                # v1.5.0: 2台目プリンターが設定されていれば各プリンターに部数分ずつ印刷。
                # 同一実機の重複（1台目=OSデフォルト と 2台目=その実名 等）は1回に統合
                try:
                    os_default = printing.get_default_printer()
                except Exception:
                    os_default = ""
                targets = routing.build_print_targets(
                    plan.printer_name, plan.printer_name_2, os_default)
                total = len(targets)
                for idx, target in enumerate(targets, 1):
                    pname = target or "(OSデフォルト)"
                    seq = f" [{idx}/{total}]" if total > 1 else ""
                    try:
                        printing.print_image_color(tmp_path, target, plan.copies)
                        self._log_safe(f"印刷完了{seq}: {filename} × {plan.copies}部（カラー / {pname}）")
                    except printing.PrintError as e:
                        # 存在しないプリンター名（入替後）等もここに来る。他プリンター・保存・返信は継続
                        self._log_safe(f"印刷失敗{seq}（他の工程は継続）: {e}")
                    except Exception as e:
                        self._log_safe(f"印刷失敗{seq}（他の工程は継続）: {e}")
        elif self.var_print_enabled.get() and decision.is_registered and not decision.print_enabled:
            self._log_safe(f"印刷スキップ: {decision.account_name or decision.user_id[:8]} は印刷OFF設定"
                           "（保存・返信は通常どおり）")

        # --- 保存（印刷の成功/失敗に関わらず必ず実行。画像消失防止が最優先）---
        folder = plan.save_folder or os.path.join(self.app_dir, FALLBACK_SAVE_DIRNAME)
        saved_path = self._save_image(folder, filename, image_data)
        fallback_dir = os.path.join(self.app_dir, FALLBACK_SAVE_DIRNAME)
        if saved_path is None and os.path.normcase(folder) != os.path.normcase(fallback_dir):
            # 指定保存先に失敗 → 予備フォルダへ退避（画像消失防止）
            self._log_safe(f"保存先への保存に失敗 → 予備フォルダへ保存します: {fallback_dir}")
            saved_path = self._save_image(fallback_dir, filename, image_data)

        if saved_path is None:
            if printed_attempted and tmp_path and os.path.isfile(tmp_path):
                # 印刷は既に実行済み → 再試行すると二重印刷になるため完了扱い。
                # 画像は一時ファイルに保全してパスをログ案内（消失させない）
                self._log_safe(f"保存に失敗しました。画像を一時ファイルに保全しています: {tmp_path}")
                return True
            self._log_safe("保存失敗のため中止（次回再試行）")
            return False

        # 保存記録（v1.3.2 自動削除用。登録アカウント分のみ。未登録者は記録しない
        # = 削除対象外。チェックOFFでも記録し、後からONにした場合に過去分へ効かせる）
        if decision.is_registered:
            try:
                self._record_saved_file(saved_path, decision.user_id)
            except Exception as e:
                self._log_safe(f"保存記録エラー（自動削除の対象外になります）: {e}")

        # 一時ファイル後始末（保存成功時のみ）
        if tmp_path:
            try:
                os.remove(tmp_path)
            except Exception:
                pass

        # --- 複数枚画像→PDF統合のまとめ窓へ登録（v1.4.0）---
        # キーは userId のみ（同姓同名の別人を誤統合しない）。userId 欠落
        # （グループ発言等）は登録されず、単独画像のまま残る（安全側）。
        # イベント timestamp はバックログ分割判定（別回送信の混合防止）に使用
        self._register_merge_image(
            decision.user_id, saved_path,
            event.get("timestamp") if isinstance(event, dict) else None)

        # --- 定型文返信（営業時間・祝日による分岐）---
        # none  = 返信文が空（職員アカウント等）→ 返信もキュー投入もしない
        # reply = 営業時間内 + replyToken新鮮 → Reply APIで即時返信（無料）
        # queue = 営業時間外/祝日休業 or token失効 → 保留キュー → 営業時間内にPush送信
        cooldown_min = self._get_cooldown_minutes()
        action = routing.decide_reply_action(
            plan.reply_message,
            datetime.now(),
            event.get("timestamp") if isinstance(event, dict) else None,
            self.business_hours,
            respond_on_holidays=self.var_holiday_respond.get(),
            last_reply_at=self._get_last_reply_at(decision.user_id),
            cooldown_minutes=cooldown_min,
        )
        if action == "reply":
            if reply_token:
                if self._send_reply(reply_token, plan.reply_message):
                    # 送信成功時のみクールダウン開始（失敗時は次の受信で再送機会 → CD8）
                    self._record_reply_sent(decision.user_id)
            else:
                # replyToken 欠落（通常発生しない）→ Push経由で送る
                self._queue_pending_reply(decision.user_id, plan.reply_message)
        elif action == "queue":
            self._queue_pending_reply(decision.user_id, plan.reply_message)
            self._log_safe("営業時間外（または返信期限切れ）のため、返信は営業時間内にまとめて送信します")
        elif plan.reply_message is not None:
            # 返信文はあるのに none = クールダウンによる抑止（v1.3.1）
            self._log_safe(f"返信スキップ: {cooldown_min}分以内に返信済みの相手です（保存・印刷は実行済み）")

        return True

    def _get_default_copies(self) -> int:
        try:
            return max(1, int(self.var_default_copies.get()))
        except Exception:
            return 1

    def _get_default_reply(self) -> str:
        try:
            return self.txt_default_reply.get("1.0", "end-1c")
        except Exception:
            return self._default_reply_text or ""

    def _record_sender(self, user_id: str, display_name: str):
        """受信履歴（known_senders）へ自動記録し config へ保存。"""
        if not user_id:
            return
        ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        self.known_senders = routing.update_known_senders(
            self.known_senders, user_id, display_name, ts)
        self._save_config()

    def _get_display_name(self, user_id: str) -> str:
        """LINE Profile API で表示名を取得。失敗時は ""。"""
        token = self.var_token.get().strip()
        if not token or not user_id:
            return ""

        url = f"{LINE_API_BASE}/v2/bot/profile/{user_id}"
        req = urllib.request.Request(url, headers={
            "Authorization": f"Bearer {token}"
        })
        try:
            with urllib.request.urlopen(req, timeout=15, context=_ssl_ctx) as resp:
                data = json.loads(resp.read())
                return data.get("displayName", "") or ""
        except Exception:
            return ""

    @staticmethod
    def _format_event_age(event_ts_ms) -> str:
        """イベントtimestamp(ms)から「X日前」「X時間前」等の経過表現を返す。不明は ""。"""
        try:
            age_sec = datetime.now().timestamp() - float(event_ts_ms) / 1000.0
        except (TypeError, ValueError):
            return ""
        if age_sec < 0:
            return ""
        if age_sec >= 86400:
            return f"{int(age_sec // 86400)}日前"
        if age_sec >= 3600:
            return f"{int(age_sec // 3600)}時間前"
        return f"{int(age_sec // 60)}分前"

    def _download_image(self, message_id: str, event_ts_ms=None):
        """Content API から画像をダウンロード。(bytes, ext) / 失敗時 (None, None)。

        注意: LINE側の画像本体は「一定期間後に自動削除・期間は非保証」（公式）。
        長時間のPC停止後のバックログ処理では期限切れでDLできない場合がある。
        """
        token = self.var_token.get().strip()
        if not token:
            self._log_safe("Channel Access Tokenが未設定です。")
            return None, None

        url = f"{LINE_DATA_API_BASE}/v2/bot/message/{message_id}/content"
        req = urllib.request.Request(url, headers={
            "Authorization": f"Bearer {token}"
        })

        try:
            with urllib.request.urlopen(req, timeout=60, context=_ssl_ctx) as resp:
                image_data = resp.read()
                content_type = resp.headers.get("Content-Type", "image/jpeg")
        except urllib.error.HTTPError as e:
            if e.code in (400, 404, 410):
                age = self._format_event_age(event_ts_ms)
                age_note = f"（受信: {age}）" if age else ""
                self._log_safe(f"画像DLエラー ({e.code}): 画像の保存期限が切れている"
                               f"可能性があります{age_note}")
            else:
                self._log_safe(f"画像DLエラー ({e.code})")
            return None, None
        except Exception as e:
            self._log_safe(f"画像DLエラー: {e}")
            return None, None

        ext = ".jpg"
        if "png" in content_type:
            ext = ".png"
        elif "gif" in content_type:
            ext = ".gif"
        elif "webp" in content_type:
            ext = ".webp"
        return image_data, ext

    def _save_image(self, folder: str, filename: str, data: bytes):
        """画像を保存し、保存先フルパスを返す。失敗時 None。"""
        try:
            os.makedirs(folder, exist_ok=True)
        except Exception as e:
            self._log_safe(f"フォルダ作成失敗 ({folder}): {e}")
            return None

        path = os.path.join(folder, filename)
        try:
            with open(path, "wb") as f:
                f.write(data)
            self._log_safe(f"保存完了: {path}")
            return path
        except Exception as e:
            self._log_safe(f"保存エラー ({folder}): {e}")
            return None

    def _mark_as_read(self, mark_token: str):
        """受信メッセージに既読を付ける（v1.3.2）。

        LINE公式: POST /v2/bot/chat/markAsRead {"markAsReadToken": "..."}
        （トークンは webhook の message イベント由来。前提条件: LINE Official
        Account Manager の応答設定で「チャット」ON。OFFなら自動既読でAPI不要）

        いかなる失敗でも例外を外へ出さない（パイプラインに影響させない）。
        4xx はアカウント/設定がAPI非対応の可能性 → 一度だけ案内ログ。
        その他の失敗は初回+20回毎のみログ（抑制）。
        """
        try:
            if not mark_token or not self.var_auto_mark_read.get():
                return
            access_token = self.var_token.get().strip()
            if not access_token:
                return
            url = f"{LINE_API_BASE}/v2/bot/chat/markAsRead"
            payload = json.dumps({"markAsReadToken": mark_token}).encode()
            req = urllib.request.Request(url, data=payload, headers={
                "Authorization": f"Bearer {access_token}",
                "Content-Type": "application/json",
            })
            try:
                with urllib.request.urlopen(req, timeout=10, context=_ssl_ctx):
                    pass
                self._mark_read_err_streak = 0
            except urllib.error.HTTPError as e:
                if 400 <= e.code < 500:
                    if not self._mark_read_4xx_logged:
                        self._mark_read_4xx_logged = True
                        self._log_safe(
                            f"自動既読エラー ({e.code}): このアカウントでは自動既読を"
                            "利用できない可能性があります（チャット設定OFF等。以後この通知は省略）")
                else:
                    self._mark_read_err_streak += 1
                    if self._mark_read_err_streak == 1 or self._mark_read_err_streak % 20 == 0:
                        self._log_safe(f"自動既読エラー ({e.code})（受信処理は継続）")
            except Exception as e:
                self._mark_read_err_streak += 1
                if self._mark_read_err_streak == 1 or self._mark_read_err_streak % 20 == 0:
                    self._log_safe(f"自動既読エラー: {e}（受信処理は継続）")
        except Exception:
            pass  # 想定外でもポーリングスレッドを死なせない

    def _send_reply(self, reply_token: str, reply_text: str) -> bool:
        """Reply API 送信。成功 True（呼び出し側がクールダウン履歴を更新）。"""
        token = self.var_token.get().strip()
        if not token or not reply_text or not reply_text.strip():
            return False

        url = f"{LINE_API_BASE}/v2/bot/message/reply"
        payload = json.dumps({
            "replyToken": reply_token,
            "messages": [{"type": "text", "text": reply_text}]
        }).encode()

        req = urllib.request.Request(url, data=payload, headers={
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json"
        })

        try:
            with urllib.request.urlopen(req, timeout=15, context=_ssl_ctx) as resp:
                pass
            self._log_safe("返信送信完了")
            return True
        except urllib.error.HTTPError as e:
            body = e.read().decode(errors="replace")
            self._log_safe(f"返信エラー ({e.code}): {body}")
            return False
        except Exception as e:
            self._log_safe(f"返信エラー: {e}")
            return False

    # -----------------------------------------------------------------------
    # 更新システム（GitHub Releases パッチ自動更新）
    # -----------------------------------------------------------------------
    def _check_update_log(self):
        """前回更新の適用失敗（updater.bat の robocopy 失敗）を起動時に検知して案内。"""
        log_path = os.path.join(self.app_dir, "update_log.txt")
        try:
            if not os.path.isfile(log_path):
                return
            with open(log_path, "r", encoding="utf-8", errors="replace") as f:
                content = f.read()
            if "ROBOCOPY FAILED" in content:
                self._log("前回の更新の適用に失敗しました。もう一度「更新を確認」を実行してください。")
                # 再通知防止のため診断内容を保持したままリネーム
                failed_path = os.path.join(self.app_dir, "update_log_failed.txt")
                try:
                    if os.path.isfile(failed_path):
                        os.remove(failed_path)
                    os.replace(log_path, failed_path)
                except Exception:
                    pass
        except Exception:
            pass

    def _auto_check_update(self):
        """起動時の自動更新チェック（無言で実行。ログのみ。新版時のみダイアログ）"""
        repo = (self._github_repo or "").strip() or DEFAULT_REPO
        self._log("更新確認中...")
        threading.Thread(target=self._check_update_worker, args=(repo, True), daemon=True).start()

    def _manual_check_update(self):
        """「更新を確認」ボタン: 手動更新チェック（結果をダイアログ表示）"""
        repo = (self._github_repo or "").strip() or DEFAULT_REPO
        self.btn_check_update_manual.configure(state="disabled")
        self._log("更新を確認中...")
        threading.Thread(target=self._check_update_worker, args=(repo, False), daemon=True).start()

    def _check_update_worker(self, repo: str, auto: bool = False):
        try:
            url = f"https://api.github.com/repos/{repo}/releases/latest"
            req = urllib.request.Request(url, headers={"Accept": "application/vnd.github.v3+json"})
            with urllib.request.urlopen(req, timeout=15, context=_ssl_ctx) as resp:
                data = json.loads(resp.read().decode("utf-8"))

            tag = data.get("tag_name", "")
            remote_ver = tag.lstrip("v")

            zip_url = None
            for asset in data.get("assets", []):
                if asset["name"].endswith(".zip"):
                    zip_url = asset["browser_download_url"]
                    break

            self.root.after(0, self._on_update_checked, remote_ver, zip_url, auto)
        except Exception as e:
            self.root.after(0, self._on_update_error, str(e), auto)

    def _window_visible(self) -> bool:
        """メインウィンドウが可視状態か（withdrawn/iconic は不可視扱い）。"""
        try:
            return self.root.state() == "normal"
        except Exception:
            return False

    def _on_update_checked(self, remote_ver: str, zip_url, auto: bool = False):
        if not auto:
            self.btn_check_update_manual.configure(state="normal")

        if self._compare_versions(remote_ver, self._version) > 0:
            self._latest_version = remote_ver
            self._latest_zip_url = zip_url
            if zip_url:
                self._log(f"新しいバージョン v{remote_ver} が見つかりました。")
                # B1: auto起点かつウィンドウ不可視（--autostart/トレイ格納中）では
                # いかなるダイアログも出さない（不可視モーダルがTclループを塞ぎ、
                # 受信自動開始・トレイ操作・返信フラッシュが全停止する事故防止）。
                if auto and not self._window_visible():
                    self._log("「更新を確認」ボタンから適用できます（受信は継続中）。")
                else:
                    self._apply_update(auto=auto)
            else:
                self._log(f"新しいバージョン v{remote_ver} がありますが、更新ファイルが見つかりません。")
                if not auto:
                    messagebox.showinfo(
                        "更新確認",
                        f"新しいバージョン v{remote_ver} がありますが、\n更新ファイルが見つかりませんでした。")
        else:
            self._log("お使いのバージョンは最新です。")
            if not auto:
                messagebox.showinfo("更新確認", f"最新版です (v{self._version})")

    def _on_update_error(self, err: str, auto: bool = False):
        # v1.3.2: 起動時（auto）の失敗は5分後に1回だけ再試行（起動直後の
        # ネットワーク未接続対策）。エラー詳細の生ログは出さず穏当な文言に
        if auto and not self._update_retry_scheduled:
            self._update_retry_scheduled = True
            self._log("更新の確認に失敗しました。更新確認を後で再試行します。")
            try:
                self.root.after(5 * 60 * 1000, self._auto_check_update)
            except Exception:
                pass
            return
        self._log(f"更新確認エラー: {err}")
        if not auto:
            self.btn_check_update_manual.configure(state="normal")
        if auto or not self._window_visible():
            # B1: auto起点・不可視中はログのみ（ダイアログ禁止）
            return
        # UI文言に技術用語（サービス名等）は出さない
        messagebox.showerror(
            "更新確認",
            "更新の確認に失敗しました。\nネットワーク接続を確認してください。")

    @staticmethod
    def _compare_versions(a: str, b: str) -> int:
        def parts(v):
            try:
                return [int(x) for x in v.split(".")]
            except ValueError:
                return [0]
        pa, pb = parts(a), parts(b)
        for x, y in zip(pa, pb):
            if x != y:
                return x - y
        return len(pa) - len(pb)

    def _apply_update(self, auto: bool = False):
        if not self._latest_zip_url:
            return
        # B1: 不可視中（--autostart/トレイ格納）はダイアログを出さない（多重防御）
        if auto and not self._window_visible():
            self._log("更新はウィンドウ表示中に「更新を確認」から適用できます。")
            return
        if not messagebox.askyesno("更新確認", f"v{self._latest_version} に更新しますか？\nアプリが再起動されます。"):
            self._log("更新をスキップしました。")
            return
        self._apply_auto = auto
        self._log("更新をダウンロード中...")
        threading.Thread(target=self._apply_update_worker, daemon=True).start()

    def _apply_update_worker(self):
        try:
            tmp_dir = tempfile.mkdtemp(prefix="lineprint_update_")
            zip_path = os.path.join(tmp_dir, "update.zip")

            with urllib.request.urlopen(self._latest_zip_url, context=_ssl_ctx) as resp:
                with open(zip_path, "wb") as f:
                    f.write(resp.read())

            extract_dir = os.path.join(tmp_dir, "extracted")
            with zipfile.ZipFile(zip_path, "r") as zf:
                zf.extractall(extract_dir)

            items = os.listdir(extract_dir)
            if len(items) == 1 and os.path.isdir(os.path.join(extract_dir, items[0])):
                source_dir = os.path.join(extract_dir, items[0])
            else:
                source_dir = extract_dir

            # ユーザー設定ファイルを上書き防止（config.json / tokens類は更新時保護）
            for preserve in ("config.json", "tokens.json"):
                p = os.path.join(source_dir, preserve)
                if os.path.isfile(p):
                    os.remove(p)

            app_dir = self.app_dir
            updater_path = os.path.join(app_dir, "updater.bat")
            log_path = os.path.join(app_dir, "update_log.txt")

            exe_path = sys.executable if getattr(sys, 'frozen', False) else ""
            exe_name = os.path.basename(exe_path) if exe_path else ""

            # 旧実装は「3秒固定待ち + xcopy」だったが、xcopy はロック中の
            # ファイルに当たると全体を即中断する(exit 4)ため、アプリ終了が
            # 3秒を超えると何もコピーされず旧バージョンのまま再起動する
            # （Cloud Printer 2026-07-24 障害と同型の既知事故パターン）。
            # → プロセス終了を tasklist ポーリング(最大60秒)で確認し、
            #   robocopy(/R:10 /W:2 ファイル毎リトライ)で置換する。
            bat_content = '@echo off\nchcp 65001 > nul\necho Updating LINE Print Receiver...\n'
            if exe_name:
                bat_content += f'''set WAITED=0
:waitloop
timeout /t 1 /nobreak > nul
set /a WAITED+=1
if %WAITED% GEQ 60 goto docopy
tasklist /FI "IMAGENAME eq {exe_name}" 2>nul | find /i "{exe_name}" > nul
if not errorlevel 1 goto waitloop
:docopy
'''
            else:
                bat_content += 'timeout /t 3 /nobreak > nul\n'
            # 失敗時は staged source（展開済み新版）を削除せず残す
            # → 再起動後のアプリが update_log.txt の失敗を検知して案内、
            #   ユーザーが「更新を確認」で再適用できる
            bat_content += (
                f'robocopy "{source_dir}" "{app_dir}" /E /R:10 /W:2 /NFL /NDL /NP > "{log_path}" 2>&1\n'
                f'if %ERRORLEVEL% GEQ 8 (\n'
                f'  echo ROBOCOPY FAILED >> "{log_path}"\n'
                f'  echo staged source kept: {source_dir} >> "{log_path}"\n'
                f') else (\n'
                f'  rmdir /s /q "{tmp_dir}"\n'
                f')\n'
            )
            if exe_path:
                bat_content += f'start "" "{exe_path}"\n'
            bat_content += 'del "%~f0"\n'

            with open(updater_path, "w", encoding="utf-8") as f:
                f.write(bat_content)

            self.root.after(0, self._launch_updater, updater_path)
        except Exception as e:
            # B1: 適用起点のautoフラグを伝搬（不可視中にダイアログを出さない）
            self.root.after(0, self._on_update_error, str(e),
                            getattr(self, "_apply_auto", False))

    def _launch_updater(self, updater_path: str):
        subprocess.Popen(
            ["cmd", "/c", updater_path],
            creationflags=subprocess.CREATE_NEW_CONSOLE,
        )
        self._quit_app()

    # -----------------------------------------------------------------------
    # タスクトレイ常駐（v1.3.0 / Cloud Printer 方式）
    # -----------------------------------------------------------------------
    def _create_tray_image(self):
        """トレイアイコン画像を生成（LINE風の緑 + 白吹き出し + 状態ドット）"""
        img = Image.new("RGB", (64, 64), "#06C755")
        d = ImageDraw.Draw(img)
        try:
            d.rounded_rectangle([10, 14, 54, 44], radius=10, fill="white")
        except AttributeError:  # 古いPillow
            d.rectangle([10, 14, 54, 44], fill="white")
        d.polygon([(20, 42), (30, 42), (18, 52)], fill="white")
        d.ellipse([42, 42, 58, 58],
                  fill="#1a7f37" if self._receiving else "#999999",
                  outline="white", width=2)
        return img

    def _setup_tray(self):
        """タスクトレイアイコンをセットアップ（pystray未導入なら何もしない）"""
        if not HAS_TRAY:
            self._log("トレイ常駐は無効です（pystray/Pillow 未導入）。×ボタンで終了します。")
            return
        try:
            self._tray_icon = pystray.Icon(
                "LinePrintReceiver",
                self._create_tray_image(),
                "LINE Print Receiver",
                menu=pystray.Menu(
                    # default=True → トレイアイコンのダブルクリックで「開く」
                    pystray.MenuItem("開く", self._tray_show_window, default=True),
                    pystray.Menu.SEPARATOR,
                    pystray.MenuItem("終了", self._tray_quit),
                ),
            )
            threading.Thread(target=self._tray_icon.run, daemon=True).start()
        except Exception as e:
            self._tray_icon = None
            self._log(f"トレイアイコン初期化エラー: {e}")

    def _update_tray_icon(self):
        """受信状態に応じてトレイアイコン・ツールチップを更新"""
        if self._tray_icon:
            try:
                self._tray_icon.icon = self._create_tray_image()
                state = "受信中" if self._receiving else "停止中"
                self._tray_icon.title = f"LINE Print Receiver - {state}"
            except Exception:
                pass

    def _tray_show_window(self, icon=None, item=None):
        """トレイ→ウィンドウ復帰（pystrayスレッドから root.after でメインスレッドへ）"""
        self.root.after(0, self._show_window)

    def _show_window(self):
        self.root.deiconify()
        self.root.lift()
        self.root.focus_force()
        # モーダルダイアログが開いている場合はそちらを前面に
        for w in self.root.winfo_children():
            if isinstance(w, tk.Toplevel) and w.winfo_exists():
                w.lift()
                w.focus_force()
                break

    def _tray_quit(self, icon=None, item=None):
        self.root.after(0, self._quit_app)

    def _minimize_to_tray(self):
        """×ボタン → トレイに格納（受信・印刷・返信キューは継続）"""
        if not self._tray_icon:
            # トレイが使えない環境では従来どおり完全終了
            self._quit_app()
            return
        # v1.6.0: 格納前の通常表示サイズを記憶して保存（PC シャットダウンは格納中が多いため）
        self._record_main_size()
        self.root.withdraw()
        self._save_if_window_sizes_changed()
        if not self._tray_hint_shown:
            self._tray_hint_shown = True
            self._log("タスクトレイに格納しました（受信・印刷・返信は継続します）")

    def _quit_app(self):
        """完全終了: サーバー停止 → トレイ停止 → destroy（二連打でも冪等）"""
        if self._quitting:
            return
        self._quitting = True
        try:
            # 未確定のPDFまとめグループを即時フラッシュ（v1.4.0。
            # 失敗しても終了はブロックしない = 画像は保存済みで損失なし）
            self._flush_merge_groups_on_exit()
        except Exception:
            pass
        try:
            self._record_main_size()  # v1.6.0: 表示中に終了したときのサイズ（格納中・最大化中は記憶しない）
        except Exception:
            pass
        try:
            self._stop_server()
            self._save_config()
        except Exception:
            pass
        if self._tray_icon:
            try:
                self._tray_icon.stop()
            except Exception:
                pass
            self._tray_icon = None
        try:
            self.root.destroy()
        except tk.TclError:
            pass

    # -----------------------------------------------------------------------
    # 受信の自動開始（v1.3.0 / Cloud Printer _auto_start 方式）
    # -----------------------------------------------------------------------
    def _auto_start(self):
        """起動時の受信自動開始（スタートアップ・手動起動の全経路）。
        設定不備の場合はダイアログを出さずログしてスキップ。"""
        if self._receiving:
            return
        secret = self.var_secret.get().strip()
        token = self.var_token.get().strip()
        if not secret or not token:
            self._log("受信の自動開始をスキップ: Channel Secret / Access Token が未設定です")
            return
        self._log("起動時に受信を自動開始します")
        self._start_server(auto=True)

    # -----------------------------------------------------------------------
    # メインループ
    # -----------------------------------------------------------------------
    def run(self):
        self.root.protocol("WM_DELETE_WINDOW", self._minimize_to_tray)
        self._setup_tray()
        if self._autostart and not self._tray_icon:
            # トレイが使えないのに非表示だと復帰手段がないため表示する
            self.root.deiconify()
        self.root.after(500, self._check_update_log)
        self.root.after(1000, self._auto_check_update)
        # 受信の自動開始（--autostart 起動もトレイ常駐のまま 1.5 秒後に開始）
        self.root.after(1500, self._auto_start)
        # 保留返信フラッシュ: 起動5秒後に初回（起動時が営業時間内なら即送信）→以降1分毎
        self.root.after(5000, self._pending_flush_tick)
        # 保存ファイルの自動削除: 起動10秒後に初回 →以降1時間毎（v1.3.2）
        self.root.after(10000, self._auto_delete_tick)
        # PDFまとめ窓の確定チェック: 5秒毎（v1.4.0）
        self.root.after(MERGE_CHECK_INTERVAL_MS, self._merge_check_tick)
        self.root.mainloop()

    def _on_close(self):
        """後方互換エイリアス（完全終了）"""
        self._quit_app()


def main():
    autostart = "--autostart" in sys.argv

    # --- 多重起動ガード（B2）---
    if not _acquire_singleton_mutex():
        if not autostart:
            # 手動起動の2つ目 → 案内して終了
            guard_root = tk.Tk()
            guard_root.withdraw()
            messagebox.showinfo(
                "LINE Print Receiver",
                "既に起動しています。\n"
                "タスクトレイのアイコンをダブルクリック（またはメニューの「開く」）で\n"
                "ウィンドウを表示できます。")
            guard_root.destroy()
        # --autostart の2つ目は無言終了（スタートアップ + 手動の重複起動等）
        sys.exit(0)

    app = LinePrintReceiver(autostart=autostart)
    app.run()


if __name__ == "__main__":
    main()
