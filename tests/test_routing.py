# -*- coding: utf-8 -*-
"""routing.py の unit test（feedback-adversarial-pre-ship 準拠）

routing.py 冒頭に列挙した adversarial シナリオ（過剰マッチ A1-A10 /
過小マッチ B1-B11）を全てテスト化する。印刷・LINE API はここでは扱わない
（純粋関数のみ。実プリンター・実LINE不要）。

実行: python -m pytest tests/ -v   （pytest が無ければ python -m unittest discover tests -v）
"""
import itertools
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import routing  # noqa: E402


def image_event(user_id="U1234567890abcdef", msg_id="MSG001",
                reply_token="RTOKEN", redelivery=False):
    ev = {
        "type": "message",
        "replyToken": reply_token,
        "source": {"type": "user", "userId": user_id},
        "message": {"type": "image", "id": msg_id},
    }
    if redelivery:
        ev["deliveryContext"] = {"isRedelivery": True}
    return ev


ACCOUNTS = [
    {"user_id": "U123", "display_name": "田中薬局", "copies": 3,
     "save_folder": "D:\\line\\tanaka", "reply_message": "受け付けました。"},
    {"user_id": "U999", "display_name": "空設定さん", "copies": 0,
     "save_folder": "", "reply_message": ""},
]


# ===========================================================================
# 過剰マッチ/過剰発火系（A1-A10）
# ===========================================================================
class TestOverMatch(unittest.TestCase):

    def test_A1_text_message_not_processed(self):
        """A1: text メッセージでは処理も返信も発火しない"""
        ev = image_event()
        ev["message"] = {"type": "text", "id": "MSG001", "text": "こんにちは"}
        ok, _ = routing.classify_event(ev)
        self.assertFalse(ok)

    def test_A2_sticker_not_printed(self):
        """A2: sticker で印刷されない"""
        ev = image_event()
        ev["message"] = {"type": "sticker", "id": "MSG001",
                         "packageId": "1", "stickerId": "2"}
        ok, _ = routing.classify_event(ev)
        self.assertFalse(ok)

    def test_A3_video_audio_file_not_processed(self):
        """A3: video/audio/file/location で発火しない"""
        for mtype in ("video", "audio", "file", "location"):
            ev = image_event()
            ev["message"] = {"type": mtype, "id": "MSG001"}
            ok, _ = routing.classify_event(ev)
            self.assertFalse(ok, f"{mtype} が処理対象になっている")

    def test_A4_non_message_events_not_processed(self):
        """A4: follow/unfollow/postback/join 等の非 message イベントで発火しない"""
        for etype in ("follow", "unfollow", "postback", "join", "leave",
                      "memberJoined", "beacon", "accountLink"):
            ev = {"type": etype, "source": {"type": "user", "userId": "U123"},
                  "replyToken": "RTOKEN"}
            ok, _ = routing.classify_event(ev)
            self.assertFalse(ok, f"{etype} が処理対象になっている")

    def test_A5_redelivery_not_double_printed(self):
        """A5: redelivery（Webhook再送）で二重印刷・二重返信しない"""
        ev = image_event(redelivery=True)
        ok, reason = routing.classify_event(ev)
        self.assertFalse(ok)
        self.assertIn("redelivery", reason)

    def test_A5b_redelivery_false_is_processed(self):
        """A5補: isRedelivery=false は通常処理される"""
        ev = image_event()
        ev["deliveryContext"] = {"isRedelivery": False}
        ok, _ = routing.classify_event(ev)
        self.assertTrue(ok)

    def test_A6_empty_reply_returns_none(self):
        """A6: 返信文が空文字/空白のみ → None（空メッセージAPI呼び出しを出さない）"""
        self.assertIsNone(routing.resolve_reply(""))
        self.assertIsNone(routing.resolve_reply("   "))
        self.assertIsNone(routing.resolve_reply("\n\t"))
        self.assertIsNone(routing.resolve_reply(None))
        self.assertEqual(routing.resolve_reply("OK"), "OK")

    def test_A7_no_prefix_match(self):
        """A7: U123 が登録済でも U1234 は登録者扱いしない（完全一致のみ）"""
        d = routing.resolve_routing("U1234", ACCOUNTS,
                                    default_save_folder="D:\\default",
                                    default_copies=1)
        self.assertFalse(d.is_registered)
        self.assertEqual(d.copies, 1)              # 登録者(3部)の部数が適用されない
        self.assertEqual(d.save_folder, "D:\\default")

    def test_A8_case_sensitive_user_id(self):
        """A8: userId の大文字小文字違いは別人扱い（誤マッチ防止）"""
        d = routing.resolve_routing("u123", ACCOUNTS, default_copies=1)
        self.assertFalse(d.is_registered)

    def test_A9_image_without_message_id(self):
        """A9: message.id 欠落の image イベントは処理しない"""
        ev = image_event()
        del ev["message"]["id"]
        ok, _ = routing.classify_event(ev)
        self.assertFalse(ok)

    def test_A10_registered_empty_reply_does_not_use_default(self):
        """A10: 登録アカウントの返信文が空でも全体デフォルト返信文を流用しない"""
        d = routing.resolve_routing("U999", ACCOUNTS,
                                    default_reply_message="デフォルト返信です")
        self.assertTrue(d.is_registered)
        self.assertIsNone(d.reply_message)

    def test_A_extra_malformed_events(self):
        """補: 不正形式イベント（dict以外/空dict/messageがdict以外）でも例外なし"""
        for bad in (None, "", 123, [], {}, {"type": "message"},
                    {"type": "message", "message": "not-a-dict"},
                    {"type": "message", "message": None}):
            ok, _ = routing.classify_event(bad)
            self.assertFalse(ok)


# ===========================================================================
# 過小マッチ/欠落系（B1-B11）
# ===========================================================================
class TestUnderMatch(unittest.TestCase):

    def test_B1_registered_empty_folder_falls_back(self):
        """B1: 登録アカウントの保存先が空 → 全体保存先へフォールバック"""
        d = routing.resolve_routing("U999", ACCOUNTS,
                                    default_save_folder="D:\\default")
        self.assertTrue(d.is_registered)
        self.assertEqual(d.save_folder, "D:\\default")

    def test_B2_whitespace_folder_falls_back(self):
        """B2: 保存先が空白のみでもフォールバック"""
        accounts = [{"user_id": "U1", "save_folder": "   ", "copies": 2}]
        d = routing.resolve_routing("U1", accounts,
                                    default_save_folder="D:\\default")
        self.assertEqual(d.save_folder, "D:\\default")

    def test_B3_minimal_settings_pipeline_completes(self):
        """B3: 最小設定でも 印刷→保存→返信 の計画は正常に生成される
        （v1.3.0 で薬師丸機能は削除済み）"""
        d = routing.resolve_routing("U123", ACCOUNTS, default_save_folder="D:\\d")
        plan = routing.plan_pipeline(d, print_enabled=True, printer_name="PR-1")
        self.assertTrue(plan.do_print)
        self.assertEqual(plan.copies, 3)
        self.assertEqual(plan.reply_message, "受け付けました。")

    def test_B4_empty_default_reply_no_exception(self):
        """B4: default_reply_message 空でも例外なし・返信なし"""
        d = routing.resolve_routing("Uunknown", ACCOUNTS,
                                    default_reply_message="")
        self.assertIsNone(d.reply_message)

    def test_B5_user_id_whitespace_stripped(self):
        """B5: userId 前後空白は strip して登録者一致"""
        d = routing.resolve_routing("  U123  ", ACCOUNTS)
        self.assertTrue(d.is_registered)
        self.assertEqual(d.copies, 3)

    def test_B6_copies_zero_normalized_to_one(self):
        """B6: 部数 0 → 1 に正規化（方針: 最低1。スキップしない）"""
        self.assertEqual(routing.normalize_copies(0), 1)
        # U999 は copies=0 登録 → fallback(default)へ、default=1
        d = routing.resolve_routing("U999", ACCOUNTS, default_copies=1)
        self.assertGreaterEqual(d.copies, 1)

    def test_B7_negative_copies_normalized(self):
        """B7: 負数 → 1"""
        self.assertEqual(routing.normalize_copies(-3), 1)
        self.assertEqual(routing.normalize_copies(-100), 1)

    def test_B8_string_copies_parsed(self):
        """B8: 文字列 "2" → 2（config 手編集耐性）"""
        self.assertEqual(routing.normalize_copies("2"), 2)
        accounts = [{"user_id": "U1", "copies": "5"}]
        d = routing.resolve_routing("U1", accounts)
        self.assertEqual(d.copies, 5)

    def test_B9_invalid_copies_fallback(self):
        """B9: None/非数値 → デフォルト部数、それも不正なら 1"""
        self.assertEqual(routing.normalize_copies(None, fallback=4), 4)
        self.assertEqual(routing.normalize_copies("abc", fallback=2), 2)
        self.assertEqual(routing.normalize_copies("abc", fallback="xyz"), 1)
        self.assertEqual(routing.normalize_copies(None, fallback=None), 1)
        self.assertEqual(routing.normalize_copies(True), 1)   # bool は不正扱い
        self.assertEqual(routing.normalize_copies(1000), 999) # 上限クリップ

    def test_B10_empty_accounts_and_missing_user_id(self):
        """B10: accounts 空 / userId 無しでも未登録として完走"""
        d = routing.resolve_routing("", [], default_save_folder="D:\\d",
                                    default_copies=2, default_reply_message="r")
        self.assertFalse(d.is_registered)
        self.assertEqual(d.copies, 2)
        # accounts が None でも例外なし
        d2 = routing.resolve_routing("U123", None, default_copies=1)
        self.assertFalse(d2.is_registered)
        # source 欠落イベントからの抽出も例外なし
        msg_id, uid, tok = routing.extract_event_fields(
            {"type": "message", "message": {"type": "image", "id": "M1"}})
        self.assertEqual(msg_id, "M1")
        self.assertEqual(uid, "")

    def test_B11_all_folders_empty_no_exception(self):
        """B11: 全保存先が空 → save_folder=""（例外なし。呼び出し側フォールバック）"""
        d = routing.resolve_routing("Uunknown", [], default_save_folder="")
        self.assertEqual(d.save_folder, "")
        self.assertEqual(d.copies, 1)


# ===========================================================================
# 空設定の全組み合わせ（品質ゲート: 例外が出ないこと）
# ===========================================================================
class TestEmptyConfigCombinations(unittest.TestCase):

    def test_all_empty_combinations_no_exception(self):
        """返信/プリンター/保存先/print_enabled/登録有無の全組み合わせで例外なし"""
        reply_opts = ["", "ありがとうございます"]
        printer_opts = ["", "Canon XX"]
        folder_opts = ["", "D:\\save"]
        print_opts = [True, False]
        account_opts = [[], ACCOUNTS]
        user_opts = ["", "U123", "Uunknown"]

        count = 0
        for rep, prn, fol, pen, accs, uid in itertools.product(
                reply_opts, printer_opts, folder_opts,
                print_opts, account_opts, user_opts):
            d = routing.resolve_routing(uid, accs,
                                        default_save_folder=fol,
                                        default_copies=1,
                                        default_reply_message=rep)
            plan = routing.plan_pipeline(d, print_enabled=pen,
                                         printer_name=prn)
            # 不変条件
            self.assertGreaterEqual(plan.copies, 1)
            self.assertEqual(plan.do_print, pen)
            if plan.reply_message is not None:
                self.assertTrue(plan.reply_message.strip())
            count += 1
        self.assertEqual(count, 2 * 2 * 2 * 2 * 2 * 3)


