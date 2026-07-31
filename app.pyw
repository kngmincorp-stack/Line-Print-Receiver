"""LINE Print Receiver - メインアプリケーション

LINE で画像を受信 → 保存 → カラー印刷 → 薬師丸用フォルダへコピー → 定型文自動返信。
ベース: LINE Image Receiver（Webhook受信・ngrok自動トンネル・GitHub自動更新）
振り分けロジックは routing.py（純粋関数）、印刷は printing.py に分離。
"""
import os
import ssl
import subprocess
import sys
import json
import hmac
import hashlib
import base64
import shutil
import threading
import tempfile
import urllib.request
import urllib.error
import urllib.parse
import zipfile
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler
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
import relay_client

try:
    from pyngrok import ngrok, conf
    HAS_NGROK = True
except ImportError:
    HAS_NGROK = False

# ---------------------------------------------------------------------------
CONFIG_FILE = "config.json"
PROCESSED_FILE = "processed_ids.json"  # 二重印刷防止用の処理済みmessageId永続化
PENDING_FILE = "pending_replies.json"  # 営業時間外の保留返信キュー（永続化）
PENDING_FLUSH_INTERVAL_MS = 60 * 1000  # 保留返信のフラッシュ間隔（1分）
FOLLOWERS_FETCH_CAP = 500              # 友だち一覧の表示名解決の上限（レート配慮）
VERSION_FILE = "VERSION"
LINE_API_BASE = "https://api.line.me"
LINE_DATA_API_BASE = "https://api-data.line.me"
DEFAULT_REPO = "kngmincorp-stack/Line-Print-Receiver"
# 中継サーバー（Cloudflare Worker）。config.json の relay_url で上書き可
DEFAULT_RELAY_URL = "https://line-print-relay.omotenashi-ph.workers.dev"
POLL_INTERVAL_SEC = 3
FALLBACK_SAVE_DIRNAME = "received"  # 保存先が完全未設定の場合の最終フォールバック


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
# Webhook HTTP Handler
# ---------------------------------------------------------------------------
class WebhookHandler(BaseHTTPRequestHandler):
    def do_POST(self):
        if self.path != "/callback":
            self.send_response(404)
            self.end_headers()
            return

        content_length = int(self.headers.get("Content-Length", 0))
        body = self.rfile.read(content_length)
        signature = self.headers.get("X-Line-Signature", "")

        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(b'{"status":"ok"}')

        threading.Thread(
            target=self.server.app._handle_webhook,
            args=(body, signature), daemon=True
        ).start()

    def do_GET(self):
        self.send_response(200)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.end_headers()
        self.wfile.write("LINE Print Receiver - Webhook Active".encode())

    def log_message(self, format, *args):
        pass


