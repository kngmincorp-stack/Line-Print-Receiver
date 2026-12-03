"""LINE Print Receiver - 中継サーバー（Cloudflare Worker）クライアント

中継方式（v1.1.0）: ngrok の代わりに Cloudflare Worker がLINE Webhookを受け、
本アプリが 3 秒間隔でポーリングして未処理イベントを取得・処理・ACK する。

このモジュールの構成:
  - 純粋関数（unit test 対象）: parse_poll_response / select_ack_keys /
    add_processed / is_processed
  - HTTP I/O（薄いラッパ）: poll_events / ack_events

配送保証は at-least-once:
  - ACK は「処理を完了した後」にのみ送る。処理前にアプリが落ちても
    イベントは KV に残り、次回ポーリングで再取得される
  - 二重印刷は messageId の処理済みリスト（永続化・上限ローテーション）で防止
  - 恒久的に失敗するイベント（画像DL期限切れ等）は MAX_FAILS 回で諦めて ACK
    （KV 側 TTL 24h が最終防衛線）

注意: Cloudflare の Browser Integrity Check が Python-urllib の既定
User-Agent を 403 (error 1010) でブロックするため、必ずカスタム UA を送る。
"""

import json
import urllib.error
import urllib.request

USER_AGENT = "LinePrintReceiver/1.2"   # Cloudflare の UA 判定対策。値は変えない（実績あり）
KV_PREFIX = "evt:"
MAX_FAILS = 5           # 同一イベントの処理失敗をこの回数で諦めてACK
PROCESSED_MAX = 2000    # 処理済み messageId リストの上限（FIFOローテーション）


BACKOFF_SCHEDULE = (10, 30, 60, 120, 300)  # 秒。最大5分間隔で成功まで再試行


def backoff_seconds(attempt, schedule=BACKOFF_SCHEDULE) -> int:
    """リトライバックオフの待機秒を返す純粋関数（v1.3.2 起動時ネットワーク待ち用）。

    - attempt: 0始まりの失敗回数（0=初回失敗後）→ 10, 30, 60, 120, 300, 300, ...
    - スケジュール末尾で頭打ち（最大5分間隔）
    - 非数値・負数は先頭値（例外なし）
    """
    try:
        i = int(attempt)
    except (TypeError, ValueError):
        i = 0
    if i < 0:
        i = 0
    if i >= len(schedule):
        i = len(schedule) - 1
    return schedule[i]


class RelayError(Exception):
    """中継サーバーとの通信エラー（一般）。"""


class RelayAuthError(RelayError):
    """401: Channel Secret 不一致。"""


class RelayUnavailableError(RelayError):
    """503: Worker 側に LINE_CHANNEL_SECRET が未投入。"""


class RelayRegisterError(RelayError):
    """/register が恒久的な理由で拒否した（再試行しても直らない）。

    reason:
      token_invalid   : Channel Access Token が LINE に拒否された
      secret_mismatch : Channel Secret がこの LINE アカウントのものと一致しない
      bad_format      : Secret / Token の形式が不正
      registry_full   : 中継サーバーの登録数が上限
      unsupported     : 中継サーバーが自動登録に未対応（旧版の Worker）
    """

    def __init__(self, reason, message=""):
        super().__init__(message or reason)
        self.reason = reason


# ---------------------------------------------------------------------------
# 純粋関数（unit test 対象）
# ---------------------------------------------------------------------------

def parse_poll_response(data) -> list:
    """/poll のレスポンス JSON から [(key, event_dict), ...] を安全に取り出す。

    - data が dict でない / events が list でない → []
    - 各要素は {"key": "evt:...", "event": {...}} 形式のみ採用
    - key が文字列でない・"evt:" で始まらない・event が dict でない要素はスキップ
      （中継サーバーの応答が壊れていても例外を出さない）
    """
    if not isinstance(data, dict):
        return []
    items = data.get("events")
    if not isinstance(items, list):
        return []
    out = []
    for item in items:
        if not isinstance(item, dict):
            continue
        key = item.get("key")
        event = item.get("event")
        if not isinstance(key, str) or not key.startswith(KV_PREFIX):
            continue
        if not isinstance(event, dict):
            continue
        out.append((key, event))
    return out


