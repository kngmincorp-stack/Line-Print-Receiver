# -*- coding: utf-8 -*-
"""relay_client.py の unit test（純粋ロジックのみ。実HTTP・実Worker不要）

対象: イベントパース（parse_poll_response）/ dedup（is_processed, add_processed）
      / ACK対象選定（select_ack_keys）
中継経由でも「textは記録のみ・画像のみ処理」が崩れないことは
test_routing.py の classify_event / should_record_sender が保証する
（中継はイベントJSONを素通しするだけで判定ロジックは共通）。
"""
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import relay_client  # noqa: E402
import routing       # noqa: E402


class TestParsePollResponse(unittest.TestCase):

    def test_valid_response(self):
        data = {"events": [
            {"key": "evt:100_A", "event": {"type": "message",
                                           "message": {"type": "image", "id": "A"}}},
            {"key": "evt:101_B", "event": {"type": "message",
                                           "message": {"type": "text", "id": "B"}}},
        ]}
        out = relay_client.parse_poll_response(data)
        self.assertEqual(len(out), 2)
        self.assertEqual(out[0][0], "evt:100_A")
        self.assertEqual(out[1][1]["message"]["type"], "text")

    def test_empty_and_malformed_top_level(self):
        """dict以外・events欠落・events非list → [] （例外なし）"""
        for bad in (None, "", 123, [], {}, {"events": None},
                    {"events": "x"}, {"events": {}}):
            self.assertEqual(relay_client.parse_poll_response(bad), [])

    def test_malformed_items_skipped(self):
        """壊れた要素はスキップし、正常な要素だけ返す"""
        data = {"events": [
            None,                                            # 非dict
            "text",                                          # 非dict
            {"key": "evt:1_ok", "event": {"type": "message"}},  # 正常
            {"event": {"type": "message"}},                  # key欠落
            {"key": 123, "event": {}},                       # key非文字列
            {"key": "bad:prefix", "event": {}},              # プレフィックス不正
            {"key": "evt:2_x", "event": "not-a-dict"},       # event非dict
            {"key": "evt:3_x"},                              # event欠落
        ]}
        out = relay_client.parse_poll_response(data)
        self.assertEqual(out, [("evt:1_ok", {"type": "message"})])

    def test_relayed_text_event_flows_to_common_routing(self):
        """中継経由のtextイベントも共通ロジックで「記録のみ・処理なし」になる"""
        data = {"events": [{"key": "evt:1_t", "event": {
            "type": "message",
            "source": {"type": "user", "userId": "Utext"},
            "message": {"type": "text", "id": "T1", "text": "hi"},
        }}]}
        [(key, ev)] = relay_client.parse_poll_response(data)
        ok, _ = routing.classify_event(ev)
        self.assertFalse(ok)                                  # 印刷・返信は発火しない
        self.assertTrue(routing.should_record_sender(ev))     # known_senders記録は機能


class TestSelectAckKeys(unittest.TestCase):

    def test_done_and_skip_are_acked(self):
        ack, counts = relay_client.select_ack_keys(
            [("evt:1", "done"), ("evt:2", "skip")], {})
        self.assertEqual(ack, ["evt:1", "evt:2"])
        self.assertEqual(counts, {})

    def test_retry_not_acked_until_max_fails(self):
        """retry は max_fails 回目まで ACK されず、失敗回数が累積する"""
        counts = {}
        for i in range(1, relay_client.MAX_FAILS):
            ack, counts = relay_client.select_ack_keys([("evt:r", "retry")], counts)
            self.assertEqual(ack, [], f"{i}回目でACKされてしまった")
            self.assertEqual(counts["evt:r"], i)
        # MAX_FAILS 回目 → 諦めて ACK、カウンタ除去
        ack, counts = relay_client.select_ack_keys([("evt:r", "retry")], counts)
        self.assertEqual(ack, ["evt:r"])
        self.assertNotIn("evt:r", counts)

    def test_success_after_retry_clears_count(self):
        """一度 retry しても次で done になればカウンタは消える"""
        ack, counts = relay_client.select_ack_keys([("evt:x", "retry")], {})
        self.assertEqual(counts, {"evt:x": 1})
        ack, counts = relay_client.select_ack_keys([("evt:x", "done")], counts)
        self.assertEqual(ack, ["evt:x"])
        self.assertEqual(counts, {})

    def test_mixed_results(self):
        ack, counts = relay_client.select_ack_keys(
            [("evt:a", "done"), ("evt:b", "retry"), ("evt:c", "skip")],
            {"evt:old": 2})
        self.assertEqual(ack, ["evt:a", "evt:c"])
        self.assertEqual(counts, {"evt:old": 2, "evt:b": 1})

    def test_non_destructive_and_bad_inputs(self):
        """fail_counts は非破壊。key非文字列・fail_counts非dictでも例外なし"""
        original = {"evt:b": 1}
        ack, counts = relay_client.select_ack_keys([("evt:b", "retry")], original)
        self.assertEqual(original, {"evt:b": 1})  # 元は不変
        self.assertEqual(counts, {"evt:b": 2})
        ack, counts = relay_client.select_ack_keys(
            [(123, "done"), ("evt:x", "done")], None)
        self.assertEqual(ack, ["evt:x"])

    def test_unknown_status_is_acked(self):
        """未知のstatusは滞留させずACK（無限ループ防止の安全側）"""
        ack, _ = relay_client.select_ack_keys([("evt:u", "???")], {})
        self.assertEqual(ack, ["evt:u"])


