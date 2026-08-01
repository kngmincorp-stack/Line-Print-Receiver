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

USER_AGENT = "LinePrintReceiver/1.2"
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
        raise RelayAuthError("中継サーバーの認証に失敗しました（Channel Secret 不一致）")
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