# ===========================================================================
# 受信履歴の記録範囲（レビュー指摘#1: 非画像messageでも記録のみ行う）
# ===========================================================================
class TestShouldRecordSender(unittest.TestCase):

    def _text_event(self, **kw):
        ev = image_event(**{k: v for k, v in kw.items() if k != "no_user"})
        ev["message"] = {"type": "text", "id": "MSG001", "text": "こんにちは"}
        if kw.get("no_user"):
            ev["source"] = {"type": "group", "groupId": "G1"}
        return ev

    def test_text_message_is_recorded(self):
        """text メッセージ → 受信履歴には記録される"""
        self.assertTrue(routing.should_record_sender(self._text_event()))

    def test_text_message_still_never_prints_or_replies(self):
        """text は記録されても classify は False（印刷・保存・返信の計画は生成されない）"""
        ev = self._text_event()
        ok, _ = routing.classify_event(ev)
        self.assertFalse(ok)
        # 記録可否と処理可否は独立: 記録=True でも処理パイプラインには入らない
        self.assertTrue(routing.should_record_sender(ev))

    def test_sticker_recorded_but_not_processed(self):
        """sticker も記録のみ。処理は発火しない"""
        ev = image_event()
        ev["message"] = {"type": "sticker", "id": "M1", "packageId": "1", "stickerId": "2"}
        self.assertTrue(routing.should_record_sender(ev))
        ok, _ = routing.classify_event(ev)
        self.assertFalse(ok)

    def test_image_event_recorded(self):
        """画像イベントも記録対象（従来どおり）"""
        self.assertTrue(routing.should_record_sender(image_event()))

    def test_redelivery_not_recorded(self):
        """redelivery は記録もスキップ"""
        ev = self._text_event()
        ev["deliveryContext"] = {"isRedelivery": True}
        self.assertFalse(routing.should_record_sender(ev))
        self.assertFalse(routing.should_record_sender(image_event(redelivery=True)))

    def test_missing_user_id_not_recorded(self):
        """userId 欠落（グループ発言等）は記録しない"""
        self.assertFalse(routing.should_record_sender(self._text_event(no_user=True)))
        ev = self._text_event()
        del ev["source"]
        self.assertFalse(routing.should_record_sender(ev))

    def test_non_recordable_events_not_recorded(self):
        """unfollow/postback 等は記録しない（follow は v1.2.0 で記録対象化）"""
        for etype in ("unfollow", "postback", "join", "leave", "beacon"):
            ev = {"type": etype, "source": {"type": "user", "userId": "U123"}}
            self.assertFalse(routing.should_record_sender(ev), etype)

    def test_follow_event_recorded_but_never_processed(self):
        """v1.2.0: follow は記録対象。ただし印刷・保存・返信は絶対発火しない"""
        ev = {"type": "follow", "replyToken": "RT",
              "source": {"type": "user", "userId": "U123"}}
        self.assertTrue(routing.should_record_sender(ev))
        ok, _ = routing.classify_event(ev)
        self.assertFalse(ok)  # 処理パイプラインには入らない
        # userId 欠落の follow は記録もしない
        ev2 = {"type": "follow", "source": {}}
        self.assertFalse(routing.should_record_sender(ev2))

    def test_malformed_events_no_exception(self):
        """不正形式でも例外なし・記録しない"""
        for bad in (None, "", 123, [], {}, {"type": "message"},
                    {"type": "message", "source": "not-a-dict"}):
            self.assertFalse(routing.should_record_sender(bad))


# ===========================================================================
# 正常系・受信履歴
# ===========================================================================
class TestHappyPathAndSenders(unittest.TestCase):

    def test_registered_account_full_settings(self):
        """登録アカウント: 個別の部数・保存先・返信文が適用される"""
        d = routing.resolve_routing("U123", ACCOUNTS,
                                    default_save_folder="D:\\default",
                                    default_copies=1,
                                    default_reply_message="デフォルト")
        self.assertTrue(d.is_registered)
        self.assertEqual(d.account_name, "田中薬局")
        self.assertEqual(d.save_folder, "D:\\line\\tanaka")
        self.assertEqual(d.copies, 3)
        self.assertEqual(d.reply_message, "受け付けました。")

    def test_unregistered_uses_defaults(self):
        """未登録: 全体設定のデフォルトが適用される"""
        d = routing.resolve_routing("Uxxx", ACCOUNTS,
                                    default_save_folder="D:\\default",
                                    default_copies=2,
                                    default_reply_message="受領しました")
        self.assertFalse(d.is_registered)
        self.assertEqual(d.save_folder, "D:\\default")
        self.assertEqual(d.copies, 2)
        self.assertEqual(d.reply_message, "受領しました")

    def test_classify_valid_image(self):
        ok, reason = routing.classify_event(image_event())
        self.assertTrue(ok)
        self.assertEqual(reason, "image")

    def test_extract_event_fields(self):
        msg_id, uid, tok = routing.extract_event_fields(image_event())
        self.assertEqual(msg_id, "MSG001")
        self.assertEqual(uid, "U1234567890abcdef")
        self.assertEqual(tok, "RTOKEN")

    def test_update_known_senders_new_and_existing(self):
        ks = {}
        ks = routing.update_known_senders(ks, "U1", "太郎", "2026-07-31 10:00:00")
        self.assertEqual(ks["U1"]["display_name"], "太郎")
        # 表示名取得失敗（""）の回では既存表示名を保持
        ks = routing.update_known_senders(ks, "U1", "", "2026-07-31 11:00:00")
        self.assertEqual(ks["U1"]["display_name"], "太郎")
        self.assertEqual(ks["U1"]["last_received"], "2026-07-31 11:00:00")
        # userId 空は変更なし・例外なし
        ks2 = routing.update_known_senders(ks, "", "X", "t")
        self.assertEqual(ks2, ks)
        # known_senders が dict 以外でも例外なし
        ks3 = routing.update_known_senders(None, "U2", "", "t")
        self.assertEqual(ks3["U2"]["display_name"], "U2"[:8])

    def test_group_source_without_user_id(self):
        """グループ発言等で userId が無い → 未登録扱い・デフォルト部数"""
        ev = image_event()
        ev["source"] = {"type": "group", "groupId": "G123"}
        msg_id, uid, tok = routing.extract_event_fields(ev)
        self.assertEqual(uid, "")
        d = routing.resolve_routing(uid, ACCOUNTS, default_copies=2)
        self.assertFalse(d.is_registered)
        self.assertEqual(d.copies, 2)


# ===========================================================================
# v1.2.0 営業時間（is_business_open / normalize_business_hours）
# ===========================================================================
from datetime import datetime, timedelta  # noqa: E402

# 2026-07-27(月) 〜 2026-08-02(日) を基準週として使用
MON = datetime(2026, 7, 27)   # 月曜
SAT = datetime(2026, 8, 1)    # 土曜
SUN = datetime(2026, 8, 2)    # 日曜

DEFAULT_BH = routing.default_business_hours()


def at(base, h, m=0, s=0):
    return base.replace(hour=h, minute=m, second=s)


class TestBusinessHours(unittest.TestCase):

    def test_default_shape(self):
        """デフォルト: 月-土 9:00-18:00 営業、日曜休み"""
        bh = routing.default_business_hours()
        for key in ("mon", "tue", "wed", "thu", "fri", "sat"):
            self.assertTrue(bh[key]["open"], key)
        self.assertFalse(bh["sun"]["open"])

    def test_open_during_hours(self):
        self.assertTrue(routing.is_business_open(at(MON, 10, 30), DEFAULT_BH))

    def test_C8_start_boundary_inclusive(self):
        """C8: 開始時刻ちょうど（9:00:00）は営業中"""
        self.assertTrue(routing.is_business_open(at(MON, 9, 0, 0), DEFAULT_BH))
        self.assertFalse(routing.is_business_open(at(MON, 8, 59, 59), DEFAULT_BH))

    def test_C4_end_boundary_exclusive(self):
        """C4: 終了時刻ちょうど（18:00:00）は営業外"""
        self.assertFalse(routing.is_business_open(at(MON, 18, 0, 0), DEFAULT_BH))
        self.assertTrue(routing.is_business_open(at(MON, 17, 59), DEFAULT_BH))

    def test_C5_closed_day(self):
        """C5: 曜日OFF（日曜）は日中でも営業外"""
        self.assertFalse(routing.is_business_open(at(SUN, 10, 0), DEFAULT_BH))

    def test_C10_overnight_hours(self):
        """C10: 日跨ぎ営業（土 22:00〜02:00）"""
        bh = routing.default_business_hours()
        bh["sat"] = {"open": True, "start": "22:00", "end": "02:00"}
        bh["sun"]["open"] = False
        self.assertTrue(routing.is_business_open(at(SAT, 23, 0), bh))   # 当日夜
        self.assertTrue(routing.is_business_open(at(SUN, 1, 0), bh))    # 翌日未明（前日窓）
        self.assertFalse(routing.is_business_open(at(SUN, 2, 0), bh))   # 終了ちょうど→外
        self.assertFalse(routing.is_business_open(at(SUN, 3, 0), bh))
        self.assertFalse(routing.is_business_open(at(SAT, 21, 59), bh))
        # 日曜自体の営業フラグOFFでも土曜の窓は日曜未明に有効（窓は開始日に属する）

    def test_C14_malformed_config_no_exception(self):
        """C14: 壊れた設定でも例外なし・デフォルトに補正"""
        for bad in (None, "", 123, [], {"mon": "x"}, {"mon": {"start": "25:99"}},
                    {"mon": {"open": True, "start": "abc", "end": None}}):
            bh = routing.normalize_business_hours(bad)
            for key in routing.DAY_KEYS:
                self.assertIn(key, bh)
                self.assertIsNotNone(routing._parse_hhmm(bh[key]["start"]))
                self.assertIsNotNone(routing._parse_hhmm(bh[key]["end"]))
            # 判定も例外なく実行できる
            routing.is_business_open(at(MON, 10, 0), bad)

    def test_zero_length_day_closed(self):
        """start == end の日は営業なし扱い"""
        bh = routing.default_business_hours()
        bh["mon"] = {"open": True, "start": "09:00", "end": "09:00"}
        self.assertFalse(routing.is_business_open(at(MON, 9, 0), bh))

    def test_parse_hhmm(self):
        self.assertEqual(routing._parse_hhmm("09:00"), 540)
        self.assertEqual(routing._parse_hhmm("00:00"), 0)
        self.assertEqual(routing._parse_hhmm("23:59"), 1439)
        for bad in ("24:00", "9", "9:60", "", None, 900, "ab:cd", "9:0:0"):
            self.assertIsNone(routing._parse_hhmm(bad), repr(bad))


