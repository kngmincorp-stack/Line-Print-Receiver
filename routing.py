"""LINE Print Receiver - 振り分けコアロジック（純粋関数）

このモジュールは I/O（ネットワーク・ファイル・印刷・GUI）を一切行わない。
app.pyw から渡されたイベント/設定値のみで
「処理対象か / 保存先 / 印刷部数 / 返信文 / 薬師丸送付要否」を決定する。
unit test（tests/test_routing.py）の対象。

===========================================================================
adversarial シナリオ列挙（feedback-adversarial-pre-ship 準拠）
===========================================================================

【過剰マッチ/過剰発火系】（誤って処理・返信・印刷が発火してはならないケース）
  A1. text メッセージ受信       → classify_event が False（返信・印刷とも発火しない）
  A2. sticker メッセージ受信    → False（スタンプで印刷されない）
  A3. video / audio / file      → False（画像以外のメディアで発火しない）
  A4. follow / unfollow / postback 等の非 message イベント → False
  A5. redelivery イベント（deliveryContext.isRedelivery=true）
      → False（Webhook 再送で二重印刷・二重返信しない）
  A6. 返信文が空文字 "" や空白のみ → reply_message=None
      （空メッセージの reply API 呼び出しを発生させない）
  A7. 登録 userId "U123" が存在しても "U1234" は前方一致で登録者扱いしない
      （完全一致のみ。登録外 userId に登録者の部数・保存先が適用されない）
  A8. userId の大文字小文字違い（"u..." vs "U..."）は別人として扱う
      （LINE userId は case-sensitive。誤マッチで他人の設定を適用しない）
  A9. message.id が欠落した image イベント → False（DL不能な幽霊イベントで発火しない）
  A10. 登録アカウントの返信文が空欄でも、全体デフォルト返信文を流用しない
      （「このアカウントには送らない」という設定意図を尊重）

【過小マッチ/欠落系】（設定が欠けていても止まらず、正しくフォールバックするケース）
  B1. 登録アカウントの保存先が "" → 全体（未登録用）保存先へフォールバック
  B2. 登録アカウントの保存先が空白のみ "  " → 同上（strip して判定）
  B3. 薬師丸用フォルダ未設定 → 薬師丸送付のみスキップ、保存・印刷・返信は完走
  B4. default_reply_message が "" → 未登録者へは返信しない。例外なし
  B5. userId 前後空白 " U123 " → strip して登録者と一致（登録者設定を適用）
  B6. 部数 0 → 1 に正規化
  B7. 部数 負数 → 1 に正規化
  B8. 部数が文字列 "2" → 2 として解釈（config 手編集耐性）
  B9. 部数が None / 非数値 → デフォルト部数へ、それも不正なら 1
  B10. accounts が空リスト / source に userId が無い → 未登録扱いで完走
  B11. 全保存先が空 → save_folder=""（呼び出し側が最終フォールバック先を使う）。例外なし

【部数 0・負数の方針】
  「最低 1 に正規化」を採用（スキップではない）。
  理由: 薬局受付用途では「画像は届いたのに印刷されない」無言の欠落事故の方が、
  1部余分に出るより重大。GUI 側も Spinbox 最小値 1 で 0 を入力させない。
===========================================================================
"""

from dataclasses import dataclass
from typing import Optional


# ---------------------------------------------------------------------------
# データ構造
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class RoutingDecision:
    """1画像あたりの処理決定。"""
    user_id: str                 # 正規化済み userId（"" の場合あり）
    is_registered: bool          # 登録アカウントか
    account_name: str            # 登録アカウントの表示名（未登録は ""）
    save_folder: str             # 保存先。"" = 未設定（呼び出し側で最終フォールバック）
    copies: int                  # 印刷部数。常に >= 1
    reply_message: Optional[str] # None = 返信しない（空文字は返さない）


@dataclass(frozen=True)
class PipelinePlan:
    """空設定の組み合わせに対する各工程の実行可否。例外を出さないことが契約。"""
    save_folder: str             # 保存先（"" = 呼び出し側フォールバック）
    copies: int
    do_print: bool               # 印刷工程を実行するか
    printer_name: str            # "" = OS デフォルトプリンター
    do_yakushimaru: bool         # 薬師丸用フォルダへコピーするか
    yakushimaru_folder: str
    reply_message: Optional[str] # None = 返信工程スキップ


# ---------------------------------------------------------------------------
# イベント種別判定
# ---------------------------------------------------------------------------