class TestBackoffSeconds(unittest.TestCase):
    """v1.3.2 起動時ネットワーク待ちのバックオフ純粋ロジック"""

    def test_schedule_progression(self):
        """10→30→60→120→300秒、以後は最大5分で頭打ち"""
        expected = [10, 30, 60, 120, 300, 300, 300]
        self.assertEqual([relay_client.backoff_seconds(i) for i in range(7)], expected)
        self.assertEqual(relay_client.backoff_seconds(100), 300)

    def test_invalid_inputs_safe(self):
        """負数・非数値でも例外なし（先頭値にフォールバック）"""
        self.assertEqual(relay_client.backoff_seconds(-1), 10)
        self.assertEqual(relay_client.backoff_seconds(None), 10)
        self.assertEqual(relay_client.backoff_seconds("abc"), 10)
        self.assertEqual(relay_client.backoff_seconds("3"), 120)  # 数値文字列は解釈

    def test_custom_schedule(self):
        self.assertEqual(relay_client.backoff_seconds(0, schedule=(5,)), 5)
        self.assertEqual(relay_client.backoff_seconds(9, schedule=(5, 7)), 7)


class TestProcessedDedup(unittest.TestCase):

    def test_add_and_check(self):
        ids = []
        ids = relay_client.add_processed(ids, "M1")
        ids = relay_client.add_processed(ids, "M2")
        self.assertTrue(relay_client.is_processed(ids, "M1"))
        self.assertFalse(relay_client.is_processed(ids, "M3"))

    def test_duplicate_not_readded(self):
        ids = relay_client.add_processed(["M1"], "M1")
        self.assertEqual(ids, ["M1"])

    def test_rotation_fifo(self):
        """上限超過で古いIDから捨てる（ローテーション）"""
        ids = []
        for i in range(10):
            ids = relay_client.add_processed(ids, f"M{i}", max_size=5)
        self.assertEqual(len(ids), 5)
        self.assertEqual(ids, ["M5", "M6", "M7", "M8", "M9"])
        self.assertFalse(relay_client.is_processed(ids, "M0"))  # 古いIDは追い出し
        self.assertTrue(relay_client.is_processed(ids, "M9"))

    def test_bad_inputs_no_exception(self):
        """空ID・型不正でも例外なし"""
        self.assertEqual(relay_client.add_processed(None, "M1"), ["M1"])
        self.assertEqual(relay_client.add_processed(["M1"], ""), ["M1"])
        self.assertEqual(relay_client.add_processed("bad", "M1"), ["M1"])
        self.assertFalse(relay_client.is_processed(None, "M1"))
        self.assertFalse(relay_client.is_processed(["M1"], ""))
        self.assertFalse(relay_client.is_processed("bad-type", "M1"))

    def test_non_destructive(self):
        original = ["M1"]
        result = relay_client.add_processed(original, "M2")
        self.assertEqual(original, ["M1"])
        self.assertEqual(result, ["M1", "M2"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