# ===========================================================================
# v1.2.0 返信アクション決定（decide_reply_action）
# ===========================================================================
class TestDecideReplyAction(unittest.TestCase):

    def _ts(self, dt, age_sec=0):
        """dt 時点から age_sec 前のイベント timestamp(ms) を返す"""
        return int((dt.timestamp() - age_sec) * 1000)

    # --- 過剰発火系 ---
    def test_C1_empty_reply_after_hours_is_none_not_queued(self):
        """C1: 返信文空 + 時間外 → none（キューにも入れない = Push枠を消費しない）"""
        now = at(MON, 22, 0)
        self.assertEqual(
            routing.decide_reply_action("", now, self._ts(now), DEFAULT_BH), "none")
        self.assertEqual(
            routing.decide_reply_action(None, now, self._ts(now), DEFAULT_BH), "none")

    def test_C2_C3_empty_reply_during_hours(self):
        """C2/C3: 返信文空・空白のみ → none（時間内でも）"""
        now = at(MON, 10, 0)
        self.assertEqual(
            routing.decide_reply_action("", now, self._ts(now), DEFAULT_BH), "none")
        self.assertEqual(
            routing.decide_reply_action("   \n", now, self._ts(now), DEFAULT_BH), "none")

    def test_C4_at_closing_time_queues(self):
        """C4: 営業終了ちょうど18:00 → queue（即時返信しない）"""
        now = at(MON, 18, 0, 0)
        self.assertEqual(
            routing.decide_reply_action("返信", now, self._ts(now), DEFAULT_BH), "queue")

    def test_C5_closed_day_daytime_queues(self):
        """C5: 曜日OFF日（日曜）の日中 → queue"""
        now = at(SUN, 10, 0)
        self.assertEqual(
            routing.decide_reply_action("返信", now, self._ts(now), DEFAULT_BH), "queue")

    def test_C6_stale_token_queues(self):
        """C6: 時間内でも51秒経過（token失効）→ queue"""
        now = at(MON, 10, 0)
        self.assertEqual(
            routing.decide_reply_action("返信", now, self._ts(now, 51), DEFAULT_BH),
            "queue")

    # --- 過小発火系 ---
    def test_C8_at_opening_time_replies(self):
        """C8: 営業開始ちょうど9:00 + 新鮮token → reply"""
        now = at(MON, 9, 0, 0)
        self.assertEqual(
            routing.decide_reply_action("返信", now, self._ts(now), DEFAULT_BH), "reply")

    def test_C9_exactly_50s_still_fresh(self):
        """C9: 経過ちょうど50秒 → reply（境界は新鮮側）"""
        now = at(MON, 10, 0)
        self.assertEqual(
            routing.decide_reply_action("返信", now, self._ts(now, 50), DEFAULT_BH),
            "reply")

    def test_C10_overnight_open_replies(self):
        """C10: 日跨ぎ営業の深夜1時 → reply"""
        bh = routing.default_business_hours()
        bh["sat"] = {"open": True, "start": "22:00", "end": "02:00"}
        now = at(SUN, 1, 0)
        self.assertEqual(
            routing.decide_reply_action("返信", now, self._ts(now), bh), "reply")

    def test_C11_missing_timestamp_replies(self):
        """C11: timestamp 欠落・不正 → reply（新鮮扱い・Push枠を浪費しない）"""
        now = at(MON, 10, 0)
        for ts in (None, "", "abc", {}):
            self.assertEqual(
                routing.decide_reply_action("返信", now, ts, DEFAULT_BH), "reply", ts)

    def test_C12_negative_age_replies(self):
        """C12: 未来のtimestamp（時計ずれ）→ reply"""
        now = at(MON, 10, 0)
        future = self._ts(now, -30)
        self.assertEqual(
            routing.decide_reply_action("返信", now, future, DEFAULT_BH), "reply")

    def test_after_hours_with_reply_queues(self):
        """正常系: 時間外 + 返信文あり → queue（保存・印刷は呼び出し側で即実行）"""
        now = at(MON, 22, 0)
        self.assertEqual(
            routing.decide_reply_action("返信", now, self._ts(now), DEFAULT_BH), "queue")


# ===========================================================================
# v1.2.0 保留返信キュー（add_pending_reply / select_pending_to_send）
# ===========================================================================
class TestPendingQueue(unittest.TestCase):

    def test_C7_dedup_same_user_and_message(self):
        """C7: 同一(userId, 本文)は集約され1件のまま（最古のreceivedを保持）"""
        q = routing.add_pending_reply([], "U1", "受付済", "2026-07-27T20:00:00")
        q = routing.add_pending_reply(q, "U1", "受付済", "2026-07-27T21:00:00")
        q = routing.add_pending_reply(q, "U1", "受付済", "2026-07-27T22:00:00")
        self.assertEqual(len(q), 1)
        self.assertEqual(q[0]["received"], "2026-07-27T20:00:00")

    def test_different_message_or_user_not_merged(self):
        """同一userIdでも本文が違えば別、同一本文でもuserIdが違えば別"""
        q = routing.add_pending_reply([], "U1", "A", "2026-07-27T20:00:00")
        q = routing.add_pending_reply(q, "U1", "B", "2026-07-27T20:00:00")
        q = routing.add_pending_reply(q, "U2", "A", "2026-07-27T20:00:00")
        self.assertEqual(len(q), 3)

    def test_empty_user_or_message_not_added(self):
        """userId空・本文空はキュー投入しない（C1の二重防御）"""
        self.assertEqual(routing.add_pending_reply([], "", "A", "t"), [])
        self.assertEqual(routing.add_pending_reply([], "U1", "", "t"), [])
        self.assertEqual(routing.add_pending_reply([], "U1", "   ", "t"), [])

    def test_select_sends_only_during_hours(self):
        """営業時間内のみ送信対象。時間外は全て保持"""
        q = [{"user_id": "U1", "message": "A",
              "received": at(MON, 8, 0).isoformat()}]
        send, discard, keep = routing.select_pending_to_send(q, at(MON, 10, 0), DEFAULT_BH)
        self.assertEqual(len(send), 1)
        self.assertEqual((discard, keep), ([], []))
        send, discard, keep = routing.select_pending_to_send(q, at(MON, 22, 0), DEFAULT_BH)
        self.assertEqual(send, [])
        self.assertEqual(len(keep), 1)

    def test_C13_seven_day_boundary(self):
        """C13: ちょうど7日は保持、7日+1秒は破棄"""
        now = at(MON, 10, 0)
        exactly = {"user_id": "U1", "message": "A",
                   "received": (now - timedelta(days=7)).isoformat()}
        over = {"user_id": "U2", "message": "A",
                "received": (now - timedelta(days=7, seconds=1)).isoformat()}
        send, discard, keep = routing.select_pending_to_send(
            [exactly, over], now, DEFAULT_BH)
        self.assertIn(exactly, send)      # 営業時間内なので送信対象
        self.assertEqual(discard, [over])

    def test_invalid_received_discarded(self):
        """received不正・欠落は破棄（滞留期限を判定できないため）"""
        bad = [{"user_id": "U1", "message": "A", "received": "not-a-date"},
               {"user_id": "U2", "message": "A"},
               {"user_id": "", "message": "A", "received": "2026-07-27T10:00:00"},
               {"user_id": "U3", "message": "", "received": "2026-07-27T10:00:00"}]
        send, discard, keep = routing.select_pending_to_send(bad, at(MON, 10, 0), DEFAULT_BH)
        self.assertEqual(len(discard), 4)
        self.assertEqual((send, keep), ([], []))

    def test_non_destructive_and_bad_container(self):
        """非破壊・型不正コンテナでも例外なし"""
        original = [{"user_id": "U1", "message": "A", "received": "2026-07-27T10:00:00"}]
        routing.add_pending_reply(original, "U2", "B", "t")
        self.assertEqual(len(original), 1)
        for bad in (None, "x", 123, {}, [None, "y", 1]):
            send, discard, keep = routing.select_pending_to_send(
                bad, at(MON, 10, 0), DEFAULT_BH)
            self.assertEqual(send, [])
            self.assertEqual(routing.add_pending_reply(bad, "U1", "A", "t"),
                             [{"user_id": "U1", "message": "A", "received": "t"}])

    def test_retry_flow_shape(self):
        """送信失敗リトライ: keep + 失敗分を次回も選定できる形で返す"""
        q = [{"user_id": "U1", "message": "A", "received": at(MON, 8, 0).isoformat()},
             {"user_id": "U2", "message": "B", "received": at(MON, 8, 0).isoformat()}]
        send, discard, keep = routing.select_pending_to_send(q, at(MON, 10, 0), DEFAULT_BH)
        # 1件失敗した想定で keep+failed を再選定 → まだ送信対象
        failed = [send[1]]
        send2, _, _ = routing.select_pending_to_send(
            keep + failed, at(MON, 10, 5), DEFAULT_BH)
        self.assertEqual(send2, failed)


# ===========================================================================
# v1.3.0 アカウント毎プリンター（E1-E10）
# ===========================================================================
PRINTER_ACCOUNTS = [
    {"user_id": "Up1", "display_name": "個別プリンター", "copies": 2,
     "save_folder": "", "reply_message": "受付",
     "printer_name": "Brother ABC", "print_enabled": True},
    {"user_id": "Up2", "display_name": "印刷OFF職員", "copies": 1,
     "save_folder": "D:\\staff", "reply_message": "",
     "printer_name": "", "print_enabled": False},
    {"user_id": "Up3", "display_name": "旧式レコード"},  # v1.2以前: キー自体なし
]