def classify_event(event) -> tuple:
    """イベントが「処理対象の画像メッセージ」かどうかを判定する。

    Returns:
        (True, "image")            処理対象
        (False, reason)            スキップ（reason は日本語ログ用）

    画像以外（text/sticker/video/audio/file/location...）、
    message 以外のイベント（follow/postback...）、redelivery、
    message.id 欠落は全て False。→ シナリオ A1-A5, A9
    """
    if not isinstance(event, dict):
        return (False, "不正なイベント形式")

    if event.get("type") != "message":
        return (False, f"messageイベントではない ({event.get('type')})")

    # Webhook 再送（redelivery）は二重印刷・二重返信防止のためスキップ → A5
    delivery_ctx = event.get("deliveryContext")
    if isinstance(delivery_ctx, dict) and delivery_ctx.get("isRedelivery"):
        return (False, "redelivery（再送）のためスキップ")

    message = event.get("message")
    if not isinstance(message, dict):
        return (False, "messageフィールドなし")

    msg_type = message.get("type")
    if msg_type != "image":
        return (False, f"画像以外 ({msg_type})")

    if not message.get("id"):
        return (False, "message.id 欠落")

    return (True, "image")


def should_record_sender(event) -> bool:
    """受信履歴（known_senders）へ記録すべきイベントかを判定する。

    画像以外の message イベント（text/sticker 等）でも記録は行う
    （登録ダイアログの「先に相手から画像/メッセージを受信」UXを成立させるため）。
    ただし記録のみで、印刷・保存・返信は classify_event が True の
    画像イベント以外では絶対に発火しない（品質ゲート維持）。

    - message イベント以外（follow/postback 等）→ 記録しない
    - redelivery（再送）→ 記録もスキップ
    - source.userId 欠落（グループ発言等）→ 記録しない
    """
    if not isinstance(event, dict):
        return False
    if event.get("type") != "message":
        return False
    delivery_ctx = event.get("deliveryContext")
    if isinstance(delivery_ctx, dict) and delivery_ctx.get("isRedelivery"):
        return False
    source = event.get("source")
    if not isinstance(source, dict):
        return False
    return bool(normalize_user_id(source.get("userId")))


def extract_event_fields(event) -> tuple:
    """イベントから (message_id, user_id, reply_token) を安全に取り出す。

    どのフィールドが欠けていても例外を出さない（"" を返す）。
    user_id は normalize_user_id 済みで返す。
    """
    if not isinstance(event, dict):
        return ("", "", "")
    message = event.get("message") or {}
    source = event.get("source") or {}
    msg_id = message.get("id") or "" if isinstance(message, dict) else ""
    user_id = normalize_user_id(source.get("userId") if isinstance(source, dict) else "")
    reply_token = event.get("replyToken") or ""
    return (msg_id, user_id, reply_token)


# ---------------------------------------------------------------------------
# 正規化ヘルパー
# ---------------------------------------------------------------------------

def normalize_user_id(user_id) -> str:
    """userId を正規化する。

    - 前後空白は除去（→ B5: config 手編集や貼り付けミス耐性）
    - 大文字小文字は変換しない（LINE userId は case-sensitive → A8）
    - 文字列以外は "" 扱い
    """
    if not isinstance(user_id, str):
        return ""
    return user_id.strip()


def normalize_copies(value, fallback=1) -> int:
    """部数を正規化する。

    方針（モジュール docstring 参照）: 0/負数/非数値は「最低1に正規化」。
    - int 変換可能ならその値、ただし 1 未満は 1 に切り上げ → B6, B7
    - 文字列 "2" は 2 として解釈 → B8
    - None/変換不能は fallback を再帰的に正規化（fallback も不正なら 1）→ B9
    - 上限 999（config 手編集での桁誤り事故防止）
    """
    if isinstance(value, bool):  # bool は int のサブクラスなので先に弾く
        value = None
    if value is None:
        value = fallback if fallback is not None and fallback != value else 1
        if isinstance(value, bool) or value is None:
            return 1
    try:
        n = int(value)
    except (TypeError, ValueError):
        try:
            n = int(fallback)
        except (TypeError, ValueError):
            return 1
    if n < 1:
        return 1
    if n > 999:
        return 999
    return n


def _clean_text(value) -> str:
    """文字列設定値の安全な取り出し（None・非文字列は ""）。"""
    if not isinstance(value, str):
        return ""
    return value.strip()


def resolve_reply(raw_reply) -> Optional[str]:
    """返信文を決定する。空欄・空白のみ・非文字列は None（返信しない）→ A6"""
    text = raw_reply if isinstance(raw_reply, str) else ""
    if not text.strip():
        return None
    return text


# ---------------------------------------------------------------------------
# アカウント検索
# ---------------------------------------------------------------------------