# ---------------------------------------------------------------------------
# アカウント追加/編集ダイアログ
# ---------------------------------------------------------------------------
class AccountDialog(tk.Toplevel):
    """登録アカウントの追加/編集ダイアログ。

    追加時は受信履歴（known_senders）から選択して userId を確定する
    （userId 手打ち不要のUX）。編集時は userId 固定。
    """

    def __init__(self, parent, known_senders, registered_ids, account=None, app=None):
        super().__init__(parent)
        self.title("アカウント編集" if account else "アカウント追加（受信履歴から選択）")
        self.resizable(False, False)
        self.transient(parent)
        self.grab_set()

        self.result = None
        self._is_edit = account is not None
        self._app = app                      # 友だち一覧取得・known_sendersマージ用
        self._registered_ids = set(registered_ids or [])
        self._fetching = False
        self._history_rows = []  # [(user_id, display_name, last_received)]

        acc = account or {}
        self.var_user_id = tk.StringVar(value=acc.get("user_id", ""))
        self.var_display_name = tk.StringVar(value=acc.get("display_name", ""))
        # config.json 手編集で copies が非数値でもダイアログが開けるよう安全にパース
        self.var_copies = tk.IntVar(
            value=min(99, routing.normalize_copies(acc.get("copies", 1))))
        self.var_save_folder = tk.StringVar(value=acc.get("save_folder", ""))
        self._reply_initial = acc.get("reply_message", "")

        if not self._is_edit:
            for uid, info in (known_senders or {}).items():
                if uid in registered_ids:
                    continue
                info = info if isinstance(info, dict) else {}
                self._history_rows.append((
                    uid,
                    info.get("display_name", uid[:8]),
                    info.get("last_received", ""),
                ))
            # 新しい受信が上
            self._history_rows.sort(key=lambda r: r[2], reverse=True)

        self._build_ui()
        self._center()

    def _build_ui(self):
        pad = {"padx": 8, "pady": 3}

        if not self._is_edit:
            frm_hist = ttk.LabelFrame(self, text="受信履歴（未登録のアカウント）")
            frm_hist.pack(fill="both", expand=True, padx=10, pady=(10, 4))

            cols = ("name", "last", "uid")
            self.tree_hist = ttk.Treeview(frm_hist, columns=cols, show="headings", height=6)
            self.tree_hist.heading("name", text="表示名")
            self.tree_hist.heading("last", text="最終受信")
            self.tree_hist.heading("uid", text="userId")
            self.tree_hist.column("name", width=150)
            self.tree_hist.column("last", width=130)
            self.tree_hist.column("uid", width=220)
            sb = ttk.Scrollbar(frm_hist, orient="vertical", command=self.tree_hist.yview)
            self.tree_hist.configure(yscrollcommand=sb.set)
            self.tree_hist.pack(side="left", fill="both", expand=True, padx=(6, 0), pady=6)
            sb.pack(side="right", fill="y", pady=6)

            for uid, name, last in self._history_rows:
                self.tree_hist.insert("", "end", values=(name, last, uid))

            self.tree_hist.bind("<<TreeviewSelect>>", self._on_history_select)

            row_fetch = ttk.Frame(self)
            row_fetch.pack(fill="x", padx=12, pady=(2, 0))
            self._btn_fetch = ttk.Button(row_fetch, text="友だち一覧から取得",
                                         command=self._fetch_followers)
            self._btn_fetch.pack(side="left")
            self._fetch_status = tk.StringVar(value="")
            ttk.Label(row_fetch, textvariable=self._fetch_status,
                      foreground="gray").pack(side="left", padx=(8, 0))

            if not self._history_rows:
                ttk.Label(self, text="※ 受信履歴がありません。相手から画像/メッセージを受信するか、\n"
                                     "　「友だち一覧から取得」をお試しください。",
                          foreground="#c62828", justify="left").pack(padx=12, anchor="w")

        frm = ttk.LabelFrame(self, text="アカウント設定")
        frm.pack(fill="x", padx=10, pady=4)

        ttk.Label(frm, text="userId:").grid(row=0, column=0, sticky="e", **pad)
        ent_uid = ttk.Entry(frm, textvariable=self.var_user_id, width=44, state="readonly")
        ent_uid.grid(row=0, column=1, columnspan=2, sticky="ew", **pad)

        ttk.Label(frm, text="表示名:").grid(row=1, column=0, sticky="e", **pad)
        ttk.Entry(frm, textvariable=self.var_display_name, width=44).grid(
            row=1, column=1, columnspan=2, sticky="ew", **pad)

        ttk.Label(frm, text="印刷部数:").grid(row=2, column=0, sticky="e", **pad)
        ttk.Spinbox(frm, from_=1, to=99, textvariable=self.var_copies, width=6).grid(
            row=2, column=1, sticky="w", **pad)

        ttk.Label(frm, text="保存先フォルダ:").grid(row=3, column=0, sticky="e", **pad)
        ttk.Entry(frm, textvariable=self.var_save_folder, width=36).grid(
            row=3, column=1, sticky="ew", **pad)
        ttk.Button(frm, text="参照...", width=8, command=self._browse_folder).grid(
            row=3, column=2, **pad)
        ttk.Label(frm, text="※ 空欄 = 全体設定の未登録者用保存先を使用",
                  foreground="gray").grid(row=4, column=1, columnspan=2, sticky="w", padx=8)

        frm2 = ttk.LabelFrame(self, text="定型文返信メッセージ（空欄 = 返信しない）")
        frm2.pack(fill="x", padx=10, pady=4)
        self.txt_reply = tk.Text(frm2, font=("MS UI Gothic", 9), height=3, wrap="word", width=56)
        self.txt_reply.pack(fill="x", padx=6, pady=6)
        self.txt_reply.insert("1.0", self._reply_initial or "")

        frm.columnconfigure(1, weight=1)

        bf = ttk.Frame(self)
        bf.pack(pady=(6, 10))
        ttk.Button(bf, text="OK", width=10, command=self._on_ok).pack(side="left", padx=8)
        ttk.Button(bf, text="キャンセル", width=10, command=self.destroy).pack(side="left", padx=8)

    def _on_history_select(self, _event=None):
        sel = self.tree_hist.selection()
        if not sel:
            return
        name, _last, uid = self.tree_hist.item(sel[0], "values")
        self.var_user_id.set(uid)
        if not self.var_display_name.get().strip():
            self.var_display_name.set(name)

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

        # ダイアログの履歴一覧を再構築（未登録のみ）
        merged = self._app.known_senders if self._app is not None else {}
        self._history_rows = []
        for uid, info in merged.items():
            if uid in self._registered_ids:
                continue
            info = info if isinstance(info, dict) else {}
            self._history_rows.append((
                uid,
                info.get("display_name", uid[:8]),
                info.get("last_received", ""),
            ))
        self._history_rows.sort(key=lambda r: r[2], reverse=True)

        for item in self.tree_hist.get_children():
            self.tree_hist.delete(item)
        for uid, name, last in self._history_rows:
            self.tree_hist.insert("", "end", values=(name, last, uid))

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
        name = self.var_display_name.get().strip() or uid[:8]
        try:
            copies = max(1, int(self.var_copies.get()))
        except Exception:
            copies = 1
        self.result = {
            "user_id": uid,
            "display_name": name,
            "copies": copies,
            "save_folder": self.var_save_folder.get().strip(),
            "reply_message": self.txt_reply.get("1.0", "end-1c"),
        }
        self.destroy()

    def _center(self):
        self.update_idletasks()
        w = max(self.winfo_reqwidth(), 560)
        h = self.winfo_reqheight()
        x = self.master.winfo_rootx() + (self.master.winfo_width() - w) // 2
        y = self.master.winfo_rooty() + (self.master.winfo_height() - h) // 2
        self.geometry(f"{w}x{h}+{max(x, 0)}+{max(y, 0)}")