class TestPerAccountPrinter(unittest.TestCase):

    def test_E_account_printer_used(self):
        """登録アカウントの個別プリンターが適用される"""
        d = routing.resolve_routing("Up1", PRINTER_ACCOUNTS,
                                    default_printer_name="Canon XYZ")
        self.assertEqual(d.printer_name, "Brother ABC")
        self.assertTrue(d.print_enabled)

    def test_E6_empty_account_printer_falls_back_to_global(self):
        """E6: 個別プリンター空 → 全体設定へフォールバック"""
        d = routing.resolve_routing("Up2", PRINTER_ACCOUNTS,
                                    default_printer_name="Canon XYZ")
        self.assertEqual(d.printer_name, "Canon XYZ")

    def test_E7_fallback_chain_to_os_default(self):
        """E7: 個別・全体とも空 → ""（printing側でOSデフォルトへ。連鎖網羅）"""
        # 個別あり → 個別
        d1 = routing.resolve_routing("Up1", PRINTER_ACCOUNTS, default_printer_name="")
        self.assertEqual(d1.printer_name, "Brother ABC")
        # 個別なし・全体あり → 全体
        d2 = routing.resolve_routing("Up3", PRINTER_ACCOUNTS, default_printer_name="G1")
        self.assertEqual(d2.printer_name, "G1")
        # 個別なし・全体なし → ""（OSデフォルト）
        d3 = routing.resolve_routing("Up3", PRINTER_ACCOUNTS, default_printer_name="")
        self.assertEqual(d3.printer_name, "")
        plan = routing.plan_pipeline(d3, print_enabled=True)
        self.assertEqual(plan.printer_name, "")
        self.assertTrue(plan.do_print)  # プリンター未設定でも印刷はスキップしない

    def test_E1_unregistered_never_gets_account_printer(self):
        """E1: 未登録者に登録アカウントの個別プリンターが漏れない"""
        d = routing.resolve_routing("Uunknown", PRINTER_ACCOUNTS,
                                    default_printer_name="Canon XYZ")
        self.assertFalse(d.is_registered)
        self.assertEqual(d.printer_name, "Canon XYZ")   # 全体設定のみ
        self.assertTrue(d.print_enabled)                # 個別OFFも漏れない

    def test_E2_print_off_account_other_steps_normal(self):
        """E2: 印刷OFFアカウント → 印刷のみスキップ、保存・返信は通常"""
        d = routing.resolve_routing("Up2", PRINTER_ACCOUNTS,
                                    default_save_folder="D:\\default",
                                    default_reply_message="デフォ返信")
        self.assertFalse(d.print_enabled)
        plan = routing.plan_pipeline(d, print_enabled=True)
        self.assertFalse(plan.do_print)                 # 印刷のみOFF
        self.assertEqual(plan.save_folder, "D:\\staff") # 保存は通常
        self.assertIsNone(plan.reply_message)           # 返信空は従来仕様どおり

    def test_E4_global_off_overrides_account_on(self):
        """E4: 全体印刷OFF → アカウント個別ONでも印刷しない（マスタースイッチ）"""
        d = routing.resolve_routing("Up1", PRINTER_ACCOUNTS)
        self.assertTrue(d.print_enabled)
        plan = routing.plan_pipeline(d, print_enabled=False)
        self.assertFalse(plan.do_print)

    def test_E9_missing_print_enabled_defaults_true(self):
        """E9: print_enabled 省略（v1.2以前のconfig）→ True（無言の印刷欠落防止）"""
        d = routing.resolve_routing("Up3", PRINTER_ACCOUNTS)
        self.assertTrue(d.print_enabled)
        plan = routing.plan_pipeline(d, print_enabled=True)
        self.assertTrue(plan.do_print)

    def test_E3_E8_malformed_config_values(self):
        """E3/E8: config手編集で printer_name 非文字列・print_enabled 文字列でも落ちない"""
        accounts = [
            {"user_id": "U1", "printer_name": 123, "print_enabled": "false"},
            {"user_id": "U2", "printer_name": None, "print_enabled": "true"},
            {"user_id": "U3", "printer_name": ["x"], "print_enabled": {}},
            {"user_id": "U4", "printer_name": "  PR-9  ", "print_enabled": 0},
        ]
        d1 = routing.resolve_routing("U1", accounts, default_printer_name="G")
        self.assertEqual(d1.printer_name, "G")     # 非文字列 → "" → 全体へ
        self.assertFalse(d1.print_enabled)         # "false" は False（E3）
        d2 = routing.resolve_routing("U2", accounts, default_printer_name="G")
        self.assertEqual(d2.printer_name, "G")
        self.assertTrue(d2.print_enabled)
        d3 = routing.resolve_routing("U3", accounts)
        self.assertEqual(d3.printer_name, "")
        self.assertTrue(d3.print_enabled)          # 不明な型 → default True
        d4 = routing.resolve_routing("U4", accounts)
        self.assertEqual(d4.printer_name, "PR-9")  # 前後空白は除去
        self.assertFalse(d4.print_enabled)         # 数値0 → False

    def test_E10_nonexistent_printer_passes_through(self):
        """E10: 存在しないプリンター名（入替後）→ routingは検証せずそのまま通す
        （印刷時に printing 側が PrintError → app がログのみで他工程継続）"""
        accounts = [{"user_id": "U1", "printer_name": "撤去済みプリンター"}]
        d = routing.resolve_routing("U1", accounts, default_printer_name="G")
        self.assertEqual(d.printer_name, "撤去済みプリンター")
        plan = routing.plan_pipeline(d, print_enabled=True)
        self.assertTrue(plan.do_print)  # 計画段階では印刷実行（失敗はログで完結）

    def test_E5_legacy_printer_arg_does_not_override(self):
        """E5: plan_pipeline の printer_name 引数（旧経路）は decision が空のときのみ使用"""
        d = routing.resolve_routing("Up1", PRINTER_ACCOUNTS, default_printer_name="")
        plan = routing.plan_pipeline(d, print_enabled=True, printer_name="旧経路PR")
        self.assertEqual(plan.printer_name, "Brother ABC")  # decision優先
        d2 = routing.resolve_routing("Uunknown", [], default_printer_name="")
        plan2 = routing.plan_pipeline(d2, print_enabled=True, printer_name="旧経路PR")
        self.assertEqual(plan2.printer_name, "旧経路PR")     # 後方互換フォールバック

    def test_coerce_bool(self):
        """coerce_bool の網羅"""
        self.assertTrue(routing.coerce_bool(True))
        self.assertFalse(routing.coerce_bool(False))
        self.assertTrue(routing.coerce_bool(None, default=True))
        self.assertFalse(routing.coerce_bool(None, default=False))
        for s in ("false", "FALSE", " no ", "0", "off"):
            self.assertFalse(routing.coerce_bool(s), s)
        for s in ("true", "yes", "1", "on", "何か"):
            self.assertTrue(routing.coerce_bool(s), s)
        self.assertTrue(routing.coerce_bool("", default=True))
        self.assertFalse(routing.coerce_bool(0))
        self.assertTrue(routing.coerce_bool(2))
        self.assertTrue(routing.coerce_bool({}, default=True))
        self.assertFalse(routing.coerce_bool([], default=False))


# ===========================================================================
# v1.3.0 祝日対応（H1-H8）
# 判定は固定注入（is_holiday_fn）で実カレンダー非依存 → テストが日付で不安定にならない
# ===========================================================================
from datetime import date  # noqa: E402

# 基準週の月曜(2026-07-27)を「祝日」とみなす固定判定
FIXED_HOLIDAY = date(2026, 7, 27)
fixed_is_holiday = lambda d: d == FIXED_HOLIDAY  # noqa: E731
raising_is_holiday = lambda d: (_ for _ in ()).throw(RuntimeError("boom"))  # noqa: E731


class TestHolidays(unittest.TestCase):

    def _ts(self, dt, age_sec=0):
        return int((dt.timestamp() - age_sec) * 1000)

    def test_H1_holiday_closed_when_respond_off(self):
        """H1: 祝日+営業曜日+チェックOFF → 休業扱い（時間内でも queue）"""
        now = at(MON, 10, 0)  # 月曜=営業曜日・営業時間内・固定祝日
        self.assertFalse(routing.is_business_open(
            now, DEFAULT_BH, respond_on_holidays=False, is_holiday_fn=fixed_is_holiday))
        self.assertEqual(
            routing.decide_reply_action("返信", now, self._ts(now), DEFAULT_BH,
                                        respond_on_holidays=False,
                                        is_holiday_fn=fixed_is_holiday),
            "queue")

    def test_H2_holiday_open_when_respond_on(self):
        """H2: 祝日+チェックON → 通常の曜日設定どおり営業（reply）"""
        now = at(MON, 10, 0)
        self.assertTrue(routing.is_business_open(
            now, DEFAULT_BH, respond_on_holidays=True, is_holiday_fn=fixed_is_holiday))
        self.assertEqual(
            routing.decide_reply_action("返信", now, self._ts(now), DEFAULT_BH,
                                        respond_on_holidays=True,
                                        is_holiday_fn=fixed_is_holiday),
            "reply")

    def test_H3_non_holiday_unaffected_by_off_setting(self):
        """H3: 非祝日（火曜）はチェックOFFでも通常営業（過剰休業しない）"""
        tue = at(MON, 10, 0) + timedelta(days=1)
        self.assertTrue(routing.is_business_open(
            tue, DEFAULT_BH, respond_on_holidays=False, is_holiday_fn=fixed_is_holiday))

    def test_H4_holiday_fn_exception_safe(self):
        """H4: 祝日判定関数が例外 → 落ちず非祝日扱い（営業継続）"""
        now = at(MON, 10, 0)
        self.assertTrue(routing.is_business_open(
            now, DEFAULT_BH, respond_on_holidays=False, is_holiday_fn=raising_is_holiday))
        self.assertEqual(
            routing.decide_reply_action("返信", now, self._ts(now), DEFAULT_BH,
                                        respond_on_holidays=False,
                                        is_holiday_fn=raising_is_holiday),
            "reply")
        self.assertFalse(routing.is_japanese_holiday(FIXED_HOLIDAY, raising_is_holiday))

    @unittest.skipUnless(routing.HAS_JPHOLIDAY, "jpholiday 未導入")
    def test_H5_substitute_holiday_via_jpholiday(self):
        """H5: 振替休日（2026-05-06 水曜=憲法記念日の振替）を実ライブラリで判定"""
        substitute = datetime(2026, 5, 6, 10, 0)  # 水曜・営業時間内
        self.assertTrue(routing.is_japanese_holiday(substitute.date()))
        self.assertFalse(routing.is_business_open(
            substitute, DEFAULT_BH, respond_on_holidays=False))
        self.assertTrue(routing.is_business_open(
            substitute, DEFAULT_BH, respond_on_holidays=True))
        # 平日は祝日扱いされない
        self.assertFalse(routing.is_japanese_holiday(date(2026, 7, 28)))

    def test_H6_overnight_window_start_day_holiday(self):
        """H6: 日跨ぎ営業の開始日（土曜）が祝日 → 翌日未明の窓も休業"""
        bh = routing.default_business_hours()
        bh["sat"] = {"open": True, "start": "22:00", "end": "02:00"}
        sat_holiday = lambda d: d == SAT.date()  # noqa: E731
        # 土曜23時（祝日当日）
        self.assertFalse(routing.is_business_open(
            at(SAT, 23, 0), bh, respond_on_holidays=False, is_holiday_fn=sat_holiday))
        # 日曜1時（前日=祝日開始の窓）も休業
        self.assertFalse(routing.is_business_open(
            at(SUN, 1, 0), bh, respond_on_holidays=False, is_holiday_fn=sat_holiday))
        # ON なら両方営業
        self.assertTrue(routing.is_business_open(
            at(SAT, 23, 0), bh, respond_on_holidays=True, is_holiday_fn=sat_holiday))

    def test_H7_pending_not_sent_on_holiday(self):
        """H7: 祝日休業中は保留返信キューも送信されない（keep のまま）"""
        q = [{"user_id": "U1", "message": "A",
              "received": at(MON, 8, 0).isoformat()}]
        send, discard, keep = routing.select_pending_to_send(
            q, at(MON, 10, 0), DEFAULT_BH,
            respond_on_holidays=False, is_holiday_fn=fixed_is_holiday)
        self.assertEqual(send, [])
        self.assertEqual(len(keep), 1)
        # ON なら送信される
        send2, _, _ = routing.select_pending_to_send(
            q, at(MON, 10, 0), DEFAULT_BH,
            respond_on_holidays=True, is_holiday_fn=fixed_is_holiday)
        self.assertEqual(len(send2), 1)

    def test_H8_default_args_backward_compatible(self):
        """H8: 引数省略時は従来挙動（祝日考慮なし）で後方互換"""
        now = at(MON, 10, 0)  # 固定祝日だが引数省略なら営業（実カレンダーでは非祝日）
        self.assertTrue(routing.is_business_open(now, DEFAULT_BH))
        self.assertEqual(
            routing.decide_reply_action("返信", now, self._ts(now), DEFAULT_BH),
            "reply")


