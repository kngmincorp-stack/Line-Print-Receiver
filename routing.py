"""LINE Print Receiver - 振り分けコアロジック（純粋関数）

このモジュールは I/O（ネットワーク・ファイル・印刷・GUI）を一切行わない。
app.pyw から渡されたイベント/設定値のみで
「処理対象か / 保存先 / 印刷部数 / プリンター / 返信文」を決定する。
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
  B3. プリンター未設定・返信未設定でも 印刷→保存→返信計画が完走（v1.3.0で薬師丸機能は削除）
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
v1.2.0 営業時間外の返信繰り延べ — adversarial シナリオ列挙
===========================================================================

【過剰発火系】（送ってはいけない/キューに入れてはいけないのに実行するケース）
  C1. 返信文が空（職員アカウント想定）+ 営業時間外
      → "none"。キューにも入れない（Push枠を消費しない。ユーザー明示要望）
  C2. 返信文が空 + 営業時間内 → "none"
  C3. 返信文が空白のみ → "none"
  C4. 営業終了時刻ちょうど（18:00:00）→ 時間外扱い = "queue"（即時返信しない）
      （境界方針: 開始は含む・終了は含まない。9:00〜18:00 なら 9:00発は営業内、18:00発は営業外）
  C5. 曜日OFF日（日曜）の日中 → "queue"（時刻が営業時間帯でも曜日OFFなら時間外）
  C6. 営業時間内でも event timestamp から 50 秒超過（token失効）
      → "queue"（失効した replyToken で Reply API を呼ばない）
  C7. キューへの同一 (userId, 本文) の重複投入 → 集約され1件のまま（重複Pushしない）

【過小発火系】（送るべきなのに送らない/落とすケースの防止）
  C8. 営業開始時刻ちょうど（9:00:00）+ token新鮮 → "reply"（即時・無料）
  C9. 経過ちょうど 50 秒 → "reply"（境界は新鮮側。>50秒 で queue）
  C10. 日跨ぎ営業時間（22:00〜02:00）の深夜1時 → 前日開始の窓として営業中 = "reply"
  C11. event timestamp 欠落・不正 → "reply"
      （方針: Webhook 直受けでは timestamp は常に付与される。欠落時は新鮮とみなし
        無料の Reply を試行する。失敗してもログで検知でき、Push枠を浪費しない）
  C12. 負の経過時間（時計ずれで未来の timestamp）→ "reply"（新鮮扱い）
  C13. キュー滞留ちょうど7日 → 保持（破棄は「7日超」のみ）。7日+1秒 → 破棄
  C14. business_hours 設定が壊れていても例外なし（デフォルト 月-土 9:00-18:00 に補正）
===========================================================================
"""

from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Optional

# 祝日判定（v1.3.0）: jpholiday はオフライン動作・EXE同梱可。
# import 失敗時は「非祝日扱い」フォールバック（例外は出さない）
try:
    import jpholiday as _jpholiday
    HAS_JPHOLIDAY = True
except ImportError:
    _jpholiday = None
    HAS_JPHOLIDAY = False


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
    # v1.3.0 アカウント毎プリンター:
    printer_name: str = ""       # 解決済み（個別→全体）。"" = OSデフォルト（printing側）
    print_enabled: bool = True   # アカウント個別の印刷ON/OFF（未登録は常にTrue）
    # v1.5.0 アカウント毎の2台目プリンター（個別設定のみ。全体へのフォールバック無し）:
    printer_name_2: str = ""     # "" = 2台目なし