def select_ack_keys(results, fail_counts, max_fails=MAX_FAILS) -> tuple:
    """処理結果から ACK すべきキーを選定する。

    Args:
        results: [(key, status), ...]  status は "done" | "skip" | "retry"
            - done : パイプライン完了（印刷/返信の個別失敗は含んでよい）→ ACK
            - skip : 処理対象外（非画像・処理済み等）→ ACK（再配送に意味がない）
            - retry: 一時失敗（画像DL失敗等）→ ACK しない（次回ポーリングで再試行）
        fail_counts: {key: 連続失敗回数} （呼び出し側が保持）
        max_fails: retry がこの回数に達したら諦めて ACK（永久リトライ防止）

    Returns:
        (ack_keys: list, new_fail_counts: dict)  ※ 非破壊
    """
    ack = []
    counts = dict(fail_counts) if isinstance(fail_counts, dict) else {}
    for key, status in results:
        if not isinstance(key, str):
            continue
        if status == "retry":
            n = counts.get(key, 0) + 1
            if n >= max_fails:
                ack.append(key)   # 諦めて ACK（ログは呼び出し側）
                counts.pop(key, None)
            else:
                counts[key] = n
        else:  # done / skip / 未知のstatusはACK扱い（滞留させない）
            ack.append(key)
            counts.pop(key, None)
    return ack, counts


def is_processed(processed_ids, message_id) -> bool:
    """messageId が処理済みリストに含まれるか。型不正でも例外なし。"""
    if not message_id or not isinstance(processed_ids, (list, tuple, set)):
        return False
    return message_id in processed_ids


def add_processed(processed_ids, message_id, max_size=PROCESSED_MAX) -> list:
    """処理済みリストへ messageId を追加した新しいリストを返す（非破壊・FIFO）。

    - 既存在なら変更なし
    - 上限超過時は古いものから捨てる（ローテーション）
    """
    base = list(processed_ids) if isinstance(processed_ids, (list, tuple)) else []
    if not message_id or message_id in base:
        return base
    base.append(message_id)
    if len(base) > max_size:
        base = base[-max_size:]
    return base


# ---------------------------------------------------------------------------
# HTTP I/O
# ---------------------------------------------------------------------------

def _headers(secret, extra=None):
    h = {
        "User-Agent": USER_AGENT,
        "Authorization": f"Bearer {secret}",
    }
    if extra:
        h.update(extra)
    return h


def _raise_for_http(e: urllib.error.HTTPError):
    if e.code == 401:
        raise RelayAuthError("中継サーバーの認証に失敗しました（このLINEアカウントが未登録、"
                             "または Channel Secret 不一致）")
    if e.code == 503:
        raise RelayUnavailableError("中継サーバーが未設定です（LINE_CHANNEL_SECRET 未投入）")
    raise RelayError(f"中継サーバーエラー (HTTP {e.code})")


def poll_events(relay_url, secret, timeout=10, ssl_ctx=None):
    """GET /poll。レスポンス JSON(dict) を返す。呼び出し側で parse_poll_response。"""
    url = relay_url.rstrip("/") + "/poll"
    req = urllib.request.Request(url, headers=_headers(secret))
    try:
        with urllib.request.urlopen(req, timeout=timeout, context=ssl_ctx) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        _raise_for_http(e)


def ack_events(relay_url, secret, keys, timeout=10, ssl_ctx=None) -> int:
    """POST /ack。削除件数を返す。keys が空なら何もしない。"""
    keys = [k for k in (keys or []) if isinstance(k, str) and k.startswith(KV_PREFIX)]
    if not keys:
        return 0
    url = relay_url.rstrip("/") + "/ack"
    payload = json.dumps({"keys": keys}).encode()
    req = urllib.request.Request(
        url, data=payload, method="POST",
        headers=_headers(secret, {"Content-Type": "application/json"}))
    try:
        with urllib.request.urlopen(req, timeout=timeout, context=ssl_ctx) as resp:
            data = json.loads(resp.read().decode("utf-8"))
            return int(data.get("deleted", 0))
    except urllib.error.HTTPError as e:
        _raise_for_http(e)


# ---------------------------------------------------------------------------
# 中継サーバーへのチャネル自己登録（v1.6.1）
# ---------------------------------------------------------------------------

REGISTER_TIMEOUT = 45   # 秒。Worker が LINE を 2 回呼び、LINE が Worker へ確認要求を送るため長め

_REGISTER_403_REASONS = ("token_invalid", "secret_mismatch")