# ===========================================================================
# v1.3.1 返信クールダウン（CD1-CD9）
# ===========================================================================
class TestReplyCooldown(unittest.TestCase):

    def _ts(self, dt, age_sec=0):
        return int((dt.timestamp() - age_sec) * 1000)

    def _decide(self, now, last_reply_at=None, cooldown=10, reply="返信します"):
        return routing.decide_reply_action(
            reply, now, self._ts(now), DEFAULT_BH,
            last_reply_at=last_reply_at, cooldown_minutes=cooldown)

    def test_CD1_three_images_one_reply(self):
        """CD1: 3枚連続受信 → 1枚目のみ reply、2・3枚目は none（キュー投入なし）"""
        now = at(MON, 10, 0)
        history = {}
        # 1枚目: 履歴なし → reply → 送信成功で履歴更新
        self.assertEqual(self._decide(now, history.get("U1")), "reply")
        history = routing.update_reply_history(history, "U1", now.isoformat())
        # 2枚目（10秒後）・3枚目（30秒後）→ none
        for sec in (10, 30):
            later = now + timedelta(seconds=sec)
            self.assertEqual(self._decide(later, history.get("U1")), "none")

    def test_CD2_different_users_independent(self):
        """CD2: 別人同士は互いに影響しない"""
        now = at(MON, 10, 0)
        history = routing.update_reply_history({}, "U1", now.isoformat())
        later = now + timedelta(seconds=30)
        self.assertEqual(self._decide(later, history.get("U1")), "none")   # U1は抑止
        self.assertEqual(self._decide(later, history.get("U2")), "reply")  # U2は通常

    def test_CD3_boundary(self):
        """CD3: 9分59秒経過=抑止 / ちょうど10分=解除 / 10分1秒=解除"""
        base = at(MON, 10, 0)
        last = base.isoformat()
        self.assertEqual(self._decide(base + timedelta(minutes=9, seconds=59), last), "none")
        self.assertEqual(self._decide(base + timedelta(minutes=10), last), "reply")
        self.assertEqual(self._decide(base + timedelta(minutes=10, seconds=1), last), "reply")
        # check_reply_cooldown 単体でも境界確認
        self.assertTrue(routing.check_reply_cooldown(last, base + timedelta(minutes=9, seconds=59), 10))
        self.assertFalse(routing.check_reply_cooldown(last, base + timedelta(minutes=10), 10))

    def test_CD4_history_json_roundtrip_and_rotation(self):
        """CD4: 履歴はJSON往復可能（再起動跨ぎ永続の形）+ 上限ローテーション"""
        import json as _json
        now = at(MON, 10, 0)
        history = {}
        for i in range(7):
            ts = (now + timedelta(minutes=i)).isoformat()
            history = routing.update_reply_history(history, f"U{i}", ts, max_size=5)
        self.assertEqual(len(history), 5)
        self.assertNotIn("U0", history)  # 最も古い返信の相手から削除
        self.assertNotIn("U1", history)
        self.assertIn("U6", history)
        # JSON 往復（永続化形式）
        restored = _json.loads(_json.dumps(history))
        self.assertEqual(restored, history)
        self.assertEqual(self._decide(now + timedelta(minutes=7),
                                      restored.get("U6")), "none")  # 復元後も抑止有効

    def test_CD5_zero_cooldown_legacy_behavior(self):
        """CD5: cooldown=0 → クールダウンなし（直後でも従来どおり返信）"""
        now = at(MON, 10, 0)
        last = now.isoformat()
        self.assertEqual(self._decide(now + timedelta(seconds=1), last, cooldown=0), "reply")
        self.assertFalse(routing.check_reply_cooldown(last, now, 0))
        # デフォルト引数（省略）でも従来動作 = 後方互換
        self.assertEqual(routing.decide_reply_action(
            "返信", now + timedelta(seconds=1), self._ts(now), DEFAULT_BH), "reply")

    def test_CD6_print_and_save_unaffected(self):
        """CD6: クールダウン中でも保存・印刷の計画は通常どおり全実行"""
        now = at(MON, 10, 0)
        d = routing.resolve_routing("U123", ACCOUNTS, default_save_folder="D:\\d")
        plan = routing.plan_pipeline(d, print_enabled=True)
        action = routing.decide_reply_action(
            plan.reply_message, now, self._ts(now), DEFAULT_BH,
            last_reply_at=now.isoformat(), cooldown_minutes=10)
        self.assertEqual(action, "none")     # 返信のみ抑止
        self.assertTrue(plan.do_print)       # 印刷は通常
        self.assertEqual(plan.copies, 3)
        self.assertEqual(plan.save_folder, "D:\\line\\tanaka")  # 保存は通常

    def test_CD7_after_hours_cooldown_no_queue(self):
        """CD7: 17:59 即返信 → 18:01 受信（時間外）→ クールダウン中なので
        キュー投入もしない（Push二重送信防止）"""
        last = at(MON, 17, 59).isoformat()
        now = at(MON, 18, 1)  # 営業時間外
        self.assertEqual(self._decide(now, last), "none")     # queue ではない
        # クールダウンが切れていれば従来どおり queue
        self.assertEqual(self._decide(at(MON, 18, 30), last), "queue")

    def test_CD9_invalid_config_and_history(self):
        """CD9: 非数値config・不正履歴でも例外なし"""
        self.assertEqual(routing.normalize_cooldown_minutes("abc"), 10)
        self.assertEqual(routing.normalize_cooldown_minutes(None), 10)
        self.assertEqual(routing.normalize_cooldown_minutes("15"), 15)
        self.assertEqual(routing.normalize_cooldown_minutes(-5), 0)
        self.assertEqual(routing.normalize_cooldown_minutes(999), 120)
        self.assertEqual(routing.normalize_cooldown_minutes(0), 0)
        self.assertEqual(routing.normalize_cooldown_minutes(True), 10)  # bool は不正扱い
        now = at(MON, 10, 0)
        # 不正な last_reply_at → クールダウン外（例外なし）
        for bad in (None, "", "not-a-date", 123, {}):
            self.assertFalse(routing.check_reply_cooldown(bad, now, 10), repr(bad))
        # 未来時刻（時計ずれ）→ クールダウン外（方針コメントどおり）
        future = (now + timedelta(hours=1)).isoformat()
        self.assertFalse(routing.check_reply_cooldown(future, now, 10))
        # 履歴コンテナ不正でも例外なし
        self.assertEqual(routing.update_reply_history(None, "U1", "t"), {"U1": "t"})
        self.assertEqual(routing.update_reply_history("bad", "", "t"), {})
        self.assertEqual(routing.update_reply_history({}, "U1", None), {})

    def test_CD_staff_empty_reply_still_none(self):
        """職員（返信文空）はクールダウン以前に none（履歴記録は呼び出し側でスキップ）"""
        now = at(MON, 10, 0)
        self.assertEqual(self._decide(now, None, reply=""), "none")


# ===========================================================================
# v1.3.2 自動既読（markAsReadToken 抽出）
# ===========================================================================
class TestMarkAsReadToken(unittest.TestCase):
    """トークンは message オブジェクト側（event["message"]["markAsReadToken"]）に
    付与される（LINE公式ドキュメント + line-openapi webhook.yml で確認）。"""

    def test_message_with_token(self):
        """message.markAsReadToken からトークンを取り出せる（画像・テキストとも）"""
        for mtype in ("image", "text", "sticker"):
            ev = image_event()
            ev["message"]["type"] = mtype
            ev["message"]["markAsReadToken"] = "tok123"
            self.assertEqual(routing.extract_mark_as_read_token(ev), "tok123")

    def test_event_level_token_not_used(self):
        """イベント直下の markAsReadToken は誤配置なので使わない（過剰抽出防止）"""
        ev = image_event()
        ev["markAsReadToken"] = "wrong-place"
        self.assertEqual(routing.extract_mark_as_read_token(ev), "")

    def test_missing_token_returns_empty(self):
        """トークン欠落（旧イベント・中継の過去分等）→ ""（例外なし）"""
        self.assertEqual(routing.extract_mark_as_read_token(image_event()), "")

    def test_missing_or_bad_message_safe(self):
        """message 欠落・非dict でも例外なし → "" """
        for bad_msg in (None, "not-a-dict", 123, []):
            ev = {"type": "message", "message": bad_msg}
            self.assertEqual(routing.extract_mark_as_read_token(ev), "")
        self.assertEqual(routing.extract_mark_as_read_token({"type": "message"}), "")

    def test_non_message_events_no_token(self):
        """follow/unfollow 等にはトークンを付けない（message イベント限定）"""
        for etype in ("follow", "unfollow", "postback"):
            ev = {"type": etype,
                  "message": {"markAsReadToken": "tok123"},
                  "source": {"type": "user", "userId": "U1"}}
            self.assertEqual(routing.extract_mark_as_read_token(ev), "")

    def test_malformed_inputs_safe(self):
        """非文字列トークン・不正イベントでも例外なし → ""（既読は諦め処理継続）"""
        ev = image_event()
        for bad_tok in (123, None, [], {}):
            ev["message"]["markAsReadToken"] = bad_tok
            self.assertEqual(routing.extract_mark_as_read_token(ev), "")
        for bad_ev in (None, "", 123, [], {}):
            self.assertEqual(routing.extract_mark_as_read_token(bad_ev), "")

    def test_official_webhook_shape_fixture(self):
        """公式 webhook.yml 準拠の実イベント形フィクスチャで抽出成功"""
        ev = {
            "type": "message",
            "mode": "active",
            "timestamp": 1785587755000,
            "webhookEventId": "01H810YECXQQZ37VAXPF6H9QDV",
            "deliveryContext": {"isRedelivery": False},
            "replyToken": "757913772c4646b784d4b7ce46d12671",
            "source": {"type": "user", "userId": "U4af4980629..."},
            "message": {
                "id": "444573844083572737",
                "type": "image",
                "quoteToken": "q3Plxr4AgKd...",
                "markAsReadToken": "30yhdy2320ahri3...",
                "contentProvider": {"type": "line"},
            },
        }
        self.assertEqual(routing.extract_mark_as_read_token(ev), "30yhdy2320ahri3...")


# ===========================================================================
# v1.3.2 保存ファイルの1日後自動削除（AD1-AD9）
# ===========================================================================
import os as _os_t  # noqa: E402

DAY = 24 * 3600
DEL_ACCOUNTS = [
    {"user_id": "Uon", "display_name": "削除ON", "auto_delete_1day": True},
    {"user_id": "Uoff", "display_name": "削除OFF", "auto_delete_1day": False},
    {"user_id": "Unokey", "display_name": "キーなし"},  # v1.3.1以前のレコード
]


