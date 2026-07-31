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

    def test_B3_no_yakushimaru_pipeline_completes(self):
        """B3: 薬師丸未設定でも保存・印刷・返信の計画は正常（薬師丸のみスキップ）"""
        d = routing.resolve_routing("U123", ACCOUNTS, default_save_folder="D:\\d")
        plan = routing.plan_pipeline(d, print_enabled=True,
                                     printer_name="PR-1", yakushimaru_folder="")
        self.assertFalse(plan.do_yakushimaru)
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
        """薬師丸/返信/プリンター/保存先/print_enabled/登録有無の全組み合わせで例外なし"""
        yaku_opts = ["", "D:\\yaku"]
        reply_opts = ["", "ありがとうございます"]
        printer_opts = ["", "Canon XX"]
        folder_opts = ["", "D:\\save"]
        print_opts = [True, False]
        account_opts = [[], ACCOUNTS]
        user_opts = ["", "U123", "Uunknown"]

        count = 0
        for yaku, rep, prn, fol, pen, accs, uid in itertools.product(
                yaku_opts, reply_opts, printer_opts, folder_opts,
                print_opts, account_opts, user_opts):
            d = routing.resolve_routing(uid, accs,
                                        default_save_folder=fol,
                                        default_copies=1,
                                        default_reply_message=rep)
            plan = routing.plan_pipeline(d, print_enabled=pen,
                                         printer_name=prn,
                                         yakushimaru_folder=yaku)
            # 不変条件
            self.assertGreaterEqual(plan.copies, 1)
            self.assertEqual(plan.do_yakushimaru, bool(yaku))
            self.assertEqual(plan.do_print, pen)
            if plan.reply_message is not None:
                self.assertTrue(plan.reply_message.strip())
            count += 1
        self.assertEqual(count, 2 * 2 * 2 * 2 * 2 * 2 * 3)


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


if __name__ == "__main__":
    unittest.main(verbosity=2)