def register_channel(relay_url, secret, access_token, timeout=REGISTER_TIMEOUT,
                     ssl_ctx=None) -> dict:
    """POST /register。このLINEアカウントを中継サーバーに登録する（何度呼んでも同じ結果）。

    Returns: {"legacy": bool}  legacy=True は管理者が設定済みの共通チャネル
    Raises:
      RelayRegisterError : 恒久的な拒否（reason 属性で理由）。再試行しても直らない
      RelayError         : 一時失敗（通信失敗・LINE 側の不調・確認が取れない）。間隔を空けて再試行可。
                           登録が中継側で確定済みかどうかは不明な場合がある（再登録は冪等で安全）
    例外文に Secret / Token は含めない。
    """
    url = relay_url.rstrip("/") + "/register"
    payload = json.dumps({"secret": secret, "accessToken": access_token}).encode()
    req = urllib.request.Request(
        url, data=payload, method="POST",
        headers={"User-Agent": USER_AGENT, "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout, context=ssl_ctx) as resp:
            data = json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        code = e.code
        reason = ""
        try:
            body = json.loads(e.read().decode("utf-8", errors="replace"))
            if isinstance(body, dict) and isinstance(body.get("error"), str):
                reason = body["error"]
        except Exception:
            reason = ""
        if code in (400, 413):
            raise RelayRegisterError("bad_format", "中継サーバーへの登録を拒否されました（形式が不正）")
        if code == 403:
            r = reason if reason in _REGISTER_403_REASONS else "token_invalid"
            raise RelayRegisterError(r, f"中継サーバーへの登録を拒否されました（{r}）")
        if code in (404, 405):
            raise RelayRegisterError("unsupported", "中継サーバーが自動登録に未対応です")
        if code == 507:
            raise RelayRegisterError("registry_full", "中継サーバーの登録数が上限です")
        raise RelayError(f"中継サーバーへの登録が一時的に失敗しました (HTTP {code})")
    except (urllib.error.URLError, OSError, ValueError) as e:
        # URLError の文言は宛先と OS エラーのみ（Secret/Token は含まない）
        raise RelayError(f"中継サーバーへの登録で通信エラー: {type(e).__name__}")
    if not isinstance(data, dict) or data.get("status") != "ok":
        raise RelayError("中継サーバーの登録応答が不正です")
    return {"legacy": bool(data.get("legacy"))}


class AuthRecovery:
    """/poll の認証失敗（401/503）からの自動登録の判断（純粋ロジック。時刻は引数で渡す）。

    - 初回の認証失敗 → すぐ登録を試す
    - 登録成功の直後 GRACE_SEC 秒間の 401 は中継側キャッシュの追随待ちとして静かに再試行
    - 登録成功後もなお 401 が続く → OK_RECHECK_SEC 毎に登録をやり直す（他の PC が Secret を
      更新した等）。その間の案内は呼び出し側のログ抑制に従う
    - 一時失敗 → backoff_seconds で間隔を空けて再試行（10→30→60→120→300秒）
    - 恒久的な拒否 → REJECT_COOLDOWN_SEC 毎にのみ再試行（設定を直して「起動」し直せば
      新しいワーカーで即やり直される）
    """

    GRACE_SEC = 30
    OK_RECHECK_SEC = 600
    REJECT_COOLDOWN_SEC = 1800

    def __init__(self):
        self.last_result = None     # None | "ok" | "legacy" | "transient" | RelayRegisterError.reason
        self.last_at = None
        self.transient_count = 0

    def should_register(self, now) -> bool:
        if self.last_result is None or self.last_at is None:
            return True
        elapsed = now - self.last_at
        if self.last_result in ("ok", "legacy"):
            return elapsed >= self.OK_RECHECK_SEC
        if self.last_result == "transient":
            return elapsed >= backoff_seconds(self.transient_count - 1)
        return elapsed >= self.REJECT_COOLDOWN_SEC

    def in_grace(self, now) -> bool:
        return (self.last_result == "ok" and self.last_at is not None
                and now - self.last_at < self.GRACE_SEC)

    def record(self, result, now):
        self.last_result = result
        self.last_at = now
        if result == "transient":
            self.transient_count += 1
        else:
            self.transient_count = 0

    def on_poll_ok(self):
        """poll が通った。一時失敗の記録だけ消す。

        成功/拒否の記録は消さない: 中継側のキャッシュが isolate 毎に違うと poll の成否が
        交互になり得るため、ここで消すと 401 の度に登録（= LINE の Webhook テスト。
        60回/時の上限あり）を連打してしまう。
        """
        if self.last_result == "transient":
            self.last_result = None
            self.last_at = None
            self.transient_count = 0