class TestAutoDelete(unittest.TestCase):

    def _rec(self, path, uid, ts):
        return routing.add_saved_file({}, path, uid, ts)

    def test_AD1_24h_boundary(self):
        """AD1: 24h未満は残す / ちょうど24h・超過は削除対象"""
        now = 1_000_000_000.0
        sf = {}
        sf = routing.add_saved_file(sf, "D:\\a\\just.jpg", "Uon", now - DAY)        # ちょうど
        sf = routing.add_saved_file(sf, "D:\\a\\over.jpg", "Uon", now - DAY - 1)    # 超過
        sf = routing.add_saved_file(sf, "D:\\a\\young.jpg", "Uon", now - DAY + 1)   # 未満
        to_delete, to_forget = routing.select_files_to_delete(sf, DEL_ACCOUNTS, now)
        deleted_paths = {p for p, _ in to_delete}
        self.assertIn(_os_t.path.normcase("D:\\a\\just.jpg"), deleted_paths)
        self.assertIn(_os_t.path.normcase("D:\\a\\over.jpg"), deleted_paths)
        self.assertNotIn(_os_t.path.normcase("D:\\a\\young.jpg"), deleted_paths)
        self.assertEqual(to_forget, [])  # 期限未達は記録保持

    def test_AD2_off_account_kept(self):
        """AD2: チェックOFF（またはキーなし）アカウントのファイルは削除対象外・記録保持"""
        now = 1_000_000_000.0
        sf = routing.add_saved_file({}, "D:\\a\\off.jpg", "Uoff", now - 10 * DAY)
        sf = routing.add_saved_file(sf, "D:\\a\\nokey.jpg", "Unokey", now - 10 * DAY)
        to_delete, to_forget = routing.select_files_to_delete(sf, DEL_ACCOUNTS, now)
        self.assertEqual(to_delete, [])
        self.assertEqual(to_forget, [])

    def test_AD3_unregistered_forgotten_not_deleted(self):
        """AD3: 登録から消えたuserIdの記録 → 削除実行せず記録からのみ除去（誤削除防止）"""
        now = 1_000_000_000.0
        sf = routing.add_saved_file({}, "D:\\a\\gone.jpg", "Udeleted", now - 10 * DAY)
        to_delete, to_forget = routing.select_files_to_delete(sf, DEL_ACCOUNTS, now)
        self.assertEqual(to_delete, [])
        self.assertEqual(to_forget, [_os_t.path.normcase("D:\\a\\gone.jpg")])
        # 記録除去の適用
        sf2 = routing.remove_saved_entries(sf, to_forget)
        self.assertEqual(sf2, {})

    def test_AD4_enable_later_applies_to_past(self):
        """AD4: 後からONにすると過去の保存分（記録済み）も削除対象になる"""
        now = 1_000_000_000.0
        sf = routing.add_saved_file({}, "D:\\a\\past.jpg", "Uoff", now - 3 * DAY)
        # OFFの間は対象外
        to_delete, _ = routing.select_files_to_delete(sf, DEL_ACCOUNTS, now)
        self.assertEqual(to_delete, [])
        # ONへ変更 → 同じ記録が対象化
        flipped = [dict(a, auto_delete_1day=True) if a["user_id"] == "Uoff" else a
                   for a in DEL_ACCOUNTS]
        to_delete2, _ = routing.select_files_to_delete(sf, flipped, now)
        self.assertEqual([p for p, _ in to_delete2],
                         [_os_t.path.normcase("D:\\a\\past.jpg")])

    def test_AD5_corrupt_records_safe(self):
        """AD5: 記録破損でも例外なし（ts不正→記録掃除のみ、非dict値→掃除、全体非dict→空）"""
        now = 1_000_000_000.0
        sf = {
            "D:\\a\\nots.jpg": {"user_id": "Uon"},                 # ts欠落
            "D:\\a\\badts.jpg": {"user_id": "Uon", "ts": "abc"},   # ts非数値
            "D:\\a\\notdict.jpg": "broken",                        # 値が非dict
            "D:\\a\\nouid.jpg": {"ts": now - 2 * DAY},             # uid欠落
        }
        to_delete, to_forget = routing.select_files_to_delete(sf, DEL_ACCOUNTS, now)
        self.assertEqual(to_delete, [])
        self.assertEqual(len(to_forget), 4)
        # 全体が非dict / accounts不正 / now不正でも例外なし
        self.assertEqual(routing.select_files_to_delete(None, DEL_ACCOUNTS, now), ([], []))
        self.assertEqual(routing.select_files_to_delete(sf, None, now)[0], [])
        self.assertEqual(routing.select_files_to_delete(sf, DEL_ACCOUNTS, "bad"), ([], []))
        # add側の不正入力
        self.assertEqual(routing.add_saved_file({}, "", "Uon", now), {})
        self.assertEqual(routing.add_saved_file({}, "D:\\a\\x.jpg", "", now), {})
        self.assertEqual(routing.add_saved_file({}, "D:\\a\\x.jpg", "Uon", "abc"), {})
        self.assertEqual(routing.add_saved_file("broken", "D:\\a\\x.jpg", "Uon", now),
                         {_os_t.path.normcase("D:\\a\\x.jpg"): {"ts": now, "user_id": "Uon"}})

    def test_AD7_json_roundtrip(self):
        """AD7: 記録はJSON往復可能（再起動を跨いで削除が効く）"""
        import json as _json
        now = 1_000_000_000.0
        sf = routing.add_saved_file({}, "D:\\a\\p.jpg", "Uon", now - 2 * DAY)
        restored = _json.loads(_json.dumps(sf))
        to_delete, _ = routing.select_files_to_delete(restored, DEL_ACCOUNTS, now)
        self.assertEqual(len(to_delete), 1)

    def test_AD8_normcase_dedup_and_remove(self):
        """AD8: パスの大文字小文字違いは同一視（重複記録しない・除去も一致）"""
        now = 1_000_000_000.0
        sf = routing.add_saved_file({}, "D:\\Save\\IMG.jpg", "Uon", now)
        sf = routing.add_saved_file(sf, "d:\\save\\img.JPG", "Uon", now + 1)
        self.assertEqual(len(sf), 1)  # 同一ファイル扱い（上書き）
        sf2 = routing.remove_saved_entries(sf, ["D:\\SAVE\\img.jpg"])
        self.assertEqual(sf2, {})

    def test_AD9_rotation(self):
        """AD9: 上限超過時は最古から追い出し"""
        now = 1_000_000_000.0
        sf = {}
        for i in range(7):
            sf = routing.add_saved_file(sf, f"D:\\a\\f{i}.jpg", "Uon", now + i,
                                        max_size=5)
        self.assertEqual(len(sf), 5)
        self.assertNotIn(_os_t.path.normcase("D:\\a\\f0.jpg"), sf)
        self.assertNotIn(_os_t.path.normcase("D:\\a\\f1.jpg"), sf)
        self.assertIn(_os_t.path.normcase("D:\\a\\f6.jpg"), sf)

    def test_remove_entries_non_destructive(self):
        original = routing.add_saved_file({}, "D:\\a\\x.jpg", "Uon", 1.0)
        routing.remove_saved_entries(original, ["D:\\a\\x.jpg"])
        self.assertEqual(len(original), 1)  # 元は不変
        # paths空・不正でも例外なし
        self.assertEqual(routing.remove_saved_entries(original, []), original)
        self.assertEqual(routing.remove_saved_entries(original, [123, None]), original)


# ===========================================================================
# v1.3.3 営業時間連動の適応ポーリング間隔（PI1-PI7）
# ===========================================================================
class TestPollInterval(unittest.TestCase):

    def test_PI1_open_hours_3sec(self):
        """PI1: 営業時間内 → 3秒"""
        self.assertEqual(routing.poll_interval_seconds(at(MON, 10, 0), DEFAULT_BH), 3)

    def test_PI2_closed_hours_60sec(self):
        """PI2: 営業時間外（夜間・日曜）→ 60秒"""
        self.assertEqual(routing.poll_interval_seconds(at(MON, 22, 0), DEFAULT_BH), 60)
        self.assertEqual(routing.poll_interval_seconds(at(SUN, 10, 0), DEFAULT_BH), 60)

    def test_PI3_boundaries(self):
        """PI3: 開始ちょうど9:00→3秒 / 終了ちょうど18:00→60秒（is_business_open準拠）"""
        self.assertEqual(routing.poll_interval_seconds(at(MON, 9, 0, 0), DEFAULT_BH), 3)
        self.assertEqual(routing.poll_interval_seconds(at(MON, 18, 0, 0), DEFAULT_BH), 60)
        self.assertEqual(routing.poll_interval_seconds(at(MON, 8, 59), DEFAULT_BH), 60)

    def test_PI4_PI5_holiday_setting(self):
        """PI4/PI5: 祝日+対応OFF→60秒（営業曜日日中でも）/ 対応ON→3秒"""
        now = at(MON, 10, 0)  # 固定祝日（fixed_is_holiday）
        self.assertEqual(routing.poll_interval_seconds(
            now, DEFAULT_BH, respond_on_holidays=False,
            is_holiday_fn=fixed_is_holiday), 60)
        self.assertEqual(routing.poll_interval_seconds(
            now, DEFAULT_BH, respond_on_holidays=True,
            is_holiday_fn=fixed_is_holiday), 3)

    def test_PI6_overnight_window(self):
        """PI6: 日跨ぎ営業（土22:00〜02:00）の深夜1時 → 3秒"""
        bh = routing.default_business_hours()
        bh["sat"] = {"open": True, "start": "22:00", "end": "02:00"}
        self.assertEqual(routing.poll_interval_seconds(at(SUN, 1, 0), bh), 3)
        self.assertEqual(routing.poll_interval_seconds(at(SUN, 3, 0), bh), 60)

    def test_PI7_broken_config_and_exception_safe(self):
        """PI7: 破損configはnormalize補正で判定継続 / 判定例外時は3秒（安全側）"""
        # 破損config → デフォルト(月-土9-18)で判定（月10時=営業内=3秒）
        for bad in (None, "", 123, [], {"mon": "x"}):
            self.assertEqual(routing.poll_interval_seconds(at(MON, 10, 0), bad), 3, bad)
            self.assertEqual(routing.poll_interval_seconds(at(SUN, 10, 0), bad), 60, bad)
        # 祝日判定関数が例外 → 非祝日扱いで通常判定（既存H4方針）
        self.assertEqual(routing.poll_interval_seconds(
            at(MON, 10, 0), DEFAULT_BH, respond_on_holidays=False,
            is_holiday_fn=raising_is_holiday), 3)
        # is_business_open 自体が例外を投げた場合 → 3秒（受信を遅らせない安全側）
        orig = routing.is_business_open
        try:
            def _boom(*a, **k):
                raise RuntimeError("boom")
            routing.is_business_open = _boom
            self.assertEqual(routing.poll_interval_seconds(at(MON, 22, 0), DEFAULT_BH), 3)
        finally:
            routing.is_business_open = orig