def find_account(accounts, user_id) -> Optional[dict]:
    """userId に完全一致する登録アカウントを返す。

    - 完全一致のみ（前方一致・部分一致で誤マッチしない → A7）
    - 比較前に両側を normalize_user_id（strip のみ）→ B5
    - case-sensitive → A8
    - accounts が None/非リストでも例外を出さない → B10
    """
    uid = normalize_user_id(user_id)
    if not uid or not isinstance(accounts, (list, tuple)):
        return None
    for acc in accounts:
        if not isinstance(acc, dict):
            continue
        if normalize_user_id(acc.get("user_id")) == uid:
            return acc
    return None


# ---------------------------------------------------------------------------
# 振り分け決定
# ---------------------------------------------------------------------------

def resolve_routing(user_id, accounts,
                    default_save_folder="",
                    default_copies=1,
                    default_reply_message="") -> RoutingDecision:
    """送信者 userId から (保存先, 印刷部数, 返信文) を決定する。

    登録アカウント:
        - 保存先: アカウント個別。空なら全体保存先へフォールバック → B1, B2
        - 部数:   アカウント個別を正規化。不正ならデフォルト部数 → B9
        - 返信文: アカウント個別のみ。空なら送らない（デフォルトを流用しない → A10）
    未登録:
        - 保存先: 全体保存先
        - 部数:   デフォルト部数
        - 返信文: 全体デフォルト返信文（空なら送らない → B4）
    """
    uid = normalize_user_id(user_id)
    account = find_account(accounts, uid)
    default_folder = _clean_text(default_save_folder)

    if account is not None:
        acc_folder = _clean_text(account.get("save_folder"))
        save_folder = acc_folder or default_folder  # → B1, B2
        copies = normalize_copies(account.get("copies"), fallback=default_copies)
        reply = resolve_reply(account.get("reply_message"))  # → A10
        return RoutingDecision(
            user_id=uid,
            is_registered=True,
            account_name=_clean_text(account.get("display_name")),
            save_folder=save_folder,
            copies=copies,
            reply_message=reply,
        )

    return RoutingDecision(
        user_id=uid,
        is_registered=False,
        account_name="",
        save_folder=default_folder,  # 空でも例外なし → B11
        copies=normalize_copies(default_copies),
        reply_message=resolve_reply(default_reply_message),  # → B4
    )


# ---------------------------------------------------------------------------
# パイプライン計画（空設定の全組み合わせ耐性）
# ---------------------------------------------------------------------------

def plan_pipeline(decision: RoutingDecision,
                  print_enabled=True,
                  printer_name="",
                  yakushimaru_folder="") -> PipelinePlan:
    """RoutingDecision と全体設定から、各工程の実行可否を決める。

    薬師丸なし/返信なし/プリンター未設定/保存先のみ 等、
    空設定のどの組み合わせでも例外を出さず妥当な計画を返す → B3
    - 印刷: print_enabled が偽なら実行しない。printer_name 空は
      「OS デフォルトプリンター」を意味し印刷自体はスキップしない
      （実際にプリンターが存在しない場合は printing 側が例外→ログで完結）
    - 薬師丸: フォルダ設定時のみ。印刷成否とは無関係に印刷工程の後で実施
    - 返信: decision.reply_message が None ならスキップ
    """
    yaku = _clean_text(yakushimaru_folder)
    return PipelinePlan(
        save_folder=decision.save_folder,
        copies=decision.copies,
        do_print=bool(print_enabled),
        printer_name=_clean_text(printer_name),
        do_yakushimaru=bool(yaku),
        yakushimaru_folder=yaku,
        reply_message=decision.reply_message,
    )


# ---------------------------------------------------------------------------
# 受信履歴（known_senders）更新
# ---------------------------------------------------------------------------

def update_known_senders(known_senders, user_id, display_name, timestamp_str) -> dict:
    """known_senders 辞書を非破壊で更新した新しい辞書を返す。

    - user_id が空なら変更なし（グループ発言等で userId が無いケース）
    - 既存エントリは display_name / last_received を更新
      （表示名取得に失敗した回では既存の表示名を保持する）
    """
    base = dict(known_senders) if isinstance(known_senders, dict) else {}
    uid = normalize_user_id(user_id)
    if not uid:
        return base
    prev = base.get(uid) if isinstance(base.get(uid), dict) else {}
    name = _clean_text(display_name) or _clean_text(prev.get("display_name")) or uid[:8]
    base[uid] = {
        "display_name": name,
        "last_received": _clean_text(timestamp_str),
    }
    return base