# ---------------------------------------------------------------------------
# メインアプリケーション
# ---------------------------------------------------------------------------
class LinePrintReceiver:
    def __init__(self):
        self.root = tk.Tk()
        # バージョンはウィンドウタイトルに表示（下部バーには出さない）
        self._version = _read_version()
        self.root.title(f"LINE Print Receiver v{self._version}")
        self.root.geometry("680x760")
        self.root.resizable(False, False)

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

        self.server = None
        self.server_thread = None
        self._ngrok_tunnel = None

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

        # データ
        self.accounts: list = []          # 登録アカウント（dictのリスト）
        self.known_senders: dict = {}     # 受信履歴 userId -> {display_name, last_received}

        # 更新（UIには出さない。内蔵デフォルトリポジトリで無言チェック）
        self._latest_version = None
        self._latest_zip_url = None
        self._github_repo = DEFAULT_REPO

        # tkinter vars
        self.var_secret = tk.StringVar()
        self.var_token = tk.StringVar()
        self.var_port = tk.IntVar(value=8080)
        self.var_ngrok_token = tk.StringVar()
        self.var_receive_mode = tk.StringVar(value="relay")  # "relay" | "ngrok"
        self.var_server_status = tk.StringVar(value="停止中")
        self.var_status = tk.StringVar(value="サーバー停止中")

        # 全体設定
        self.var_default_folder = tk.StringVar()
        self.var_default_copies = tk.IntVar(value=1)
        self.var_yakushimaru = tk.StringVar()
        self.var_printer = tk.StringVar()
        self.var_print_enabled = tk.BooleanVar(value=True)
        self._default_reply_text = ""

        self._load_config()
        self._build_ui()

    # -----------------------------------------------------------------------
    # UI構築
    # -----------------------------------------------------------------------
    def _build_ui(self):
        notebook = ttk.Notebook(self.root)
        notebook.pack(fill="both", expand=True, padx=6, pady=(6, 0))

        self._build_tab_line(notebook)
        self._build_tab_accounts(notebook)
        self._build_tab_general(notebook)
        self._build_tab_hours(notebook)
        self._build_tab_log(notebook)
        self._build_bottom_bar()

    # --- タブ1: LINE API設定 ---
    def _build_tab_line(self, nb):
        tab = ttk.Frame(nb)
        nb.add(tab, text=" LINE API設定 ")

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

        frm_mode = ttk.LabelFrame(tab, text="受信方式")
        frm_mode.pack(fill="x", padx=8, pady=4)
        ttk.Radiobutton(frm_mode, text="中継サーバー方式（推奨・ngrok不要）",
                        variable=self.var_receive_mode, value="relay",
                        command=self._on_receive_mode_changed).pack(side="left", padx=(8, 12), pady=4)
        ttk.Radiobutton(frm_mode, text="ngrok方式（従来）",
                        variable=self.var_receive_mode, value="ngrok",
                        command=self._on_receive_mode_changed).pack(side="left", padx=8, pady=4)

        frm_ngrok = ttk.LabelFrame(tab, text="ngrok (ngrok方式のみ)")
        frm_ngrok.pack(fill="x", padx=8, pady=4)

        ttk.Label(frm_ngrok, text="Auth Token:").grid(row=0, column=0, sticky="w", padx=6, pady=3)
        self.ent_ngrok_token = ttk.Entry(frm_ngrok, textvariable=self.var_ngrok_token, width=50, show="*")
        self.ent_ngrok_token.grid(row=0, column=1, padx=6, pady=3, sticky="ew")
        frm_ngrok.columnconfigure(1, weight=1)

        ngrok_note = "pyngrok 未検出" if not HAS_NGROK else "ngrok.com で無料アカウント作成 → Auth Token をコピー"
        self.var_ngrok_status = tk.StringVar(value=ngrok_note)
        ttk.Label(frm_ngrok, textvariable=self.var_ngrok_status,
                  foreground="gray").grid(row=1, column=0, columnspan=2, sticky="w", padx=6, pady=(0, 3))
        self._on_receive_mode_changed()

        frm2 = ttk.LabelFrame(tab, text="Webhookサーバー")
        frm2.pack(fill="x", padx=8, pady=4)

        ttk.Label(frm2, text="ポート番号:").grid(row=0, column=0, sticky="w", padx=6, pady=3)
        ttk.Spinbox(frm2, from_=1024, to=65535, textvariable=self.var_port, width=8).grid(
            row=0, column=1, sticky="w", padx=6, pady=3)

        ttk.Label(frm2, text="Webhook URL:").grid(row=1, column=0, sticky="w", padx=6, pady=3)
        self.var_webhook_url = tk.StringVar()
        self._update_webhook_url()
        ttk.Entry(frm2, textvariable=self.var_webhook_url, state="readonly", width=45).grid(
            row=1, column=1, columnspan=2, padx=6, pady=3, sticky="ew")
        self.var_port.trace_add("write", lambda *_: self._update_webhook_url())

        ttk.Label(frm2, text="状態:").grid(row=2, column=0, sticky="w", padx=6, pady=3)
        ttk.Label(frm2, textvariable=self.var_server_status).grid(row=2, column=1, sticky="w", padx=6, pady=3)

        btn_frame = ttk.Frame(frm2)
        btn_frame.grid(row=2, column=2, padx=6, pady=3, sticky="e")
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
            "6. 「起動」→ Webhook URLは自動設定されます（中継サーバー方式はngrok不要）\n"
            "7. 画像受信 → 保存 → カラー印刷 → 薬師丸用フォルダへコピー → 自動返信\n"
            "※ ngrok方式を使う場合のみ ngrok.com の Auth Token が必要です"
        )
        ttk.Label(frm3, text=guide, justify="left", wraplength=620).pack(padx=8, pady=6, anchor="nw")

    # --- タブ2: アカウント設定 ---
    def _build_tab_accounts(self, nb):
        tab = ttk.Frame(nb)
        nb.add(tab, text=" アカウント設定 ")

        btn_frame = ttk.Frame(tab)
        btn_frame.pack(fill="x", padx=8, pady=(8, 2))
        ttk.Button(btn_frame, text="追加（受信履歴から）...", command=self._add_account).pack(side="left", padx=(0, 4))
        ttk.Button(btn_frame, text="編集...", command=self._edit_account).pack(side="left", padx=4)
        ttk.Button(btn_frame, text="削除", command=self._delete_account).pack(side="left", padx=4)

        tree_frame = ttk.Frame(tab)
        tree_frame.pack(fill="both", expand=True, padx=8, pady=(2, 4))

        cols = ("name", "copies", "folder", "reply")
        self.tree_accounts = ttk.Treeview(tree_frame, columns=cols, show="headings", height=12)
        self.tree_accounts.heading("name", text="表示名")
        self.tree_accounts.heading("copies", text="部数")
        self.tree_accounts.heading("folder", text="保存先")
        self.tree_accounts.heading("reply", text="返信文")
        self.tree_accounts.column("name", width=130, minwidth=80)
        self.tree_accounts.column("copies", width=44, minwidth=40, anchor="center", stretch=False)
        self.tree_accounts.column("folder", width=300, minwidth=150)
        self.tree_accounts.column("reply", width=60, minwidth=50, anchor="center", stretch=False)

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
        tab = ttk.Frame(nb)
        nb.add(tab, text=" 全体設定 ")

        frm = ttk.LabelFrame(tab, text="未登録アカウント（デフォルト）")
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
        frm.columnconfigure(1, weight=1)

        frm2 = ttk.LabelFrame(tab, text="薬師丸用フォルダ（賢太入力用）")
        frm2.pack(fill="x", padx=8, pady=4)
        ttk.Label(frm2, text="参照先:").grid(row=0, column=0, sticky="e", padx=6, pady=3)
        ttk.Entry(frm2, textvariable=self.var_yakushimaru, width=44).grid(
            row=0, column=1, sticky="ew", padx=6, pady=3)
        ttk.Button(frm2, text="参照...", width=8,
                   command=lambda: self._browse_into(self.var_yakushimaru)).grid(row=0, column=2, padx=6)
        ttk.Label(frm2, text="※ 印刷工程の後にこのフォルダへ画像をコピーします。空欄 = コピーしない",
                  foreground="gray").grid(row=1, column=1, columnspan=2, sticky="w", padx=6, pady=(0, 4))
        frm2.columnconfigure(1, weight=1)

        frm3 = ttk.LabelFrame(tab, text="印刷")
        frm3.pack(fill="x", padx=8, pady=4)

        ttk.Checkbutton(frm3, text="受信した画像を自動印刷する（カラー）",
                        variable=self.var_print_enabled).grid(
            row=0, column=0, columnspan=3, sticky="w", padx=6, pady=3)

        ttk.Label(frm3, text="プリンター:").grid(row=1, column=0, sticky="e", padx=6, pady=3)
        self.combo_printer = ttk.Combobox(frm3, textvariable=self.var_printer, state="readonly", width=42)
        self.combo_printer.grid(row=1, column=1, sticky="ew", padx=6, pady=3)
        ttk.Button(frm3, text="再読込", width=8, command=self._reload_printers).grid(row=1, column=2, padx=6)
        ttk.Label(frm3, text="※ 未選択 = OSの通常使うプリンター", foreground="gray").grid(
            row=2, column=1, sticky="w", padx=6, pady=(0, 4))
        frm3.columnconfigure(1, weight=1)
        self._reload_printers(initial=True)

        ttk.Button(tab, text="設定を保存", command=self._save_settings_clicked).pack(
            padx=8, pady=8, anchor="e")

    # --- タブ4: 営業時間 ---
    def _build_tab_hours(self, nb):
        tab = ttk.Frame(nb)
        nb.add(tab, text=" 営業時間 ")

        ttk.Label(tab, text="営業時間外に届いた画像は「保存・印刷・薬師丸コピー」だけ即実行し、\n"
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
        # （更新関連のUIは表示しない。自動更新はバックグラウンドで無言動作）
        bar = ttk.Frame(self.root)
        bar.pack(fill="x", padx=6, pady=4)

        ttk.Label(bar, textvariable=self.var_status).pack(side="left", padx=4)
        ttk.Label(bar, text="対応: 画像メッセージのみ", foreground="gray").pack(side="right")

    # -----------------------------------------------------------------------
    # UI操作
    # -----------------------------------------------------------------------
    def _on_receive_mode_changed(self):
        """受信方式切替: ngrok Auth Token 欄は ngrok 方式選択時のみ有効化"""
        is_ngrok = self.var_receive_mode.get() == "ngrok"
        self.ent_ngrok_token.configure(state="normal" if is_ngrok else "disabled")

    def _toggle_show_keys(self):
        show = "" if self.var_show_keys.get() else "*"
        self.ent_secret.configure(show=show)
        self.ent_token.configure(show=show)
        self.ent_ngrok_token.configure(show=show)

    def _update_webhook_url(self):
        try:
            port = self.var_port.get()
        except Exception:
            port = 8080
        self.var_webhook_url.set(f"http://localhost:{port}/callback")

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
            self.tree_accounts.insert("", "end", values=(
                acc.get("display_name", ""),
                acc.get("copies", 1),
                acc.get("save_folder", "") or "（全体設定）",
                "あり" if reply else "なし",
            ))

    def _selected_account_index(self):
        sel = self.tree_accounts.selection()
        if not sel:
            return None
        return list(self.tree_accounts.get_children()).index(sel[0])

    def _add_account(self):
        registered = {a.get("user_id", "") for a in self.accounts}
        dlg = AccountDialog(self.root, dict(self.known_senders), registered, app=self)
        self.root.wait_window(dlg)
        if dlg.result:
            if dlg.result["user_id"] in registered:
                messagebox.showwarning("重複", "このuserIdは既に登録されています。")
                return
            self.accounts.append(dlg.result)
            self._refresh_accounts_tree()
            self._save_config()
            self._log(f"アカウント登録: {dlg.result['display_name']}")

    def _edit_account(self):
        idx = self._selected_account_index()
        if idx is None:
            messagebox.showinfo("選択", "編集するアカウントを選択してください。")
            return
        dlg = AccountDialog(self.root, {}, set(), account=self.accounts[idx])
        self.root.wait_window(dlg)
        if dlg.result:
            self.accounts[idx] = dlg.result
            self._refresh_accounts_tree()
            self._save_config()
            self._log(f"アカウント更新: {dlg.result['display_name']}")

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
        self.root.after(0, self._log, msg)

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
            self.var_port.set(cfg.get("port", 8080))
            self.var_ngrok_token.set(cfg.get("ngrok_auth_token", ""))
            mode = cfg.get("receive_mode", "relay")
            self.var_receive_mode.set(mode if mode in ("relay", "ngrok") else "relay")
            self._relay_url = (cfg.get("relay_url") or "").strip() or DEFAULT_RELAY_URL
            self.business_hours = routing.normalize_business_hours(
                cfg.get("business_hours"))
            self.accounts = [a for a in cfg.get("accounts", []) if isinstance(a, dict)]
            self.var_default_folder.set(cfg.get("default_save_folder", ""))
            try:
                self.var_default_copies.set(max(1, int(cfg.get("default_copies", 1))))
            except Exception:
                self.var_default_copies.set(1)
            self._default_reply_text = cfg.get("default_reply_message", "")
            self.var_yakushimaru.set(cfg.get("yakushimaru_folder", ""))
            self.var_printer.set(cfg.get("printer_name", ""))
            self.var_print_enabled.set(bool(cfg.get("print_enabled", True)))
            ks = cfg.get("known_senders", {})
            self.known_senders = ks if isinstance(ks, dict) else {}
            # 後方互換で読むが UI には出さない
            self._github_repo = cfg.get("github_repo", DEFAULT_REPO) or DEFAULT_REPO
        except Exception:
            pass

    def _collect_config(self) -> dict:
        try:
            default_copies = max(1, int(self.var_default_copies.get()))
        except Exception:
            default_copies = 1
        try:
            port = int(self.var_port.get())
        except Exception:
            port = 8080
        return {
            "channel_secret": self.var_secret.get(),
            "channel_access_token": self.var_token.get(),
            "port": port,
            "ngrok_auth_token": self.var_ngrok_token.get(),
            "receive_mode": self.var_receive_mode.get(),
            "relay_url": self._relay_url,
            "accounts": list(self.accounts),
            "default_save_folder": self.var_default_folder.get(),
            "default_copies": default_copies,
            "default_reply_message": self.txt_default_reply.get("1.0", "end-1c")
                if hasattr(self, "txt_default_reply") else self._default_reply_text,
            "yakushimaru_folder": self.var_yakushimaru.get(),
            "printer_name": self.var_printer.get(),
            "print_enabled": self.var_print_enabled.get(),
            "known_senders": dict(self.known_senders),
            "github_repo": self._github_repo,
            "business_hours": self._collect_business_hours(),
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
            except Exception:
                pass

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
        """1分毎の保留返信フラッシュ（メインスレッド。実送信はワーカーへ）。"""
        self.root.after(PENDING_FLUSH_INTERVAL_MS, self._pending_flush_tick)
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

    def _flush_pending_worker(self, token: str):
        try:
            with self._pending_lock:
                snapshot = list(self._pending_replies)

            to_send, to_discard, keep = routing.select_pending_to_send(
                snapshot, datetime.now(), self.business_hours)

            for p in to_discard:
                uid = str(p.get("user_id", ""))[:8]
                self._log_safe(f"保留返信を破棄しました（7日超過または不正）: {uid}...")

            failed = []
            sent = 0
            for p in to_send:
                if self._send_push(token, p.get("user_id", ""), p.get("message", "")):
                    sent += 1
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
    def _start_server(self):
        secret = self.var_secret.get().strip()
        token = self.var_token.get().strip()
        if not secret or not token:
            messagebox.showwarning("警告", "Channel Secret と Channel Access Token を入力してください。")
            return

        mode = self.var_receive_mode.get()

        if mode == "ngrok":
            ngrok_token = self.var_ngrok_token.get().strip()
            if not ngrok_token:
                messagebox.showwarning("警告", "ngrok Auth Token を入力してください。\n"
                                              "ngrok.com で無料アカウント作成後に取得できます。")
                return
            if not HAS_NGROK:
                messagebox.showerror("エラー", "pyngrok が見つかりません。")
                return

        if not self.var_default_folder.get().strip():
            # 保存先未設定でも起動は許可（最終フォールバックあり）。ただし警告。
            if not messagebox.askyesno(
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
            print_note = "自動印刷: OFF（保存・薬師丸コピー・返信のみ実施）"

        if mode == "relay":
            # ---- 中継サーバー方式: ローカルサーバー・ngrok不要 ----
            relay_url = self._relay_url.rstrip("/")
            webhook_url = relay_url + "/webhook"
            self.var_webhook_url.set(webhook_url)

            self.btn_server_start.configure(state="disabled")
            self.btn_server_stop.configure(state="normal")
            self.var_server_status.set("起動中（中継サーバー方式）")
            self.var_status.set("受信中 - 中継サーバー方式")
            self._log("中継サーバー方式で受信開始（3秒間隔で確認）")
            self._log(print_note)

            # LINE Webhook URL を中継サーバーへ自動設定
            self._set_line_webhook_url(token, webhook_url)

            # ポーリング開始
            self._relay_fail_counts = {}
            self._poll_stop = threading.Event()
            self._poll_thread = threading.Thread(
                target=self._poll_worker,
                args=(relay_url, secret, self._poll_stop), daemon=True)
            self._poll_thread.start()
            return

        # ---- ngrok方式（従来） ----
        port = self.var_port.get()

        try:
            self.server = ThreadingHTTPServer(("0.0.0.0", port), WebhookHandler)
            self.server.app = self
        except OSError as e:
            messagebox.showerror("エラー", f"ポート {port} が使用中です。\n{e}")
            return

        self.server_thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.server_thread.start()

        self.btn_server_start.configure(state="disabled")
        self.btn_server_stop.configure(state="normal")
        self.var_server_status.set(f"起動中 (port {port})")
        self.var_status.set(f"サーバー起動中 - port {port}")
        self._log(f"Webhookサーバー起動 (port {port})")
        self._log(print_note)

        # ngrokトンネル開始
        self._start_ngrok(port, token)

    def _start_ngrok(self, port: int, line_token: str):
        """ngrokトンネルを開始し、LINE Webhook URLを自動設定"""
        ngrok_token = self.var_ngrok_token.get().strip()
        try:
            conf.get_default().auth_token = ngrok_token
            self._ngrok_tunnel = ngrok.connect(port, "http")
            public_url = self._ngrok_tunnel.public_url
            if public_url.startswith("http://"):
                public_url = public_url.replace("http://", "https://", 1)
            webhook_url = f"{public_url}/callback"
            self.var_webhook_url.set(webhook_url)
            self._log(f"ngrokトンネル開通: {public_url}")
            self.var_ngrok_status.set("トンネル開通中")

            # LINE Webhook URL を自動更新
            self._set_line_webhook_url(line_token, webhook_url)
        except Exception as e:
            self._log(f"ngrokエラー: {e}")
            self.var_ngrok_status.set(f"エラー: {e}")

    def _set_line_webhook_url(self, token: str, webhook_url: str):
        """LINE Messaging API の Webhook URL を自動設定"""
        url = f"{LINE_API_BASE}/v2/bot/channel/webhook/endpoint"
        payload = json.dumps({"endpoint": webhook_url}).encode()
        req = urllib.request.Request(url, data=payload, method="PUT", headers={
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
        })
        try:
            with urllib.request.urlopen(req, context=_ssl_ctx) as resp:
                pass
            self._log(f"LINE Webhook URL 自動設定完了: {webhook_url}")
        except urllib.error.HTTPError as e:
            body = e.read().decode(errors="replace")
            self._log(f"LINE Webhook URL設定エラー ({e.code}): {body}")
        except Exception as e:
            self._log(f"LINE Webhook URL設定エラー: {e}")

    def _stop_ngrok(self):
        """ngrokトンネルを停止"""
        if self._ngrok_tunnel:
            try:
                ngrok.disconnect(self._ngrok_tunnel.public_url)
            except Exception:
                pass
            self._ngrok_tunnel = None
        if HAS_NGROK:
            try:
                ngrok.kill()
            except Exception:
                pass
        self.var_ngrok_status.set("停止中")

    def _stop_server(self):
        # 中継ポーリング停止
        if self._poll_stop is not None:
            self._poll_stop.set()
            self._poll_stop = None
            self._poll_thread = None

        self._stop_ngrok()

        if self.server:
            self.server.shutdown()
            self.server = None
            self.server_thread = None

        self.btn_server_start.configure(state="normal")
        self.btn_server_stop.configure(state="disabled")
        self.var_server_status.set("停止中")
        self.var_status.set("サーバー停止中")
        self._update_webhook_url()
        self._log("Webhookサーバー停止")
        self._save_config()

    # -----------------------------------------------------------------------
    # 中継サーバー ポーリング
    # -----------------------------------------------------------------------
    def _poll_worker(self, relay_url: str, secret: str, stop_event: threading.Event):
        """3秒間隔で中継サーバーをポーリング → 各イベントを処理 → 処理完了後にACK。

        連続エラーは初回 + 20回毎のみログ（Cloud Printer の 10060 対策と同様の抑制）。
        """
        err_streak = 0
        while not stop_event.is_set():
            try:
                data = relay_client.poll_events(
                    relay_url, secret, timeout=10, ssl_ctx=_ssl_ctx)
                if err_streak >= 1:
                    self._log_safe("中継サーバーへの接続が回復しました。")
                err_streak = 0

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
            except relay_client.RelayAuthError:
                err_streak += 1
                if err_streak == 1 or err_streak % 20 == 0:
                    self._log_safe("中継サーバーの認証に失敗しました。Channel Secret が正しいか確認してください。")
            except relay_client.RelayUnavailableError:
                err_streak += 1
                if err_streak == 1 or err_streak % 20 == 0:
                    self._log_safe("中継サーバーの初期設定が未完了です（管理者へ連絡してください）。")
            except Exception as e:
                err_streak += 1
                if err_streak == 1 or err_streak % 20 == 0:
                    self._log_safe(f"中継サーバー接続エラー（{err_streak}回目）: {e}")
            stop_event.wait(POLL_INTERVAL_SEC)
        self._log_safe("中継ポーリングを停止しました。")

    # -----------------------------------------------------------------------
    # LINE Webhook処理
    # -----------------------------------------------------------------------
    def _handle_webhook(self, body: bytes, signature: str):
        secret = self.var_secret.get().strip()
        if not secret:
            self._log_safe("Channel Secretが未設定です。")
            return

        expected = base64.b64encode(
            hmac.new(secret.encode(), body, hashlib.sha256).digest()
        ).decode()

        if not hmac.compare_digest(signature, expected):
            self._log_safe("署名検証失敗 - 不正なリクエスト")
            return

        try:
            data = json.loads(body)
        except json.JSONDecodeError:
            self._log_safe("JSON解析エラー")
            return

        events = data.get("events", [])
        if not events:
            self._log_safe("Webhook検証リクエスト受信 (正常)")
            return

        for event in events:
            try:
                self._dispatch_event(event)
            except Exception as e:
                # 個別イベントの想定外エラーでもサーバー全体は落とさない
                self._log_safe(f"処理エラー: {e}")

    def _dispatch_event(self, event) -> str:
        """1イベントを処理する（Webhook直受け・中継ポーリング共通）。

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
                self._log_safe(f"スキップ: {reason}")
            return "skip"

        msg_id, _, _ = routing.extract_event_fields(event)
        if self._is_processed(msg_id):
            # at-least-once 配送での再配達・ACK失敗後の再取得 → 二重印刷防止
            self._log_safe(f"処理済みのためスキップ (msg: {msg_id})")
            return "skip"

        completed = self._process_image_event(event)
        if not completed:
            return "retry"
        self._mark_processed(msg_id)
        return "done"

    def _process_image_event(self, event: dict) -> bool:
        """1画像の処理フロー:
        保存先決定 → 保存 → カラー印刷（部数）→
        （印刷成功/失敗に関わらず）薬師丸用フォルダへコピー（設定時のみ）→
        定型文返信（設定時のみ）。
        印刷失敗・返信失敗は個別にログし、他工程を止めない。

        Returns:
            True  = パイプライン完了（印刷/返信の個別失敗は完了扱い）
            False = 一時失敗（画像DL失敗・保存失敗）→ 中継モードで再試行対象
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
        )
        plan = routing.plan_pipeline(
            decision,
            print_enabled=self.var_print_enabled.get(),
            printer_name=self.var_printer.get(),
            yakushimaru_folder=self.var_yakushimaru.get(),
        )

        who = decision.account_name or display_name
        kind = "登録" if decision.is_registered else "未登録"
        self._log_safe(f"画像受信: {who} [{kind}] (msg: {msg_id})")

        # --- ダウンロード ---
        image_data, ext = self._download_image(msg_id)
        if image_data is None:
            return False

        # --- 保存 ---
        ts = datetime.now().strftime("%Y%m%d_%H%M%S")
        filename = f"LINE_{_safe_filename(display_name)}_{ts}_{msg_id[:8]}{ext}"
        folder = plan.save_folder or os.path.join(self.app_dir, FALLBACK_SAVE_DIRNAME)
        saved_path = self._save_image(folder, filename, image_data)
        if saved_path is None:
            # 保存に完全失敗（ディスク障害等）→ 印刷・薬師丸・返信は行わない
            # （届いた事実だけ返信すると「保存済み」と誤解させるため）
            self._log_safe("保存失敗のため後続工程（印刷・薬師丸・返信）を中止")
            return False

        # --- カラー印刷（部数指定）---
        if plan.do_print:
            try:
                printing.print_image_color(saved_path, plan.printer_name, plan.copies)
                self._log_safe(f"印刷完了: {filename} × {plan.copies}部（カラー）")
            except printing.PrintError as e:
                self._log_safe(f"印刷失敗（後続工程は継続）: {e}")
            except Exception as e:
                self._log_safe(f"印刷失敗（後続工程は継続）: {e}")

        # --- 薬師丸用フォルダへコピー（印刷成否に関わらず、印刷工程の後）---
        if plan.do_yakushimaru:
            try:
                os.makedirs(plan.yakushimaru_folder, exist_ok=True)
                shutil.copy2(saved_path, os.path.join(plan.yakushimaru_folder, filename))
                self._log_safe(f"薬師丸用フォルダへコピー完了: {filename}")
            except Exception as e:
                self._log_safe(f"薬師丸用フォルダへのコピー失敗（後続工程は継続）: {e}")

        # --- 定型文返信（v1.2.0: 営業時間による分岐）---
        # none  = 返信文が空（職員アカウント等）→ 返信もキュー投入もしない
        # reply = 営業時間内 + replyToken新鮮 → Reply APIで即時返信（無料）
        # queue = 営業時間外 or token失効 → 保留キュー → 営業時間内にPush送信
        action = routing.decide_reply_action(
            plan.reply_message,
            datetime.now(),
            event.get("timestamp") if isinstance(event, dict) else None,
            self.business_hours,
        )
        if action == "reply":
            if reply_token:
                self._send_reply(reply_token, plan.reply_message)
            else:
                # replyToken 欠落（通常発生しない）→ Push経由で送る
                self._queue_pending_reply(decision.user_id, plan.reply_message)
        elif action == "queue":
            self._queue_pending_reply(decision.user_id, plan.reply_message)
            self._log_safe("営業時間外（または返信期限切れ）のため、返信は営業時間内にまとめて送信します")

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

    def _download_image(self, message_id: str):
        """Content API から画像をダウンロード。(bytes, ext) / 失敗時 (None, None)。"""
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

    def _send_reply(self, reply_token: str, reply_text: str):
        token = self.var_token.get().strip()
        if not token or not reply_text or not reply_text.strip():
            return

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
        except urllib.error.HTTPError as e:
            body = e.read().decode(errors="replace")
            self._log_safe(f"返信エラー ({e.code}): {body}")
        except Exception as e:
            self._log_safe(f"返信エラー: {e}")

    # -----------------------------------------------------------------------
    # 更新システム（GitHub Releases パッチ自動更新）
    # -----------------------------------------------------------------------
    def _auto_check_update(self):
        """起動時の自動更新チェック（UIには出さず無言で実行。ログのみ）"""
        repo = (self._github_repo or "").strip() or DEFAULT_REPO
        self._log("更新確認中...")
        threading.Thread(target=self._check_update_worker, args=(repo, True), daemon=True).start()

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

    def _on_update_checked(self, remote_ver: str, zip_url, auto: bool = False):
        if self._compare_versions(remote_ver, self._version) > 0:
            self._latest_version = remote_ver
            self._latest_zip_url = zip_url
            if zip_url:
                self._log(f"新しいバージョン v{remote_ver} が見つかりました。")
                # 更新がある時だけダイアログを出す
                self._apply_update()
            else:
                self._log(f"新しいバージョン v{remote_ver} がありますが、更新ファイルが見つかりません。")
        else:
            self._log("お使いのバージョンは最新です。")

    def _on_update_error(self, err: str, auto: bool = False):
        self._log(f"更新確認エラー: {err}")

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

    def _apply_update(self):
        if not self._latest_zip_url:
            return
        if not messagebox.askyesno("更新確認", f"v{self._latest_version} に更新しますか？\nアプリが再起動されます。"):
            self._log("更新をスキップしました。")
            return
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

            exe_path = sys.executable if getattr(sys, 'frozen', False) else ""

            bat_content = f'''@echo off
chcp 65001 > nul
echo Updating LINE Print Receiver...
timeout /t 3 /nobreak > nul
xcopy /s /y /q "{source_dir}\\*" "{app_dir}\\"
rmdir /s /q "{tmp_dir}"
'''
            if exe_path:
                bat_content += f'start "" "{exe_path}"\n'
            bat_content += 'del "%~f0"\n'

            with open(updater_path, "w", encoding="utf-8") as f:
                f.write(bat_content)

            self.root.after(0, self._launch_updater, updater_path)
        except Exception as e:
            self.root.after(0, self._on_update_error, str(e), False)

    def _launch_updater(self, updater_path: str):
        subprocess.Popen(
            ["cmd", "/c", updater_path],
            creationflags=subprocess.CREATE_NEW_CONSOLE,
        )
        self._on_close()

    # -----------------------------------------------------------------------
    # メインループ
    # -----------------------------------------------------------------------
    def run(self):
        self.root.protocol("WM_DELETE_WINDOW", self._on_close)
        self.root.after(1000, self._auto_check_update)
        # 保留返信フラッシュ: 起動5秒後に初回（起動時が営業時間内なら即送信）→以降1分毎
        self.root.after(5000, self._pending_flush_tick)
        self.root.mainloop()

    def _on_close(self):
        self._stop_server()
        self._save_config()
        self.root.destroy()


def main():
    app = LinePrintReceiver()
    app.run()


if __name__ == "__main__":
    main()