# ===========================================================================
# v1.5.0 アカウント毎の2台目プリンター（P1-P10 + 解決経路）
# ===========================================================================
class TestSecondPrinter(unittest.TestCase):

    def test_second_printer_resolved_from_account_only(self):
        """2台目は個別設定のみ。未登録者・未設定者には付かない（全体へのフォールバック無し）"""
        accounts = [
            {"user_id": "U1", "printer_name": "A", "printer_name_2": "B"},
            {"user_id": "U2", "printer_name": "", "printer_name_2": " B "},
            {"user_id": "U3", "printer_name": "A"},                     # キー無し
            {"user_id": "U4", "printer_name": "A", "printer_name_2": None},
            {"user_id": "U5", "printer_name": "A", "printer_name_2": 123},
        ]
        d1 = routing.resolve_routing("U1", accounts, default_printer_name="G")
        self.assertEqual((d1.printer_name, d1.printer_name_2), ("A", "B"))
        d2 = routing.resolve_routing("U2", accounts, default_printer_name="G")
        self.assertEqual((d2.printer_name, d2.printer_name_2), ("G", "B"))  # 1台目のみ全体へ
        for uid in ("U3", "U4", "U5"):
            d = routing.resolve_routing(uid, accounts, default_printer_name="G")
            self.assertEqual(d.printer_name_2, "", uid)
        dx = routing.resolve_routing("Uunknown", accounts, default_printer_name="G")
        self.assertEqual((dx.printer_name, dx.printer_name_2), ("G", ""))

    def test_plan_pipeline_carries_second_printer(self):
        accounts = [{"user_id": "U1", "printer_name": "", "printer_name_2": "B"}]
        d = routing.resolve_routing("U1", accounts, default_printer_name="")
        plan = routing.plan_pipeline(d, print_enabled=True, printer_name="G-old")
        self.assertEqual(plan.printer_name, "G-old")   # E5 旧経路は維持
        self.assertEqual(plan.printer_name_2, "B")
        # 全体OFF/個別OFFでは do_print False（2台目があっても印刷しない）
        plan_off = routing.plan_pipeline(d, print_enabled=False)
        self.assertFalse(plan_off.do_print)
        d_off = routing.resolve_routing(
            "U1", [{"user_id": "U1", "printer_name_2": "B", "print_enabled": False}])
        self.assertFalse(routing.plan_pipeline(d_off, print_enabled=True).do_print)

    # --- build_print_targets: 過剰マッチ系（同じ紙が2枚出ない） ---
    def test_P1_same_name_once(self):
        self.assertEqual(routing.build_print_targets("A", "A"), ["A"])

    def test_P2_P10_case_and_space_insensitive(self):
        self.assertEqual(routing.build_print_targets("Brother ABC", " brother abc "), ["Brother ABC"])
        self.assertEqual(routing.build_print_targets("A", "a "), ["A"])

    def test_P3_os_default_and_its_real_name_once(self):
        self.assertEqual(routing.build_print_targets("", "Brother X", os_default_name="Brother X"), [""])
        self.assertEqual(routing.build_print_targets("", "brother x", os_default_name="Brother X "), [""])

    def test_P4_empty_second_is_none_not_os_default(self):
        self.assertEqual(routing.build_print_targets("A", ""), ["A"])
        self.assertEqual(routing.build_print_targets("", ""), [""])
        self.assertEqual(routing.build_print_targets("", "", os_default_name="Brother X"), [""])

    def test_P5_non_string_second_no_exception(self):
        for bad in (None, 123, ["x"], {}):
            self.assertEqual(routing.build_print_targets("A", bad), ["A"])
        self.assertEqual(routing.build_print_targets(None, None), [""])

    # --- 過小マッチ系（設定した2台目が欠落しない） ---
    def test_P6_two_distinct_in_order(self):
        self.assertEqual(routing.build_print_targets("A", "B"), ["A", "B"])
        self.assertEqual(routing.build_print_targets("B", "A"), ["B", "A"])

    def test_P7_P9_os_default_plus_named_when_default_unknown(self):
        self.assertEqual(routing.build_print_targets("", "B"), ["", "B"])
        self.assertEqual(routing.build_print_targets("", "B", os_default_name=""), ["", "B"])

    def test_P8_named_first_plus_os_default_real_name(self):
        self.assertEqual(routing.build_print_targets("A", "Brother X", os_default_name="Brother X"),
                         ["A", "Brother X"])


# ===========================================================================
# v1.6.0 アカウント追加ダイアログの名前検索（S1-S12 過剰 / T1-T12 過小）
# ===========================================================================
UID_A = "U1a2b3c4d5e6f708192a3b4c5d6e7f809"
UID_B = "Uffeeddccbbaa99887766554433221100"


class TestSenderSearch(unittest.TestCase):

    def m(self, query, name, uid=UID_B):
        return routing.match_sender(query, name, uid)

    # --- 過剰マッチ系（当たってはいけない） ---
    def test_S1_no_kanji_reading(self):
        """漢字→読みの変換はしない"""
        self.assertFalse(self.m("やまだ", "山田"))
        self.assertFalse(self.m("ヤマダ", "山田太郎"))

    def test_S2_multi_terms_are_and(self):
        self.assertFalse(self.m("山田 花子", "山田太郎"))
        self.assertFalse(self.m("山田　花子", "山田 太郎"))

    def test_S3_order_matters_within_term(self):
        self.assertFalse(self.m("田中", "中田"))

    def test_S4_dakuten_not_ignored(self):
        """濁点の有無は別の文字（ハタ≠ハダ）"""
        self.assertFalse(self.m("はた", "ハダ"))
        self.assertFalse(self.m("ﾊﾀ", "ハダ"))

    def test_S5_uid_not_substring_match(self):
        """userId は前方一致のみ。途中の一致では当たらない"""
        self.assertFalse(self.m("ffeeddcc", "田中", UID_B))    # 先頭の U を除いた途中
        self.assertFalse(self.m("U1a2b3c4", "田中", UID_B))    # 別人の userId

    def test_S6_uid_short_prefix_does_not_hit_everyone(self):
        """全 userId は U で始まるので、短すぎる前方一致では当てない（u 1文字で全件ヒットしない）"""
        self.assertFalse(self.m("u", "田中", UID_B))
        self.assertFalse(self.m("U", "田中", UID_B))
        self.assertFalse(self.m("Uff", "田中", UID_B))

    def test_S7_similar_name(self):
        self.assertFalse(self.m("たなか", "たなべ"))
        self.assertFalse(self.m("薬局A", "薬局B"))

    def test_S8_non_string_inputs_no_exception(self):
        for name in (None, 123, ["x"], {}):
            self.assertFalse(self.m("山田", name, UID_B))
        self.assertFalse(routing.match_sender("山田", "田中", None))
        self.assertFalse(routing.match_sender("山田", "田中", 12345))

    def test_S9_empty_name_does_not_match_nonempty_query(self):
        self.assertFalse(self.m("a", ""))
        self.assertFalse(self.m("山", "   "))

    # --- 過小マッチ系（当たるべき） ---
    def test_T1_hiragana_katakana_halfwidth(self):
        for name in ("ヤマダ", "ﾔﾏﾀﾞ", "やまだ", "ヤマダ薬局", "株式会社ﾔﾏﾀﾞ"):
            self.assertTrue(self.m("やまだ", name), name)
        self.assertTrue(self.m("ヤマダ", "やまだ"))
        self.assertTrue(self.m("ﾔﾏﾀﾞ", "やまだ"))

    def test_T2_case_and_fullwidth_alnum(self):
        self.assertTrue(self.m("abc", "ＡＢＣ薬局"))
        self.assertTrue(self.m("ＡＢＣ", "abc薬局"))
        self.assertTrue(self.m("ABC", "aBc"))
        self.assertTrue(self.m("１２３", "店舗123"))

    def test_T3_name_side_spaces_ignored(self):
        self.assertTrue(self.m("山田太郎", "山田 太郎"))
        self.assertTrue(self.m("山田太郎", "山田　太郎"))
        self.assertTrue(self.m("山田太郎", " 山田\t太郎 "))

    def test_T4_query_spaces_split_and(self):
        self.assertTrue(self.m("山田 太郎", "山田太郎"))
        self.assertTrue(self.m("山田　太郎", "太郎山田"))   # AND は順不同
        self.assertTrue(self.m("  山田  ", "山田"))

    def test_T5_uid_prefix(self):
        self.assertTrue(self.m("U1a2b3c4", "U1a2b3c4", UID_A))   # 表示名=userId先頭8文字の行
        self.assertTrue(self.m("U1a2b3c4", "田中", UID_A))
        self.assertTrue(self.m("u1a2b3c4", "田中", UID_A))      # 大文字小文字
        self.assertTrue(self.m("Ｕ１ａ２", "田中", UID_A))       # 全角
        self.assertTrue(self.m(UID_A, "田中", UID_A))           # 完全一致

    def test_T6_zero_width_chars_ignored(self):
        self.assertTrue(self.m("山田", "山​田"))
        self.assertTrue(self.m("山​田", "山田"))
        self.assertTrue(self.m("山田", "﻿山田"))

    def test_T7_mixed_term_name_and_uid(self):
        """各語は 表示名の部分一致 または userId 前方一致 のどちらかで当たればよい"""
        self.assertTrue(self.m("田中 U1a2b", "田中", UID_A))
        self.assertFalse(self.m("田中 U1a2b", "田中", UID_B))

    def test_T8_long_vowel_and_symbols(self):
        self.assertTrue(self.m("らーめん", "ラーメン屋"))
        self.assertTrue(self.m("(株)", "（株）山田"))

    def test_T9_empty_query_matches_all(self):
        for q in ("", "   ", "　", None):
            self.assertTrue(routing.match_sender(q, "誰でも", UID_A), repr(q))
            self.assertTrue(routing.match_sender(q, None, UID_A), repr(q))

    # --- 一覧の構築と絞り込み ---
    def test_build_history_rows(self):
        ks = {
            UID_A: {"display_name": "山田", "last_received": "2026-11-01 10:00:00"},
            UID_B: {"display_name": "田中", "last_received": "2026-12-01 09:00:00"},
            "Uregistered000000000000000000000": {"display_name": "登録済み", "last_received": "x"},
            "Ubroken00000000000000000000000000": "壊れた値",
            "Unoname0000000000000000000000000": {"display_name": None, "last_received": None},
            "": {"display_name": "空userId", "last_received": "2026-12-02"},
        }
        rows = routing.build_history_rows(ks, {"Uregistered000000000000000000000"})
        uids = [r[0] for r in rows]
        self.assertNotIn("Uregistered000000000000000000000", uids)
        self.assertNotIn("", uids)                       # 登録できない空 userId は出さない
        self.assertEqual(uids[0], UID_B)                 # 新しい受信が上
        names = dict((r[0], r[1]) for r in rows)
        self.assertEqual(names["Ubroken00000000000000000000000000"], "Ubroken0")
        self.assertEqual(names["Unoname0000000000000000000000000"], "Unoname0")
        for r in rows:
            self.assertTrue(all(isinstance(x, str) for x in r), r)
        self.assertEqual(routing.build_history_rows(None, None), [])

    def test_filter_history_rows_keeps_order(self):
        rows = [(UID_B, "ヤマダ花子", "2"), (UID_A, "山田太郎", "1"),
                ("Uccc00000000000000000000000000000", "やまだ次郎", "0")]
        self.assertEqual(routing.filter_history_rows(rows, ""), rows)
        got = routing.filter_history_rows(rows, "やまだ")
        self.assertEqual([r[0] for r in got],
                         [UID_B, "Uccc00000000000000000000000000000"])
        self.assertEqual(routing.filter_history_rows(rows, "存在しない名前"), [])

    def test_filter_performance_500_rows(self):
        import time
        rows = [("U%032x" % i, "患者%03d ﾔﾏﾀﾞ" % i, "") for i in range(500)]
        t0 = time.perf_counter()
        for q in ("や", "やま", "やまだ", "やまだ 12", ""):
            routing.filter_history_rows(rows, q)
        self.assertLess(time.perf_counter() - t0, 0.5)