@dataclass(frozen=True)
class PipelinePlan:
    """空設定の組み合わせに対する各工程の実行可否。例外を出さないことが契約。

    v1.3.0 フロー変更: 工程順は 受信 → 印刷 → 保存 で終了。
    印刷失敗でも保存は必ず実行（画像消失防止が最優先）。
    """
    save_folder: str             # 保存先（"" = 呼び出し側フォールバック）
    copies: int
    do_print: bool               # 印刷工程を実行するか
    printer_name: str            # "" = OS デフォルトプリンター
    reply_message: Optional[str] # None = 返信工程スキップ
    printer_name_2: str = ""     # v1.5.0: 2台目プリンター（"" = なし）。各プリンターに copies 部ずつ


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
    v1.2.0: follow（友だち追加）イベントも記録対象に追加
    （友だち追加した時点で受信履歴に載り、登録ダイアログから選べる）。
    ただし記録のみで、印刷・保存・返信は classify_event が True の
    画像イベント以外では絶対に発火しない（品質ゲート維持）。

    - message / follow 以外（unfollow/postback 等）→ 記録しない
      （unfollow は「記録から削除せずログのみ」のためここでは False）
    - redelivery（再送）→ 記録もスキップ
    - source.userId 欠落（グループ発言等）→ 記録しない
    """
    if not isinstance(event, dict):
        return False
    if event.get("type") not in ("message", "follow"):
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


def extract_mark_as_read_token(event) -> str:
    """message イベントから markAsReadToken を安全に取り出す（v1.3.2 自動既読用）。

    LINE公式ドキュメント（Mark messages as read）+ line-openapi webhook.yml:
      - トークンは Webhook の message イベントの **message オブジェクト側**
        （event["message"]["markAsReadToken"]）に付与される
      - POST /v2/bot/chat/markAsRead に {"markAsReadToken": "..."} で
        そのメッセージ以前が全て既読になる。トークンに有効期限なし
      - 前提条件: LINE Official Account Manager の応答設定で「チャット」ON
        （チャットOFFの場合は自動的に既読になるためAPI自体が不要）

    - message イベント以外（follow等）→ ""（トークンは付与されない）
    - message 欠落・非dict・トークン欠落・非文字列・不正イベント → ""（例外なし）
    """
    if not isinstance(event, dict) or event.get("type") != "message":
        return ""
    message = event.get("message")
    if not isinstance(message, dict):
        return ""
    token = message.get("markAsReadToken")
    return token if isinstance(token, str) else ""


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


def coerce_bool(value, default=True) -> bool:
    """config 手編集耐性のある bool 変換（v1.3.0 print_enabled 用）。

    - bool → そのまま
    - 文字列 "false"/"0"/"no"/"off"（大小・前後空白無視）→ False、その他の非空文字列 → True
    - None / 空文字列 → default
    - 数値 → bool(値)
    - その他の型 → default
    """
    if isinstance(value, bool):
        return value
    if value is None:
        return default
    if isinstance(value, str):
        s = value.strip().lower()
        if not s:
            return default
        return s not in ("false", "0", "no", "off")
    if isinstance(value, (int, float)):
        return bool(value)
    return default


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
                    default_reply_message="",
                    default_printer_name="") -> RoutingDecision:
    """送信者 userId から (保存先, 印刷部数, 返信文, プリンター, 印刷可否) を決定する。

    登録アカウント:
        - 保存先: アカウント個別。空なら全体保存先へフォールバック → B1, B2
        - 部数:   アカウント個別を正規化。不正ならデフォルト部数 → B9
        - 返信文: アカウント個別のみ。空なら送らない（デフォルトを流用しない → A10）
        - プリンター(v1.3.0): アカウント個別 → 空なら全体設定 → それも空なら
          ""（= printing 側で OS デフォルトへフォールバック）。
          存在しないプリンター名でもここでは検証しない（印刷時に PrintError →
          ログのみで保存・返信は継続。E10）
        - 印刷可否(v1.3.0): アカウント個別の print_enabled（省略時 True）。
          全体の印刷ON/OFFとの合成は plan_pipeline が行う
    未登録:
        - 保存先: 全体保存先 / 部数: デフォルト部数 / 返信文: 全体デフォルト → B4
        - プリンター: 全体設定のみ（登録アカウントの個別設定が漏れない → E5）
        - 印刷可否: 常に True（全体スイッチのみに従う）

    【v1.3.0 アカウント毎プリンター adversarial シナリオ】
      過剰マッチ系:
        E1. 未登録者に登録アカウントの個別プリンターが適用されない
        E2. 印刷OFFアカウントで印刷が発火しない（全体ONでも）
        E3. print_enabled="false"（文字列）が True 扱いにならない（coerce_bool）
        E4. 全体印刷OFF時にアカウント個別ONでも印刷しない（マスタースイッチ優先）
        E5. plan_pipeline の printer_name 引数（旧経路）が decision の解決結果を
            上書きしない（decision が非空なら decision 優先）
      過小マッチ/欠落系:
        E6. アカウント個別プリンター空 → 全体設定へフォールバック
        E7. 個別・全体とも空 → ""（OSデフォルト。例外なし）
        E8. printer_name 非文字列（数値/None/dict）でも例外なし → "" 扱い
        E9. print_enabled 省略・None → True（印刷される。無言の印刷欠落防止）
        E10. 存在しないプリンター名 → routing はそのまま通す（印刷時エラーは
             ログのみ、保存・返信は継続 = printing/app 層の責務）
    """
    uid = normalize_user_id(user_id)
    account = find_account(accounts, uid)
    default_folder = _clean_text(default_save_folder)
    default_printer = _clean_text(default_printer_name)

    if account is not None:
        acc_folder = _clean_text(account.get("save_folder"))
        save_folder = acc_folder or default_folder  # → B1, B2
        copies = normalize_copies(account.get("copies"), fallback=default_copies)
        reply = resolve_reply(account.get("reply_message"))  # → A10
        acc_printer = _clean_text(account.get("printer_name"))  # 非文字列→"" → E8
        acc_printer_2 = _clean_text(account.get("printer_name_2"))  # v1.5.0（個別のみ）
        return RoutingDecision(
            user_id=uid,
            is_registered=True,
            account_name=_clean_text(account.get("display_name")),
            save_folder=save_folder,
            copies=copies,
            reply_message=reply,
            printer_name=acc_printer or default_printer,  # → E6, E7
            print_enabled=coerce_bool(account.get("print_enabled"), default=True),  # → E9
            printer_name_2=acc_printer_2,
        )

    return RoutingDecision(
        user_id=uid,
        is_registered=False,
        account_name="",
        save_folder=default_folder,  # 空でも例外なし → B11
        copies=normalize_copies(default_copies),
        reply_message=resolve_reply(default_reply_message),  # → B4
        printer_name=default_printer,  # 個別設定は漏れない → E1
        print_enabled=True,
    )


# ---------------------------------------------------------------------------
# パイプライン計画（空設定の全組み合わせ耐性）
# ---------------------------------------------------------------------------

def plan_pipeline(decision: RoutingDecision,
                  print_enabled=True,
                  printer_name="") -> PipelinePlan:
    """RoutingDecision と全体設定から、各工程の実行可否を決める。

    返信なし/プリンター未設定/保存先のみ 等、
    空設定のどの組み合わせでも例外を出さず妥当な計画を返す → B3
    - 工程順(v1.3.0): 受信 → 印刷 → 保存 で終了。印刷失敗でも保存は必ず実行
    - 印刷(v1.3.0): do_print = 全体スイッチ(print_enabled) AND アカウント個別
      (decision.print_enabled)。全体OFFなら個別ONでも印刷しない → E4。
      個別OFFでも保存・返信は通常どおり（印刷のみスキップ）→ E2
    - プリンター(v1.3.0): decision.printer_name（個別→全体解決済み）を優先し、
      空のときのみ printer_name 引数（後方互換の全体設定直渡し経路）を使用 → E5。
      どちらも空なら "" = OS デフォルトプリンター（printing 側でフォールバック）
      （実際にプリンターが存在しない場合は printing 側が例外→ログで完結）
    - 返信: decision.reply_message が None ならスキップ
    """
    return PipelinePlan(
        save_folder=decision.save_folder,
        copies=decision.copies,
        do_print=bool(print_enabled) and coerce_bool(decision.print_enabled, default=True),
        printer_name=decision.printer_name or _clean_text(printer_name),
        reply_message=decision.reply_message,
        printer_name_2=_clean_text(getattr(decision, "printer_name_2", "")),
    )


def build_print_targets(primary, secondary="", os_default_name=""):
    """印刷先プリンターの重複排除済みリスト（v1.5.0 複数プリンター印刷）。

    - primary:   1台目。"" = OSデフォルトプリンター（printing 側でフォールバック）
    - secondary: 2台目。"" = なし（OSデフォルト扱いにはしない = 二重印刷防止）
    - os_default_name: 呼び出し側が取得した OS デフォルトプリンター名（不明なら ""）。
      1台目が ""（OSデフォルト）で 2台目に同じ実機が選ばれていた場合の重複を検出する

    戻り値は印刷順の名前リスト（"" を含み得る）。同一プリンター（大小無視）は1回のみ。
    ここでプリンターの存在確認はしない（存在しなければ印刷時 PrintError → ログのみ）。

    【adversarial シナリオ】
      過剰マッチ系（同じ紙が2枚出てはいけない）:
        P1. 1台目と2台目が同名 → 1回のみ
        P2. 大小・前後空白のみ違う同名 → 1回のみ
        P3. 1台目 ""（OSデフォルト）+ 2台目 = OSデフォルトの実名 → 1回のみ（"" を保持）
        P4. 2台目 "" は「なし」であり OSデフォルトへの追加印刷にならない
        P5. 2台目が非文字列（None/数値）→ なし扱いで例外なし
      過小マッチ系（設定した2台目が黙って欠落してはいけない）:
        P6. 1台目 "A" + 2台目 "B" → ["A", "B"] の順
        P7. 1台目 ""（OSデフォルト）+ 2台目 "B"（OSデフォルト名不明）→ ["", "B"]
        P8. 1台目 "A" + 2台目 = OSデフォルト名（1台目とは別機）→ ["A", 既定名]
        P9. OSデフォルト名が取得不能("")でも 1台目 "" と 2台目 "B" が同一視されない
        P10. 1台目 "A"、2台目 "a " → 1回のみ（P2 と同じ根拠、順序は1台目）
    """
    targets = []
    seen = set()
    os_default = _clean_text(os_default_name).casefold()
    first = _clean_text(primary)
    seen.add(first.casefold() if first else os_default)  # "" は OS 既定名で代表（P3/P9）
    targets.append(first)
    second = _clean_text(secondary)
    if second:  # "" = なし → P4
        key = second.casefold()
        if key not in seen:  # P1/P2/P3/P10
            seen.add(key)
            targets.append(second)
    return targets


# ---------------------------------------------------------------------------
# 営業時間（v1.2.0）
# ---------------------------------------------------------------------------

DAY_KEYS = ["mon", "tue", "wed", "thu", "fri", "sat", "sun"]  # datetime.weekday() 順
DEFAULT_BH_START = "09:00"
DEFAULT_BH_END = "18:00"
REPLY_TOKEN_MAX_AGE_SEC = 50   # replyToken の実用寿命（LINE仕様は約1分。安全側に50秒）
PENDING_MAX_AGE_DAYS = 7       # 保留返信の破棄期限（これを「超えたら」破棄）


def default_business_hours() -> dict:
    """デフォルト営業時間: 月〜土 9:00-18:00、日曜休み。"""
    bh = {}
    for key in DAY_KEYS:
        bh[key] = {
            "open": key != "sun",
            "start": DEFAULT_BH_START,
            "end": DEFAULT_BH_END,
        }
    return bh


def _parse_hhmm(value):
    """"HH:MM" を 0〜1439 の分に変換。不正なら None。"""
    if not isinstance(value, str):
        return None
    parts = value.strip().split(":")
    if len(parts) != 2:
        return None
    try:
        h, m = int(parts[0]), int(parts[1])
    except ValueError:
        return None
    if not (0 <= h <= 23 and 0 <= m <= 59):
        return None
    return h * 60 + m


def normalize_business_hours(value) -> dict:
    """config の business_hours を完全な形に補正する（→ C14）。

    - 全体が dict でない → デフォルト（月-土 9:00-18:00）
    - 曜日エントリ欠落/非dict → その曜日はデフォルト
    - start/end が不正な時刻文字列 → デフォルト時刻に補正
      （「常に休業」側に倒すと返信キューが永久に流れないため、時刻のみ補正）
    """
    defaults = default_business_hours()
    if not isinstance(value, dict):
        return defaults
    out = {}
    for key in DAY_KEYS:
        d = value.get(key)
        base = defaults[key]
        if not isinstance(d, dict):
            out[key] = dict(base)
            continue
        start = d.get("start")
        end = d.get("end")
        out[key] = {
            "open": bool(d.get("open", base["open"])),
            "start": start if _parse_hhmm(start) is not None else DEFAULT_BH_START,
            "end": end if _parse_hhmm(end) is not None else DEFAULT_BH_END,
        }
    return out


def is_japanese_holiday(date_obj, is_holiday_fn=None) -> bool:
    """日本の祝日か（例外安全）。

    - is_holiday_fn 指定時はそれを使用（テストでの固定注入用 DI）
    - 未指定時は jpholiday（未導入なら常に False = 非祝日扱いフォールバック）
    - 判定関数が例外を投げても落とさず False（→ H4: 祝日誤判定より
      「祝日扱いで返信が止まる」方が事故として重いため非祝日側に倒す）
    """
    fn = is_holiday_fn
    if fn is None:
        if not HAS_JPHOLIDAY:
            return False
        fn = _jpholiday.is_holiday
    try:
        return bool(fn(date_obj))
    except Exception:
        return False


def is_business_open(now_dt: datetime, business_hours,
                     respond_on_holidays=True, is_holiday_fn=None) -> bool:
    """now_dt が営業時間内かを判定する。

    - 境界方針: 開始時刻は含む・終了時刻は含まない（9:00〜18:00 →
      9:00:00 は営業中、18:00:00 は営業外）→ C4, C8
    - 日跨ぎ（start > end、例 22:00〜02:00）に対応: 窓は「開始日の open フラグ」に
      属する。土曜 22:00〜02:00 なら日曜 1:00 も営業中（土曜の窓の続き）→ C10
    - start == end の日は営業なし扱い
    - 祝日(v1.3.0): respond_on_holidays=False のとき、日本の祝日は曜日設定に
      かかわらず休業扱い（→ 返信は翌営業日へ繰り延べ。保存・印刷は呼び出し側で
      即時実行のまま）。祝日判定は「窓の開始日」に対して行う（日跨ぎ窓は
      開始日が祝日なら翌日未明の部分も休業扱い → H6）。
      デフォルト True（祝日考慮なし）= 従来挙動・後方互換

    【v1.3.0 祝日 adversarial シナリオ】
      H1. 祝日+営業曜日+respond_on_holidays=False → 休業扱い（時間内でも queue）
      H2. 祝日+営業曜日+respond_on_holidays=True → 通常の曜日設定どおり営業
      H3. 非祝日は False 設定でも通常営業（過剰休業しない）
      H4. 祝日判定関数が例外を投げても落ちない（非祝日扱い）
      H5. 振替休日も祝日として扱われる（jpholiday が対応。注入テストで担保）
      H6. 日跨ぎ営業の開始日が祝日 → 翌日未明の窓も休業
      H7. 祝日休業中は保留返信キューも送信されない（keep のまま）
      H8. 引数省略時は従来挙動（祝日考慮なし）で後方互換
    """
    bh = normalize_business_hours(business_hours)
    t = now_dt.hour * 60 + now_dt.minute
    for offset in (0, 1):
        day = DAY_KEYS[(now_dt.weekday() - offset) % 7]
        d = bh[day]
        if not d["open"]:
            continue
        # 祝日は「窓の開始日」で判定（offset=1 は前日開始の日跨ぎ窓）
        if not respond_on_holidays:
            window_start_date = (now_dt - timedelta(days=offset)).date()
            if is_japanese_holiday(window_start_date, is_holiday_fn):
                continue  # → H1, H6
        s = _parse_hhmm(d["start"])
        e = _parse_hhmm(d["end"])
        if s is None or e is None or s == e:
            continue
        if offset == 0:
            if s < e:
                if s <= t < e:
                    return True
            else:  # 日跨ぎ: 当日は start〜24:00 の部分
                if t >= s:
                    return True
        else:      # 前日の日跨ぎ窓: 0:00〜end の部分
            if s > e and t < e:
                return True
    return False


def decide_reply_action(reply_message, now_dt: datetime, event_timestamp_ms,
                        business_hours,
                        token_max_age_sec=REPLY_TOKEN_MAX_AGE_SEC,
                        respond_on_holidays=True, is_holiday_fn=None,
                        last_reply_at=None, cooldown_minutes=0) -> str:
    """返信の扱いを決定する純粋関数。

    Returns:
        "none"  : 返信しない・キューにも入れない
                  （返信文が空 → C1-C3 / クールダウン中 → CD1, CD7。Push枠を消費しない）
        "reply" : Reply API で即時返信（営業時間内 + replyToken 新鮮。無料・無制限）
        "queue" : pending_replies へ永続キュー（営業時間外、または token 失効 → C4-C6）
                  → 営業時間内の毎分フラッシュで Push API 送信

    クールダウン（v1.3.1）:
        - last_reply_at（同一相手への最終返信時刻 ISO 文字列）から
          cooldown_minutes 未満なら "none"（キューにも入れない）
        - 営業時間判定より先に評価する（時間外受信でもクールダウン中なら
          キュー投入しない → CD7 の 17:59/18:01 境界）
        - cooldown_minutes=0（デフォルト）でクールダウンなし = 後方互換 → CD5

    timestamp の方針（C11, C12）:
        - event_timestamp_ms はLINEイベントの timestamp（ms epoch）
        - 欠落・不正 → 新鮮とみなし "reply"（無料の Reply を試行。失敗はログで検知）
        - 負の経過時間（時計ずれ）→ 新鮮扱い
    """
    if resolve_reply(reply_message) is None:
        return "none"
    if check_reply_cooldown(last_reply_at, now_dt, cooldown_minutes):
        return "none"  # クールダウン中（→ CD1, CD7）
    if not is_business_open(now_dt, business_hours,
                            respond_on_holidays=respond_on_holidays,
                            is_holiday_fn=is_holiday_fn):
        return "queue"
    try:
        ts = float(event_timestamp_ms) / 1000.0
    except (TypeError, ValueError):
        return "reply"  # timestamp 欠落 → 新鮮扱い（→ C11）
    age = now_dt.timestamp() - ts
    if age > token_max_age_sec:
        return "queue"  # token 失効 → キュー経由で Push（→ C6）
    return "reply"      # 負の age も新鮮扱い（→ C12）


# ---------------------------------------------------------------------------
# 営業時間連動の適応ポーリング間隔（v1.3.3）
#
# 目的: 3秒固定ポーリングだと中継 Durable Object が常駐し続け、無料枠の
# 稼働時間（13,000 GB-s/日）の約83%を消費する。営業時間外を60秒間隔に
# するとDOがアイドル退避でき、稼働時間を大幅に低減できる。
#
# 【adversarial シナリオ（PI1-PI7）】
#   PI1. 営業時間内 → 3秒
#   PI2. 営業時間外（夜間・日曜）→ 60秒
#   PI3. 境界: 開始ちょうど(9:00)→3秒 / 終了ちょうど(18:00)→60秒
#        （is_business_open の境界方針に従う）
#   PI4. 祝日 + 祝日対応OFF → 営業曜日の日中でも 60秒
#   PI5. 祝日 + 祝日対応ON → 3秒
#   PI6. 日跨ぎ営業（22:00〜02:00）の深夜1時 → 3秒（窓内）
#   PI7. business_hours 破損 → normalize でデフォルト補正して判定。
#        判定関数自体が万一例外を投げた場合は 3秒（安全側 = 受信を遅らせない。
#        「間隔が延びて画像が届かない」事故の方が枠消費より重大）
# ---------------------------------------------------------------------------

POLL_INTERVAL_OPEN_SEC = 3     # 営業時間内
POLL_INTERVAL_CLOSED_SEC = 60  # 営業時間外（夜間・休日の受信は最大約1分遅れ）


def poll_interval_seconds(now_dt: datetime, business_hours,
                          respond_on_holidays=True, is_holiday_fn=None) -> int:
    """現在時刻に応じたポーリング間隔（秒）を返す純粋関数。

    営業時間内 = 3秒 / 営業時間外（祝日設定含む）= 60秒。
    判定は既存 is_business_open を再利用（境界・日跨ぎ・祝日の方針も同一）。
    例外時は 3秒（安全側 → PI7）。
    """
    try:
        if is_business_open(now_dt, business_hours,
                            respond_on_holidays=respond_on_holidays,
                            is_holiday_fn=is_holiday_fn):
            return POLL_INTERVAL_OPEN_SEC
        return POLL_INTERVAL_CLOSED_SEC
    except Exception:
        return POLL_INTERVAL_OPEN_SEC


# ---------------------------------------------------------------------------
# 返信クールダウン（v1.3.1）
# 患者は複数枚送信が常態のため、同一相手へ一度返信したら一定時間は
# 返信を送らない（保存・印刷は全枚数実行）。
#
# 【adversarial シナリオ（CD1-CD9）】
#   CD1. 3枚連続受信 → 返信は1通のみ（2枚目以降は none。キューにも入れない）
#   CD2. 別人同士は互いに影響しない（履歴は userId 毎）
#   CD3. 境界: 経過がクールダウン未満 → 抑止 / ちょうど経過 → 解除（送る）
#   CD4. 再起動を跨いでも維持（履歴は JSON 永続化。dict ⇔ JSON 往復可能な形）
#   CD5. cooldown_minutes=0 → クールダウンなし（従来動作・後方互換）
#   CD6. クールダウン中でも保存・印刷は全実行（plan_pipeline は影響を受けない）
#   CD7. Push 送信成功後もクールダウン開始（17:59 即返信 → 18:01 受信(時間外)
#        → キュー投入もしない = 二重送信防止）
#   CD8. 返信失敗時は last_reply_at を更新しない（呼び出し側契約:
#        失敗したのに10分沈黙する事故防止）
#   CD9. config 非数値・範囲外でも例外なし（normalize_cooldown_minutes）
#
# 【時計ずれの方針】 last_reply_at が未来時刻（時計を戻した等）の場合は
#   「クールダウン外」扱い（余分な1通が出る方が、長時間の無言より軽微）
# ---------------------------------------------------------------------------

REPLY_COOLDOWN_DEFAULT_MIN = 10
REPLY_COOLDOWN_MAX_MIN = 120
REPLY_HISTORY_MAX = 500  # 履歴上限（超過時は最終返信が最も古い相手から削除）


def normalize_cooldown_minutes(value, fallback=REPLY_COOLDOWN_DEFAULT_MIN) -> int:
    """クールダウン分数を 0〜120 に正規化。非数値は fallback（それも不正なら10）→ CD9"""
    if isinstance(value, bool):
        value = None
    try:
        n = int(value)
    except (TypeError, ValueError):
        try:
            n = int(fallback)
        except (TypeError, ValueError):
            return REPLY_COOLDOWN_DEFAULT_MIN
    if n < 0:
        return 0
    if n > REPLY_COOLDOWN_MAX_MIN:
        return REPLY_COOLDOWN_MAX_MIN
    return n


def check_reply_cooldown(last_reply_iso, now_dt: datetime, cooldown_minutes) -> bool:
    """クールダウン中なら True（= 返信を抑止。キューにも入れない）。

    - cooldown_minutes <= 0 → 常に False（クールダウンなし → CD5）
    - last_reply_iso が None/不正 → False（履歴なし = 送ってよい）
    - 経過 < cooldown → True / ちょうど cooldown 経過 → False（解除 → CD3）
    - 未来時刻（時計ずれ）→ False（モジュール方針コメント参照）
    """
    minutes = normalize_cooldown_minutes(cooldown_minutes, fallback=0)
    if minutes <= 0:
        return False
    try:
        last = datetime.fromisoformat(str(last_reply_iso))
    except (TypeError, ValueError):
        return False
    elapsed = (now_dt - last).total_seconds()
    if elapsed < 0:
        return False  # 未来時刻 → クールダウン外
    return elapsed < minutes * 60


def update_reply_history(history, user_id, now_iso,
                         max_size=REPLY_HISTORY_MAX) -> dict:
    """返信履歴 {userId: last_reply_iso} を非破壊で更新した新しい辞書を返す。

    - userId 空・now_iso 非文字列は変更なし
    - 上限超過時は last_reply_at が最も古いエントリから削除（ローテーション → CD4）
    """
    base = {k: v for k, v in history.items()
            if isinstance(k, str) and isinstance(v, str)} \
        if isinstance(history, dict) else {}
    uid = normalize_user_id(user_id)
    if not uid or not isinstance(now_iso, str) or not now_iso:
        return base
    base[uid] = now_iso
    if len(base) > max_size:
        # ISO文字列は辞書順=時系列順。古い順に超過分を削除
        for old_uid, _ in sorted(base.items(), key=lambda kv: kv[1])[:len(base) - max_size]:
            del base[old_uid]
    return base


# ---------------------------------------------------------------------------
# 保留返信キュー（pending_replies）
# ---------------------------------------------------------------------------

def add_pending_reply(pending, user_id, message, received_iso) -> list:
    """保留返信キューへ追加した新しいリストを返す（非破壊）。

    - 同一 (userId, 本文) は集約して1件のまま（最初の受信日時を保持）→ C7
      夜間に同じ相手から複数枚届いても Push は1通
    - userId 空・本文空は追加しない（→ C1: 職員アカウントはここに到達しない設計だが二重防御）
    - pending が壊れていても例外なし
    """
    base = [p for p in pending if isinstance(p, dict)] if isinstance(pending, list) else []
    uid = normalize_user_id(user_id)
    msg = message if isinstance(message, str) else ""
    if not uid or not msg.strip():
        return base
    for p in base:
        if p.get("user_id") == uid and p.get("message") == msg:
            return base  # 集約（既存 = 最古の received を保持）
    return base + [{"user_id": uid, "message": msg,
                    "received": received_iso if isinstance(received_iso, str) else ""}]


def select_pending_to_send(pending, now_dt: datetime, business_hours,
                           max_age_days=PENDING_MAX_AGE_DAYS,
                           respond_on_holidays=True, is_holiday_fn=None) -> tuple:
    """保留返信キューから (送信対象, 破棄対象, 保持) に振り分ける（非破壊）。

    - 破棄: 受信から max_age_days を「超えた」もの（ちょうど7日は保持 → C13）、
      received 不正、userId/本文が空のエントリ
    - 送信: 営業時間内のときのみ。時間外は全て保持
    - 送信失敗分は呼び出し側が保持リストへ戻す（次回フラッシュでリトライ）
    """
    to_send, to_discard, keep = [], [], []
    items = [p for p in pending if isinstance(p, dict)] if isinstance(pending, list) else []
    open_now = is_business_open(now_dt, business_hours,
                                respond_on_holidays=respond_on_holidays,
                                is_holiday_fn=is_holiday_fn)
    for p in items:
        uid = normalize_user_id(p.get("user_id"))
        msg = p.get("message") if isinstance(p.get("message"), str) else ""
        if not uid or not msg.strip():
            to_discard.append(p)
            continue
        try:
            received = datetime.fromisoformat(str(p.get("received")))
        except (TypeError, ValueError):
            to_discard.append(p)  # 受信日時不明 → 滞留期限を判定できないため破棄
            continue
        if now_dt - received > timedelta(days=max_age_days):
            to_discard.append(p)  # 7日超は破棄（→ C13）
            continue
        if open_now:
            to_send.append(p)
        else:
            keep.append(p)
    return to_send, to_discard, keep


# ---------------------------------------------------------------------------
# 保存ファイルの1日後自動削除（v1.3.2 / Cloud Printer done_files.json 方式）
#
# ファイルの mtime には頼らない（移動で mtime が保持されるため）。
# 保存成功時に「保存日時」を saved_files.json に記録し、それを基準に判定する。
#
# 【adversarial シナリオ（AD1-AD9）】
#   AD1. 24時間±境界: 24h未満は残す / ちょうど24h経過で削除対象
#   AD2. チェックOFFアカウントのファイルは削除対象にならない（記録は保持）
#   AD3. 未登録者の保存分は記録しない（app側契約）。記録に残る「もはや
#        登録されていないuserId」のエントリは削除実行せず記録からのみ除去
#        （アカウント削除後の誤削除防止）
#   AD4. 後からONにした場合、過去の保存分（記録済み）も削除対象になる
#        （チェック状態に関わらず全登録アカウント分を記録しているため）
#   AD5. 記録破損（ts欠落・非数値・非dict値・全体非dict）でも例外なし
#   AD6. ファイルが既に存在しない → 削除実行せず記録だけ掃除（app側）
#   AD7. 記録は JSON 往復可能（再起動を跨いで確実に削除）
#   AD8. パスの大文字小文字違いは同一視（os.path.normcase で正規化）
#   AD9. 記録上限（5000件）超過時は最古から追い出し
#
# 【安全設計】削除はフルパス完全一致のファイルのみ。フォルダは絶対に削除しない
# （app 側で os.path.isfile 確認のうえ os.remove のみ使用）
# ---------------------------------------------------------------------------
import os as _os

AUTO_DELETE_AFTER_SEC = 24 * 3600
SAVED_FILES_MAX = 5000


def add_saved_file(saved_files, path, user_id, ts_epoch,
                   max_size=SAVED_FILES_MAX) -> dict:
    """保存記録 {normcaseパス: {ts, user_id}} を非破壊で更新した辞書を返す。

    - パスは os.path.normcase で正規化（大文字小文字違いを同一視 → AD8）
    - 上限超過時は ts が最古のエントリから削除（→ AD9）
    - path/user_id 空・ts 非数値は変更なし（例外なし）
    """
    base = {k: v for k, v in saved_files.items()
            if isinstance(k, str) and isinstance(v, dict)} \
        if isinstance(saved_files, dict) else {}
    uid = normalize_user_id(user_id)
    if not isinstance(path, str) or not path.strip() or not uid:
        return base
    try:
        ts = float(ts_epoch)
    except (TypeError, ValueError):
        return base
    base[_os.path.normcase(path)] = {"ts": ts, "user_id": uid}
    if len(base) > max_size:
        def _ts_of(item):
            try:
                return float(item[1].get("ts"))
            except (TypeError, ValueError):
                return 0.0
        for old_path, _ in sorted(base.items(), key=_ts_of)[:len(base) - max_size]:
            del base[old_path]
    return base


def select_files_to_delete(saved_files, accounts, now_epoch,
                           max_age_sec=AUTO_DELETE_AFTER_SEC) -> tuple:
    """自動削除の対象を選定する（非破壊）。

    Returns:
        (to_delete, to_forget)
        to_delete: [(path, user_id)] auto_delete_1day=ON の登録アカウントの
                   記録で、保存から max_age_sec 以上経過（ちょうど経過も含む → AD1）
        to_forget: [path] 削除は実行せず記録から除去すべきもの
                   （登録から消えた userId → AD3 / ts 不正 → AD5）
        上記以外（期限未達・チェックOFF）は保持（どちらにも含めない → AD2）
    """
    to_delete, to_forget = [], []
    if not isinstance(saved_files, dict):
        return to_delete, to_forget
    acc_list = accounts if isinstance(accounts, (list, tuple)) else []
    registered = {}
    for acc in acc_list:
        if isinstance(acc, dict):
            uid = normalize_user_id(acc.get("user_id"))
            if uid:
                registered[uid] = coerce_bool(acc.get("auto_delete_1day"), default=False)
    try:
        now = float(now_epoch)
    except (TypeError, ValueError):
        return to_delete, to_forget
    for path, info in saved_files.items():
        if not isinstance(path, str):
            continue
        if not isinstance(info, dict):
            to_forget.append(path)  # 破損 → 記録掃除（→ AD5）
            continue
        uid = normalize_user_id(info.get("user_id"))
        if not uid or uid not in registered:
            to_forget.append(path)  # 登録から消えた → 削除せず記録のみ除去（→ AD3）
            continue
        try:
            ts = float(info.get("ts"))
        except (TypeError, ValueError):
            to_forget.append(path)  # 保存日時不明 → 判定不能のため削除しない（→ AD5）
            continue
        if registered[uid] and now - ts >= max_age_sec:
            to_delete.append((path, uid))  # → AD1, AD4
        # 期限未達 / チェックOFF → 保持（→ AD2）
    return to_delete, to_forget


def remove_saved_entries(saved_files, paths) -> dict:
    """保存記録から指定パス群を除去した新しい辞書を返す（normcase同一視 → AD8）。"""
    base = {k: v for k, v in saved_files.items()} \
        if isinstance(saved_files, dict) else {}
    if not paths:
        return base
    targets = {_os.path.normcase(p) for p in paths if isinstance(p, str)}
    return {k: v for k, v in base.items()
            if not (isinstance(k, str) and _os.path.normcase(k) in targets)}


# ---------------------------------------------------------------------------
# 複数枚画像→1つのPDF統合（v1.4.0）
#
# 同一送信者（userId）から短時間に複数枚届いた画像を、受信順=ページ順の
# 1つのPDFへ統合する。グルーピングのキーは userId のみ（登録名ではない。
# 別userIdの同姓同名を誤統合すると医療事故リスクのため）。
#
# 設計（安全側の構え）:
#   - 画像は現行どおり受信毎に即保存・即印刷（このモジュールは関与しない）
#   - まとめ窓: 最後の画像受信から N 秒経過で確定（新着毎にタイマーリセット）
#   - グループ状態はメモリ内のみ（再起動で消えても画像は保存済み。
#     PDF化されないだけで、データロス経路を作らない）
#   - 確定処理はグループを辞書から原子的に取り出してから実行する（app側契約）。
#     取り出し後に同一userIdから新着が来ても「新グループ」になるため、
#     取りこぼし・二重統合が起きない（→ M1 レース）
#
# 【adversarial シナリオ（M1-M14）】
#   過剰統合系（統合すべきでないのに統合されるケースの防止）:
#     M1. 確定処理中に同一userIdから新着（レース）→ 確定側は取り出し済み
#         スナップショットのみを統合。新着は新グループ（二重統合・混入なし）
#     M2. 別userIdの interleave（A,B,Aの順）→ Aは2枚グループ、Bは単独。
#         Bの受信でAのタイマーはリセットされない（userId毎に独立）
#     M3. userId 空（グループ発言等で source.userId 欠落）→ グループ登録
#         しない（送信者を特定できない画像を誤って束ねない）
#     M4. 同一パスの二重登録（万一の再入）→ 1回だけ記録（同じ画像が
#         2ページになる事故防止）
#     M5. 窓境界: 経過が N 秒未満なら確定しない（N-1秒で新着が来れば
#         タイマーリセットで同一グループに入る = 早すぎる分割をしない）
#   過小統合/欠落系（統合すべきなのに分離・停止するケースの防止）:
#     M6. 窓境界: ちょうど N 秒経過で確定（>= 判定。永久に確定しない
#         「未満のみ」判定にしない）
#     M7. last_received が壊れている（非数値）→ 即確定側へ流す
#         （判定不能グループが永久滞留して統合されない事故防止。
#           画像は保存済みなので確定側で安全に処理できる）
#     M8. groups 全体が非dict / エントリが非dict → 例外なしで無視
#         （メモリ内状態の破損でポーリングスレッドを死なせない）
#     M9. 時計を戻された（経過が負）→ 確定しない（keep）。次の受信で
#         last_received が更新されれば正常軌道へ復帰。アプリ再起動でも解消
#     M10. 待ち秒数の config 不正値（範囲外・非数値・bool）→ 120 に正規化
#          （不正値で窓が 0秒/無限になり全画像が単独/永久保留になる事故防止）
#     M11. 1枚だけのグループも確定対象に含める（app側が2枚未満は
#          「現行どおり画像のまま」と判断。グループの掃除は確実に行う）
#   命名系:
#     M12. PDF名は1枚目のファイル名（現行命名規則）を踏襲し「_全N枚.pdf」を
#          付与（1枚目の msg_id 由来の一意性を引き継ぐ）
#     M13. 拡張子が無い/想定外のパスでも例外なし
#     M14. 出力先の衝突は app/pdf_merge 側の連番回避（_2, _3…）で解決
#   バックログ分割系（v1.4.0 レビュー反映）:
#     M15. PC停止（休業等）を挟んだバックログ一括処理では、実受信（登録時刻）が
#          数秒差でも「LINEイベントの送信時刻」が大きく離れていることがある。
#          イベント時刻差がまとめ待ち秒数を「超える」場合は既存グループを
#          即確定して新グループを開始（数日離れた別処方箋を1つのPDFに混合しない）
#     M16. イベント timestamp 欠損・破損（新着側/既存側とも）→ 分割しない
#          （現行挙動 = 登録時刻基準の窓判定のみにフォールバック）
#     M17. 境界: イベント時刻差がちょうど待ち秒数 → 分割しない（「超える」のみ。
#          通常運転の窓判定と競合して過剰分割しない）/ 負の差（順序逆転）も分割しない
#   拡張子フィルタ系（v1.4.0 レビュー反映）:
#     M18. まとめ対象は .jpg/.jpeg/.png のみ（大文字小文字無視）。
#          .gif/.webp 等はPDF化で1フレーム目以外が失われるため対象外 =
#          現行どおり画像のまま残す（データロス経路を作らない）
# ---------------------------------------------------------------------------

MERGEABLE_IMAGE_EXTS = (".jpg", ".jpeg", ".png")

MERGE_WAIT_DEFAULT_SEC = 120
MERGE_WAIT_MIN_SEC = 10
MERGE_WAIT_MAX_SEC = 600


def normalize_merge_wait_seconds(value, fallback=MERGE_WAIT_DEFAULT_SEC) -> int:
    """まとめ待ち秒数を 10〜600 に正規化。非数値・bool は fallback（→ M10）。

    範囲外は最寄りの境界へクランプ（10未満→10 / 600超→600）。
    fallback も不正なら 120。
    """
    if isinstance(value, bool):
        value = None
    try:
        n = int(value)
    except (TypeError, ValueError):
        try:
            n = int(fallback)
        except (TypeError, ValueError):
            return MERGE_WAIT_DEFAULT_SEC
    if n < MERGE_WAIT_MIN_SEC:
        return MERGE_WAIT_MIN_SEC
    if n > MERGE_WAIT_MAX_SEC:
        return MERGE_WAIT_MAX_SEC
    return n


def is_mergeable_image(path) -> bool:
    """PDFまとめの対象拡張子か（→ M18）。

    .jpg/.jpeg/.png のみ True（大文字小文字無視）。.gif/.webp 等の
    複数フレームを持ち得る形式はPDF化で残フレームが失われるため対象外
    （= 現行どおり画像のまま残す）。非文字列・拡張子なしは False。
    """
    if not isinstance(path, str):
        return False
    _stem, ext = _os.path.splitext(path)
    return ext.lower() in MERGEABLE_IMAGE_EXTS


def _sanitize_merge_groups(groups) -> dict:
    """まとめ窓グループの防御的コピー（破損エントリは棄却 → M8）。"""
    base = {}
    if isinstance(groups, dict):
        for k, v in groups.items():
            if isinstance(k, str) and isinstance(v, dict):
                base[k] = {"paths": list(v.get("paths") or []),
                           "last_received": v.get("last_received"),
                           "last_event_ts": v.get("last_event_ts")}
    return base


def _event_ts_seconds(event_ts_ms):
    """LINEイベント timestamp(ms) を秒(float)へ。欠損・破損・bool は None。"""
    if isinstance(event_ts_ms, bool):
        return None
    try:
        return float(event_ts_ms) / 1000.0
    except (TypeError, ValueError):
        return None


def add_to_merge_group(groups, user_id, saved_path, ts_epoch,
                       event_ts_ms=None) -> dict:
    """まとめ窓グループ {userId: {"paths": [...], "last_received": ts,
    "last_event_ts": sec|None}} を非破壊で更新した新しい辞書を返す。

    - paths は受信順=ページ順（append のみ）
    - 新着毎に last_received（登録時刻）を更新（タイマーリセット）
    - last_event_ts はLINEイベントの送信時刻（秒）。バックログ分割判定
      （split_backlog_group → M15）に使う。欠損・破損は None（→ M16）
    - userId 空 → 変更なし（→ M3）/ path 非文字列・空 → 変更なし
    - 同一パスの二重登録は1回だけ記録（→ M4）
    - ts 非数値 → 変更なし / groups 破損でも例外なし（→ M8）
    """
    base = _sanitize_merge_groups(groups)
    uid = normalize_user_id(user_id)
    if not uid or not isinstance(saved_path, str) or not saved_path.strip():
        return base
    try:
        ts = float(ts_epoch)
    except (TypeError, ValueError):
        return base
    group = base.get(uid) or {"paths": []}
    paths = [p for p in group.get("paths", []) if isinstance(p, str)]
    if saved_path not in paths:  # → M4
        paths.append(saved_path)
    base[uid] = {"paths": paths, "last_received": ts,
                 "last_event_ts": _event_ts_seconds(event_ts_ms)}
    return base


def split_backlog_group(groups, user_id, event_ts_ms, wait_seconds) -> tuple:
    """バックログ分割判定（→ M15-M17）: 新着画像のイベント送信時刻が既存
    グループの最終イベント時刻から「まとめ待ち秒数」を超えて離れている場合、
    既存グループを取り出して返す（呼び出し側が即確定する）。

    PC停止（休業・夜間）明けのバックログ一括処理では、登録時刻（time.time()）が
    数秒差でも送信は数時間〜数日離れていることがあり、登録時刻の窓判定だけでは
    別回の処方箋が1つのPDFに混合されるため。

    Returns:
        (new_groups, split_group_or_None)
        split あり: new_groups から該当userIdのグループを除去した辞書 + そのグループ
        split なし: (防御的コピー, None)

    - 分割は「超える」のみ（ちょうど待ち秒数差・負の差は分割しない → M17）
    - 新着側/既存側いずれかの timestamp 欠損・破損 → 分割しない
      （登録時刻基準の現行窓判定にフォールバック → M16）
    - userId 空・グループ不在・groups 破損でも例外なし（→ M8）
    """
    base = _sanitize_merge_groups(groups)
    uid = normalize_user_id(user_id)
    group = base.get(uid)
    if not uid or not isinstance(group, dict):
        return base, None
    new_ts = _event_ts_seconds(event_ts_ms)
    if new_ts is None:
        return base, None  # → M16
    try:
        prev_ts = float(group.get("last_event_ts"))
    except (TypeError, ValueError):
        return base, None  # → M16
    if new_ts - prev_ts > normalize_merge_wait_seconds(wait_seconds):
        del base[uid]
        return base, group  # → M15
    return base, None       # → M17


def select_groups_to_finalize(groups, now_epoch, wait_seconds) -> tuple:
    """確定すべきグループを選定する（非破壊）。

    Returns:
        (due, keep)
        due:  [(user_id, group_dict)] 最後の受信から wait_seconds 以上経過
              （ちょうど経過も確定 → M6）。last_received 不正も確定側（→ M7）
        keep: {userId: group} 窓が開いたまま（経過 < wait / 負の経過 → M9）

    呼び出し側（app）はロック内で keep を新しい状態として差し替えてから
    due を処理すること（レース防止 → M1）。
    """
    due, keep = [], {}
    if not isinstance(groups, dict):
        return due, keep
    try:
        now = float(now_epoch)
    except (TypeError, ValueError):
        return due, {k: v for k, v in groups.items()
                     if isinstance(k, str) and isinstance(v, dict)}
    wait = normalize_merge_wait_seconds(wait_seconds)
    for uid, group in groups.items():
        if not isinstance(uid, str) or not isinstance(group, dict):
            continue  # 破損エントリは棄却（→ M8。画像自体は保存済み）
        try:
            last = float(group.get("last_received"))
        except (TypeError, ValueError):
            due.append((uid, group))  # 判定不能 → 滞留させず確定側へ（→ M7）
            continue
        elapsed = now - last
        if elapsed >= wait:
            due.append((uid, group))  # → M6
        else:
            keep[uid] = group         # 負の経過も keep（→ M9）
    return due, keep


def build_pdf_filename(first_image_path, count) -> str:
    """統合PDFのファイル名を決定する（→ M12, M13）。

    1枚目の保存ファイル名（現行命名規則 LINE_名前_日時_msgid.ext）の
    拡張子を除いた部分に「_全N枚.pdf」を付与する。
    例: LINE_田中_20260803_120000_abcd1234.jpg + 3枚
        → LINE_田中_20260803_120000_abcd1234_全3枚.pdf
    """
    base = _os.path.basename(first_image_path) \
        if isinstance(first_image_path, str) else ""
    stem, _ext = _os.path.splitext(base)
    if not stem:
        stem = "LINE_merged"
    n = normalize_copies(count)  # 1未満・非数値→1（表示用の防御）
    return f"{stem}_全{n}枚.pdf"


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


# ---------------------------------------------------------------------------
# v1.6.0 アカウント追加ダイアログの名前検索（純粋関数）
# ---------------------------------------------------------------------------
# 【過剰マッチ系】S1 漢字→読み変換しない（やまだ≠山田） / S2 複数語は AND /
#   S3 語内の順序は保持（田中≠中田） / S4 濁点は無視しない（はた≠ハダ） /
#   S5 userId は前方一致のみ（途中一致しない） / S6 userId の前方一致は
#   SEARCH_UID_PREFIX_MIN 文字以上（全員が U 始まりなので "u" で全件ヒットさせない） /
#   S8 非文字列でも例外なし
# 【過小マッチ系】T1 ひらがな/カタカナ/半角カナ同一視 / T2 大文字小文字・全角英数 /
#   T3 表示名側の空白無視 / T4 検索語は空白（全角含む）区切りで AND /
#   T5 userId 前方一致（大小・全角も可） / T6 ゼロ幅文字などの書式文字を無視 /
#   T9 空・空白のみの検索語は全件

import unicodedata as _unicodedata

SEARCH_UID_PREFIX_MIN = 4  # "U" + 3文字。表示名が userId 先頭8文字の行を探す用途


def normalize_search_text(text) -> str:
    """照合用の正規化: NFKC → casefold → カタカナをひらがなへ → 空白・書式文字を除去。"""
    if not isinstance(text, str):
        return ""
    s = _unicodedata.normalize("NFKC", text).casefold()
    out = []
    for ch in s:
        if ch.isspace() or _unicodedata.category(ch) == "Cf":
            continue  # 空白（全角含む）・ゼロ幅文字/BOM 等
        code = ord(ch)
        if 0x30A1 <= code <= 0x30F6 or code in (0x30FD, 0x30FE):
            ch = chr(code - 0x60)  # ァ-ヶ → ぁ-ゖ、ヽヾ → ゝゞ
        out.append(ch)
    return "".join(out)


def split_search_terms(query) -> list:
    """検索語を空白（全角含む）で分割し、正規化済みの語のリストを返す（空語は除く）。"""
    if not isinstance(query, str):
        return []
    terms = []
    for raw in _unicodedata.normalize("NFKC", query).split():
        t = normalize_search_text(raw)
        if t:
            terms.append(t)
    return terms


def _term_hits(term, norm_name, norm_uid) -> bool:
    if term in norm_name:
        return True
    return (len(term) >= SEARCH_UID_PREFIX_MIN and bool(norm_uid)
            and norm_uid.startswith(term))


def match_sender(query, display_name, user_id) -> bool:
    """検索語が 表示名（部分一致）/ userId（前方一致）に当たるか。

    各語は「表示名の部分一致」または「userId の前方一致」のどちらかで当たればよく、
    全語が当たったとき True（AND）。空の検索語は全件 True。
    """
    terms = split_search_terms(query)
    if not terms:
        return True
    norm_name = normalize_search_text(display_name)
    norm_uid = normalize_search_text(user_id)
    return all(_term_hits(t, norm_name, norm_uid) for t in terms)


def build_history_rows(known_senders, registered_ids) -> list:
    """追加ダイアログの受信履歴一覧 [(user_id, display_name, last_received)] を作る。

    - 登録済み・空 userId（登録不能）は除外
    - 表示名が空/非文字列なら userId 先頭8文字、日時が非文字列なら ""（並べ替えで落ちない）
    - 新しい受信が上
    """
    ks = known_senders if isinstance(known_senders, dict) else {}
    registered = set(registered_ids or [])
    rows = []
    for uid, info in ks.items():
        if not isinstance(uid, str) or not uid.strip() or uid in registered:
            continue
        info = info if isinstance(info, dict) else {}
        name = _clean_text(info.get("display_name")) or uid[:8]
        last = _clean_text(info.get("last_received"))
        rows.append((uid, name, last))
    rows.sort(key=lambda r: r[2], reverse=True)
    return rows


WINDOW_SIZE_KEYS = ("main", "account_add", "account_edit")
WINDOW_SIZE_MAX = 20000  # これを超える値は壊れた値として捨てる


def _positive_int(value):
    """正の有限数なら int（小数は切り捨て）、それ以外は None。bool は数値扱いしない。"""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    if value != value or value in (float("inf"), float("-inf")):
        return None
    n = int(value)
    return n if n > 0 else None


def _size_pair(value):
    if not isinstance(value, (tuple, list)) or len(value) != 2:
        return None
    w, h = _positive_int(value[0]), _positive_int(value[1])
    return (w, h) if w and h else None


def normalize_window_size(value, default, minimum, screen=None) -> tuple:
    """保存値 {"width", "height"} を (w, h) に正規化する。

    - 項目なし・非数値・0以下 → default
    - 最小未満 → 最小へ、画面より大きい → 画面へ丸める（画面が最小より小さいときは最小を優先）
    - screen が不明なら上限なし
    """
    dw, dh = _size_pair(default) or (1, 1)
    mn = _size_pair(minimum) or (1, 1)
    if isinstance(value, dict):
        w, h = _positive_int(value.get("width")), _positive_int(value.get("height"))
    else:
        w = h = None
    if not w or not h:
        w, h = dw, dh
    scr = _size_pair(screen)
    if scr:
        w, h = min(w, scr[0]), min(h, scr[1])
    return max(w, mn[0]), max(h, mn[1])


def sanitize_window_sizes(value) -> dict:
    """config.json の window_sizes を、既知キーの正しい値だけに絞った新しい辞書で返す。"""
    out = {}
    if not isinstance(value, dict):
        return out
    for key in WINDOW_SIZE_KEYS:
        entry = value.get(key)
        if not isinstance(entry, dict):
            continue
        w, h = _positive_int(entry.get("width")), _positive_int(entry.get("height"))
        if w and h and w <= WINDOW_SIZE_MAX and h <= WINDOW_SIZE_MAX:
            out[key] = {"width": w, "height": h}
    return out


def should_record_window_size(state, viewable, width, height, minimum) -> bool:
    """閉じる/格納する時点のサイズを記憶してよいか。

    通常表示（state == "normal"）かつ表示中で、最小サイズ以上のときだけ True。
    最大化（zoomed）・最小化（iconic）・非表示（withdrawn / --autostart / トレイ格納）・
    1x1 などの値は記憶しない（前回の通常サイズを保つ）。
    """
    if state != "normal" or not viewable:
        return False
    w, h = _positive_int(width), _positive_int(height)
    if not w or not h:
        return False
    mn = _size_pair(minimum) or (1, 1)
    return w >= mn[0] and h >= mn[1]


WORK_AREA_MIN = (200, 150)  # これより狭い作業領域は取得失敗とみなして画面全体を使う


def _int_or_none(value):
    """有限の数なら int、それ以外は None（負や 0 も許す。座標用）。"""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    if value != value or value in (float("inf"), float("-inf")):
        return None
    return int(value)


def sanitize_work_area(rect, screen):
    """作業領域 (left, top, right, bottom) を検証して返す（v1.6.2）。

    - 画面サイズ（Tk の winfo_screenwidth/height）が分かれば、その内側に収める
      （OS と Tk で表示倍率の扱いが食い違って大きく返った場合の保険）
    - 取得失敗・異常値・極端に狭い値 → 画面全体 (0, 0, 画面幅, 画面高さ)
    - 画面も不明 → None（呼び出し側は上限なしとして扱う）
    """
    scr = _size_pair(screen)
    full = (0, 0, scr[0], scr[1]) if scr else None
    if not isinstance(rect, (tuple, list)) or len(rect) != 4:
        return full
    left, top, right, bottom = (_int_or_none(v) for v in rect)
    if None in (left, top, right, bottom):
        return full
    if scr:
        left, top = max(left, 0), max(top, 0)
        right, bottom = min(right, scr[0]), min(bottom, scr[1])
    if right - left < WORK_AREA_MIN[0] or bottom - top < WORK_AREA_MIN[1]:
        return full
    return (left, top, right, bottom)


def client_size_limit(work, reserve):
    """作業領域から、タイトルバーと枠の分（reserve）を引いた中身の最大サイズ。work が None なら None。"""
    if not isinstance(work, (tuple, list)) or len(work) != 4:
        return None
    rw, rh = _size_pair(reserve) or (0, 0)
    return (max(1, work[2] - work[0] - rw), max(1, work[3] - work[1] - rh))


def clamp_window_position(x, y, outer_w, outer_h, work):
    """窓（枠込みの大きさ）が作業領域からはみ出さない位置を返す。

    作業領域より大きい窓は左上を合わせる（タイトルバーを必ず掴める位置に置く）。
    work が None なら負の座標だけ 0 に直す。
    """
    x, y = _int_or_none(x) or 0, _int_or_none(y) or 0
    if not isinstance(work, (tuple, list)) or len(work) != 4:
        return max(x, 0), max(y, 0)
    left, top, right, bottom = work
    ow, oh = _positive_int(outer_w) or 1, _positive_int(outer_h) or 1
    x = max(min(x, right - ow), left)
    y = max(min(y, bottom - oh), top)
    return x, y


def scrollbars_needed(avail_w, avail_h, req_w, req_h, vbar_w, hbar_h):
    """中身 (req_w, req_h) を枠 (avail_w, avail_h) に表示するのに縦/横スクロールバーが要るか。

    片方のバーを出すと表示幅/高さがバーの分だけ減るので、もう片方の判定をやり直す。
    異常値（0 以下・非数値）は (False, False)（スクロールさせない＝従来どおりの表示）。
    """
    aw, ah = _positive_int(avail_w), _positive_int(avail_h)
    rw, rh = _positive_int(req_w) or 0, _positive_int(req_h) or 0
    vb, hb = _positive_int(vbar_w) or 0, _positive_int(hbar_h) or 0
    if not aw or not ah:
        return False, False
    need_v = rh > ah
    need_h = rw > aw - (vb if need_v else 0)
    if need_h and not need_v:
        need_v = rh > ah - hb
        if need_v:
            need_h = rw > aw - vb
    return need_v, need_h


def filter_history_rows(rows, query) -> list:
    """rows（build_history_rows の形）を検索語で絞り込む。順序は保持。"""
    terms = split_search_terms(query)
    if not terms:
        return list(rows)
    out = []
    for row in rows:
        norm_name = normalize_search_text(row[1])
        norm_uid = normalize_search_text(row[0])
        if all(_term_hits(t, norm_name, norm_uid) for t in terms):
            out.append(row)
    return out
