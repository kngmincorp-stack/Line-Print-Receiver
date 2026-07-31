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

    def test_non_message_events_not_recorded(self):
        """follow/postback 等の非 message イベントは記録しない"""
        for etype in ("follow", "unfollow", "postback", "join"):
            ev = {"type": etype, "source": {"type": "user", "userId": "U123"}}
            self.assertFalse(routing.should_record_sender(ev), etype)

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


if __name__ == "__main__":
    unittest.main(verbosity=2)