# ===========================================================================
# v1.6.0 ウィンドウサイズの記憶（W1-W12）
# ===========================================================================
class TestWindowSize(unittest.TestCase):
    D = (680, 760)       # 既定
    MIN = (680, 760)     # 最小
    SCREEN = (1920, 1080)

    def n(self, value, screen=SCREEN):
        return routing.normalize_window_size(value, self.D, self.MIN, screen)

    def test_W1_missing_returns_default(self):
        for v in (None, {}, [], "800x900", 123):
            self.assertEqual(self.n(v), self.D, repr(v))

    def test_W2_non_numeric_returns_default(self):
        for v in ({"width": "900", "height": 800}, {"width": None, "height": 800},
                  {"width": True, "height": 800}, {"width": float("nan"), "height": 800},
                  {"width": float("inf"), "height": 800}, {"width": [900], "height": 800}):
            self.assertEqual(self.n(v), self.D, repr(v))

    def test_W3_zero_or_negative_returns_default(self):
        for v in ({"width": 0, "height": 800}, {"width": 900, "height": -1},
                  {"width": -900, "height": -800}):
            self.assertEqual(self.n(v), self.D, repr(v))

    def test_W4_below_minimum_clamped_up(self):
        self.assertEqual(self.n({"width": 1, "height": 1}), self.MIN)
        self.assertEqual(self.n({"width": 500, "height": 900}), (680, 900))

    def test_W5_larger_than_screen_clamped(self):
        self.assertEqual(self.n({"width": 5000, "height": 4000}), (1920, 1080))
        self.assertEqual(self.n({"width": 900, "height": 4000}), (900, 1080))

    def test_W6_screen_smaller_than_minimum_keeps_minimum(self):
        """画面が最小サイズより小さい場合は最小を優先（設定欄・OKが見切れない）"""
        self.assertEqual(self.n({"width": 900, "height": 900}, screen=(640, 480)), self.MIN)

    def test_W7_valid_value_kept_and_float_truncated(self):
        self.assertEqual(self.n({"width": 900, "height": 1000}), (900, 1000))
        self.assertEqual(self.n({"width": 900.7, "height": 1000.2}), (900, 1000))

    def test_W8_unknown_screen_no_upper_clamp(self):
        for scr in (None, (0, 0), ("x", None)):
            self.assertEqual(self.n({"width": 3000, "height": 2000}, screen=scr), (3000, 2000))

    def test_W9_sanitize_keeps_only_known_valid_entries(self):
        raw = {
            "main": {"width": 900, "height": 800},
            "account_add": {"width": "x", "height": 1},
            "account_edit": {"width": 700, "height": 600, "x": 5},
            "bogus": {"width": 900, "height": 800},
        }
        self.assertEqual(routing.sanitize_window_sizes(raw), {
            "main": {"width": 900, "height": 800},
            "account_edit": {"width": 700, "height": 600},
        })
        for bad in (None, [], "x", 1):
            self.assertEqual(routing.sanitize_window_sizes(bad), {})

    def test_W10_sanitize_drops_absurd_sizes(self):
        self.assertEqual(routing.sanitize_window_sizes(
            {"main": {"width": 10 ** 9, "height": 800}}), {})

    def test_W11_should_record_only_normal_visible(self):
        f = routing.should_record_window_size
        self.assertTrue(f("normal", True, 900, 800, self.MIN))
        self.assertFalse(f("zoomed", True, 1920, 1040, self.MIN))     # 最大化中は記憶しない
        self.assertFalse(f("iconic", True, 900, 800, self.MIN))       # 最小化
        self.assertFalse(f("withdrawn", False, 900, 800, self.MIN))   # トレイ格納・--autostart
        self.assertFalse(f("normal", False, 900, 800, self.MIN))      # 非表示
        self.assertFalse(f("normal", True, 1, 1, self.MIN))           # 1x1
        self.assertFalse(f("normal", True, 679, 800, self.MIN))       # 最小未満

    def test_W12_should_record_bad_inputs_no_exception(self):
        f = routing.should_record_window_size
        self.assertFalse(f(None, True, 900, 800, self.MIN))
        self.assertFalse(f("normal", True, "900", 800, self.MIN))
        self.assertTrue(f("normal", True, 900, 800, None))


# ===========================================================================
# v1.6.2 小さいサイズへの縮小・画面に収める・スクロールバー判定（X1-X12）
# ===========================================================================
class TestWindowFit(unittest.TestCase):
    D = (680, 760)       # 既定（初期サイズ）
    MIN = (400, 250)     # v1.6.2 の小さな下限（値そのものは app 側の定数）

    def n(self, value, limit=(1904, 1040)):
        return routing.normalize_window_size(value, self.D, self.MIN, limit)

    def test_X1_small_saved_size_restored(self):
        """初期サイズより小さい記憶値も、そのまま復元する（v1.6.1 までは初期サイズへ戻っていた）"""
        self.assertEqual(self.n({"width": 450, "height": 300}), (450, 300))
        self.assertEqual(self.n({"width": 400, "height": 250}), (400, 250))

    def test_X2_below_new_minimum_raised(self):
        self.assertEqual(self.n({"width": 399, "height": 249}), self.MIN)
        self.assertEqual(self.n({"width": 1, "height": 1}), self.MIN)

    def test_X3_old_config_values_kept(self):
        """v1.6.0/1.6.1 が書いた値（初期サイズ以上）はそのまま読める"""
        self.assertEqual(self.n({"width": 680, "height": 760}), (680, 760))
        self.assertEqual(self.n({"width": 900, "height": 1000}), (900, 1000))

    def test_X4_default_shrinks_to_small_screen(self):
        """表示倍率 125%/150% のノートPC（作業領域が初期サイズより小さい）でも画面に収める"""
        # 1366x768 @125% → 論理 1093x614、タスクバー 40・枠の余白を引いた残り
        self.assertEqual(self.n(None, limit=(1077, 534)), (680, 534))
        # 1366x768 @150% → 論理 911x512
        self.assertEqual(self.n(None, limit=(895, 432)), (680, 432))
        self.assertEqual(self.n({"width": 900, "height": 1000}, limit=(895, 432)), (895, 432))

    def test_X5_limit_smaller_than_minimum_keeps_minimum(self):
        self.assertEqual(self.n(None, limit=(300, 200)), self.MIN)

    def test_X6_sanitize_work_area_valid(self):
        f = routing.sanitize_work_area
        self.assertEqual(f((0, 0, 1920, 1040), (1920, 1080)), (0, 0, 1920, 1040))
        # 左側タスクバー
        self.assertEqual(f((60, 0, 1920, 1080), (1920, 1080)), (60, 0, 1920, 1080))
        # 上側タスクバー
        self.assertEqual(f((0, 40, 1093, 614), (1093, 614)), (0, 40, 1093, 614))

    def test_X7_sanitize_work_area_clamped_to_screen(self):
        """作業領域が Tk の画面より大きく返る（倍率の扱いが食い違う）場合は画面内に収める"""
        f = routing.sanitize_work_area
        self.assertEqual(f((0, 0, 1366, 728), (1093, 614)), (0, 0, 1093, 614))

    def test_X8_sanitize_work_area_invalid_falls_back_to_screen(self):
        f = routing.sanitize_work_area
        for bad in (None, (), (0, 0, 0, 0), (10, 10, 5, 5), ("0", 0, 100, 100),
                    (0, 0, float("nan"), 100), (0, 0, 50, 50), [0, 0], 5):
            self.assertEqual(f(bad, (1366, 768)), (0, 0, 1366, 768), repr(bad))
        self.assertIsNone(f(None, None))
        self.assertIsNone(f(None, (0, 0)))

    def test_X9_client_limit(self):
        f = routing.client_size_limit
        self.assertEqual(f((0, 0, 1093, 574), (16, 40)), (1077, 534))
        self.assertEqual(f((60, 0, 1920, 1080), (16, 40)), (1844, 1040))
        self.assertIsNone(f(None, (16, 40)))
        self.assertEqual(f((0, 0, 10, 10), (16, 40)), (1, 1))   # 異常に小さくても 0 以下にしない

    def test_X10_clamp_position_inside_work_area(self):
        f = routing.clamp_window_position
        work = (0, 0, 1093, 574)
        self.assertEqual(f(100, 50, 696, 500, work), (100, 50))        # 収まっていればそのまま
        self.assertEqual(f(100, 200, 696, 500, work), (100, 74))       # 下にはみ出す → 上へ
        self.assertEqual(f(600, 50, 696, 500, work), (397, 50))        # 右にはみ出す → 左へ
        self.assertEqual(f(-50, -30, 696, 500, work), (0, 0))          # 左上にはみ出す
        # 窓が作業領域より大きい → 左上（タイトルバー）を見える位置へ
        self.assertEqual(f(100, 100, 2000, 2000, work), (0, 0))
        self.assertEqual(f(10, 10, 300, 200, (60, 40, 1920, 1080)), (60, 40))

    def test_X11_clamp_position_unknown_work_area(self):
        f = routing.clamp_window_position
        self.assertEqual(f(100, 200, 696, 500, None), (100, 200))
        self.assertEqual(f(-5, -7, 696, 500, None), (0, 0))

    def test_X12_scrollbars_needed(self):
        f = routing.scrollbars_needed   # (枠の幅, 高さ, 中身の幅, 高さ, 縦バー幅, 横バー高さ) → (縦, 横)
        # 出さない（過剰に出ない）
        self.assertEqual(f(680, 700, 680, 700, 17, 17), (False, False))   # ぴったり
        self.assertEqual(f(900, 900, 680, 700, 17, 17), (False, False))   # 余裕
        self.assertEqual(f(680, 700, 600, 700, 17, 17), (False, False))
        self.assertEqual(f(680, 700, 680, 10, 17, 17), (False, False))
        self.assertEqual(f(680, 700, 1, 1, 17, 17), (False, False))
        # 出す（不足を見逃さない）
        self.assertEqual(f(680, 699, 600, 700, 17, 17), (True, False))    # 1px 足りない
        self.assertEqual(f(679, 700, 680, 600, 17, 17), (False, True))
        self.assertEqual(f(400, 300, 680, 700, 17, 17), (True, True))
        # 縦バーを出した分だけ幅が足りなくなる → 横も必要
        self.assertEqual(f(680, 600, 670, 700, 17, 17), (True, True))
        # 横バーを出した分だけ高さが足りなくなる → 縦も必要
        self.assertEqual(f(600, 690, 700, 680, 17, 17), (True, True))
        # 異常値でも例外にしない
        self.assertEqual(f(0, 0, 680, 700, 17, 17), (False, False))
        self.assertEqual(f(None, 700, 680, 700, 17, 17), (False, False))


if __name__ == "__main__":
    unittest.main(verbosity=2)
