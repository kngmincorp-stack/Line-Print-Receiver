# -*- coding: utf-8 -*-
"""複数枚画像→1つのPDF統合（v1.4.0）の unit test

routing.py の M1-M14 adversarial シナリオ（純粋ロジック）、
pdf_merge.py（Pillow I/O: EXIF正立化・RGBA白背景・連番回避）、
app.pyw のアプリ層（登録・確定・元画像削除・saved_files付け替え・
OFF時の現行挙動・終了時フラッシュ）を検証する。

実行: python -m pytest tests/ -v   （pytest が無ければ python -m unittest discover tests -v）
"""
import importlib.util
import io
import math
import os
import sys
import time
import unittest

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
APP_PATH = os.path.join(BASE_DIR, "app.pyw")
sys.path.insert(0, BASE_DIR)

import routing     # noqa: E402
import pdf_merge   # noqa: E402

from PIL import Image  # noqa: E402  （本体依存に含まれる。テストでも画像生成に使用）


def _load_app_module(name="appmod_merge"):
    spec = importlib.util.spec_from_file_location(name, APP_PATH)
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


_app_module = _load_app_module()


def make_app(module, retries=3):
    """LinePrintReceiver を生成する（Tk生成の環境起因flake対策リトライ付き）。

    この環境では tk.Tk() が稀に「couldn't read file init.tcl」（Tclランタイムの
    一時的な読込失敗。既存テストでも発生する既知の環境事象）で落ちるため、
    短い待機を挟んで再試行する。アプリ本体のバグ検出には影響しない。
    """
    last = None
    for _ in range(retries):
        try:
            return module.LinePrintReceiver(autostart=True)
        except Exception as e:  # TclError 含む
            last = e
            time.sleep(0.3)
    raise last


def make_jpeg_bytes(color="white", size=(40, 20)):
    buf = io.BytesIO()
    Image.new("RGB", size, color).save(buf, "JPEG")
    return buf.getvalue()


def write_jpeg(path, color="white", size=(40, 20)):
    Image.new("RGB", size, color).save(path, "JPEG")
    return path


def count_pdf_pages(pdf_path):
    """Pillow生成PDFのページ数（/Type /Page の出現数 - /Type /Pages の出現数）"""
    with open(pdf_path, "rb") as f:
        data = f.read()
    return data.count(b"/Type /Page") - data.count(b"/Type /Pages")


def extract_first_embedded_jpeg(pdf_path):
    """Pillow生成PDFから最初の埋め込みJPEG（DCTDecodeストリーム）を取り出す"""
    with open(pdf_path, "rb") as f:
        data = f.read()
    start = data.find(b"\xff\xd8\xff")
    end = data.find(b"\xff\xd9", start)
    assert start != -1 and end != -1, "埋め込みJPEGが見つからない"
    return Image.open(io.BytesIO(data[start:end + 2]))


def psnr_db(img_a, img_b):
    """2画像のPSNR(dB)。完全一致は inf。"""
    a = img_a.convert("RGB").tobytes()
    b = img_b.convert("RGB").tobytes()
    assert len(a) == len(b), "サイズ不一致"
    mse = sum((x - y) ** 2 for x, y in zip(a, b)) / len(a)
    if mse == 0:
        return float("inf")
    return 10 * math.log10(255 * 255 / mse)


def write_prescription_like_jpeg(path, size=(160, 120)):
    """処方箋様のテスト画像（白地+黒罫線+文字様矩形+グレー帯）をJPEG保存"""
    from PIL import ImageDraw
    img = Image.new("RGB", size, "white")
    d = ImageDraw.Draw(img)
    w, h = size
    for y in range(10, h, 20):                     # 罫線
        d.line([(5, y), (w - 5, y)], fill=(0, 0, 0), width=1)
    for x in range(8, w - 20, 24):                 # 文字様の小矩形
        d.rectangle([x, 14, x + 12, 22], fill=(30, 30, 30))
        d.rectangle([x + 2, 54, x + 10, 66], fill=(80, 80, 80))
    d.rectangle([0, h - 18, w, h - 8], fill=(200, 200, 200))  # グレー帯
    img.save(path, "JPEG", quality=92)
    return path


# ===========================================================================
# 純粋ロジック（routing.py）
# ===========================================================================
class TestNormalizeMergeWait(unittest.TestCase):
    """M10: 待ち秒数の正規化（不正値で窓が壊れない）"""

    def test_default_and_range(self):
        self.assertEqual(routing.normalize_merge_wait_seconds(None), 120)
        self.assertEqual(routing.normalize_merge_wait_seconds(120), 120)
        self.assertEqual(routing.normalize_merge_wait_seconds(10), 10)
        self.assertEqual(routing.normalize_merge_wait_seconds(600), 600)

    def test_clamp(self):
        self.assertEqual(routing.normalize_merge_wait_seconds(9), 10)
        self.assertEqual(routing.normalize_merge_wait_seconds(0), 10)
        self.assertEqual(routing.normalize_merge_wait_seconds(-5), 10)
        self.assertEqual(routing.normalize_merge_wait_seconds(601), 600)
        self.assertEqual(routing.normalize_merge_wait_seconds(99999), 600)

    def test_invalid_types(self):
        self.assertEqual(routing.normalize_merge_wait_seconds("abc"), 120)
        self.assertEqual(routing.normalize_merge_wait_seconds(True), 120)
        self.assertEqual(routing.normalize_merge_wait_seconds({}), 120)
        self.assertEqual(routing.normalize_merge_wait_seconds("60"), 60)  # config手編集耐性
        # fallback も不正なら 120
        self.assertEqual(routing.normalize_merge_wait_seconds(None, fallback="x"), 120)


class TestAddToMergeGroup(unittest.TestCase):

    def test_append_order_is_page_order(self):
        """受信順 = ページ順（append のみ）"""
        g = {}
        g = routing.add_to_merge_group(g, "U1", "a.jpg", 100.0)
        g = routing.add_to_merge_group(g, "U1", "b.jpg", 110.0)
        g = routing.add_to_merge_group(g, "U1", "c.jpg", 120.0)
        self.assertEqual(g["U1"]["paths"], ["a.jpg", "b.jpg", "c.jpg"])
        self.assertEqual(g["U1"]["last_received"], 120.0)  # 新着毎にリセット

    def test_M2_interleave_users_are_independent(self):
        """M2: A,B,A の interleave → Aは2枚、Bは1枚。Bの受信でAのタイマーは動かない"""
        g = {}
        g = routing.add_to_merge_group(g, "Ua", "a1.jpg", 100.0)
        g = routing.add_to_merge_group(g, "Ub", "b1.jpg", 105.0)
        g = routing.add_to_merge_group(g, "Ua", "a2.jpg", 110.0)
        self.assertEqual(g["Ua"]["paths"], ["a1.jpg", "a2.jpg"])
        self.assertEqual(g["Ub"]["paths"], ["b1.jpg"])
        self.assertEqual(g["Ua"]["last_received"], 110.0)
        self.assertEqual(g["Ub"]["last_received"], 105.0)  # Aの受信で変わらない

    def test_M3_empty_user_id_not_grouped(self):
        """M3: userId 空（グループ発言等）→ 登録しない（誤って束ねない）"""
        g = routing.add_to_merge_group({}, "", "a.jpg", 100.0)
        self.assertEqual(g, {})
        g = routing.add_to_merge_group({}, None, "a.jpg", 100.0)
        self.assertEqual(g, {})

    def test_M4_duplicate_path_recorded_once(self):
        """M4: 同一パスの二重登録 → 1回だけ（同じ画像が2ページにならない）"""
        g = routing.add_to_merge_group({}, "U1", "a.jpg", 100.0)
        g = routing.add_to_merge_group(g, "U1", "a.jpg", 110.0)
        self.assertEqual(g["U1"]["paths"], ["a.jpg"])
        self.assertEqual(g["U1"]["last_received"], 110.0)  # タイマーは更新

    def test_M8_broken_inputs_no_exception(self):
        """M8: groups 破損・不正引数でも例外なし"""
        self.assertEqual(routing.add_to_merge_group(None, "U1", "", 100.0), {})
        self.assertEqual(routing.add_to_merge_group("bad", "U1", "a.jpg", "x"), {})
        g = routing.add_to_merge_group({"U9": "broken", 5: {}}, "U1", "a.jpg", 100.0)
        self.assertEqual(list(g.keys()), ["U1"])  # 破損エントリは持ち越さない

    def test_non_destructive(self):
        g0 = {"U1": {"paths": ["a.jpg"], "last_received": 100.0}}
        g1 = routing.add_to_merge_group(g0, "U1", "b.jpg", 110.0)
        self.assertEqual(g0["U1"]["paths"], ["a.jpg"])   # 元は不変
        self.assertEqual(g1["U1"]["paths"], ["a.jpg", "b.jpg"])


class TestSelectGroupsToFinalize(unittest.TestCase):

    def test_M5_M6_window_boundary(self):
        """M5/M6: 窓境界 — N秒未満は keep、ちょうどN秒で確定（>= 判定）"""
        g = {"U1": {"paths": ["a.jpg", "b.jpg"], "last_received": 1000.0}}
        due, keep = routing.select_groups_to_finalize(g, 1000.0 + 119.999, 120)
        self.assertEqual(due, [])
        self.assertIn("U1", keep)
        due, keep = routing.select_groups_to_finalize(g, 1000.0 + 120.0, 120)
        self.assertEqual(len(due), 1)
        self.assertEqual(due[0][0], "U1")
        self.assertEqual(keep, {})

    def test_M2_interleave_finalizes_independently(self):
        """M2: Aは確定・Bはまだ窓内 → Aのみ due"""
        g = {"Ua": {"paths": ["a1", "a2"], "last_received": 1000.0},
             "Ub": {"paths": ["b1"], "last_received": 1100.0}}
        due, keep = routing.select_groups_to_finalize(g, 1130.0, 120)
        self.assertEqual([u for u, _ in due], ["Ua"])
        self.assertIn("Ub", keep)

    def test_M1_race_new_arrival_after_pop_is_new_group(self):
        """M1: 確定で取り出した後に同一userIdの新着 → 新グループ（二重統合・混入なし）"""
        g = {"U1": {"paths": ["a.jpg", "b.jpg"], "last_received": 1000.0}}
        due, keep = routing.select_groups_to_finalize(g, 1200.0, 120)
        self.assertEqual(due[0][1]["paths"], ["a.jpg", "b.jpg"])
        # 確定処理中に新着（app は keep を新状態として差し替えている）
        keep2 = routing.add_to_merge_group(keep, "U1", "c.jpg", 1201.0)
        self.assertEqual(keep2["U1"]["paths"], ["c.jpg"])          # 新グループ
        self.assertEqual(due[0][1]["paths"], ["a.jpg", "b.jpg"])   # 確定側は不変

    def test_M7_broken_last_received_flushed(self):
        """M7: last_received 不正 → 永久滞留させず確定側へ"""
        g = {"U1": {"paths": ["a.jpg"], "last_received": "broken"}}
        due, keep = routing.select_groups_to_finalize(g, 1000.0, 120)
        self.assertEqual([u for u, _ in due], ["U1"])
        self.assertEqual(keep, {})

    def test_M9_negative_elapsed_kept(self):
        """M9: 時計を戻された（経過が負）→ 確定しない（keep）"""
        g = {"U1": {"paths": ["a.jpg"], "last_received": 5000.0}}
        due, keep = routing.select_groups_to_finalize(g, 1000.0, 120)
        self.assertEqual(due, [])
        self.assertIn("U1", keep)

    def test_M8_broken_groups_no_exception(self):
        """M8: 全体非dict・エントリ非dictでも例外なし"""
        due, keep = routing.select_groups_to_finalize(None, 1000.0, 120)
        self.assertEqual((due, keep), ([], {}))
        due, keep = routing.select_groups_to_finalize(
            {"U1": "broken", 5: {"paths": []}}, 1000.0, 120)
        self.assertEqual((due, keep), ([], {}))
        # now が不正 → 全て keep（何も確定しないが失わない）
        due, keep = routing.select_groups_to_finalize(
            {"U1": {"paths": ["a"], "last_received": 1.0}}, "bad", 120)
        self.assertEqual(due, [])
        self.assertIn("U1", keep)

    def test_M11_single_image_group_included_in_due(self):
        """M11: 1枚だけのグループも確定対象（掃除される。PDF化は app 側で抑止）"""
        g = {"U1": {"paths": ["only.jpg"], "last_received": 1000.0}}
        due, keep = routing.select_groups_to_finalize(g, 2000.0, 120)
        self.assertEqual(len(due), 1)
        self.assertEqual(keep, {})


class TestSplitBacklogGroup(unittest.TestCase):
    """M15-M17: バックログ分割（イベント送信時刻差による別回送信の混合防止）"""

    def _group_with_event_ts(self, ev_ts_ms):
        g = routing.add_to_merge_group({}, "U1", "a.jpg", 1000.0,
                                       event_ts_ms=ev_ts_ms)
        return g

    def test_M15_gap_over_wait_splits(self):
        """イベント時刻差が待ち秒数を超える → 既存グループを取り出す"""
        g = self._group_with_event_ts(1_000_000)              # 送信 1000秒
        new_ts_ms = 1_000_000 + (120 + 1) * 1000              # +121秒
        rest, split = routing.split_backlog_group(g, "U1", new_ts_ms, 120)
        self.assertIsNotNone(split)
        self.assertEqual(split["paths"], ["a.jpg"])
        self.assertNotIn("U1", rest)
        # 分割後の新規登録は新グループ（前グループと混合しない）
        rest = routing.add_to_merge_group(rest, "U1", "b.jpg", 2000.0,
                                          event_ts_ms=new_ts_ms)
        self.assertEqual(rest["U1"]["paths"], ["b.jpg"])

    def test_M17_gap_exactly_wait_no_split(self):
        """境界: 差がちょうど待ち秒数 → 分割しない（「超える」のみ）"""
        g = self._group_with_event_ts(1_000_000)
        rest, split = routing.split_backlog_group(
            g, "U1", 1_000_000 + 120 * 1000, 120)
        self.assertIsNone(split)
        self.assertIn("U1", rest)

    def test_M17_gap_under_wait_no_split(self):
        g = self._group_with_event_ts(1_000_000)
        rest, split = routing.split_backlog_group(
            g, "U1", 1_000_000 + 5000, 120)
        self.assertIsNone(split)

    def test_M17_negative_gap_no_split(self):
        """順序逆転（新着の送信時刻が過去）→ 分割しない"""
        g = self._group_with_event_ts(1_000_000)
        rest, split = routing.split_backlog_group(g, "U1", 500_000, 120)
        self.assertIsNone(split)
        self.assertIn("U1", rest)

    def test_M16_missing_new_timestamp_no_split(self):
        """新着側 timestamp 欠損・破損・bool → 分割しない（現行挙動フォールバック）"""
        g = self._group_with_event_ts(1_000_000)
        for bad in (None, "broken", True):
            rest, split = routing.split_backlog_group(g, "U1", bad, 120)
            self.assertIsNone(split, f"ts={bad!r} で分割された")
            self.assertIn("U1", rest)

    def test_M16_missing_prev_timestamp_no_split(self):
        """既存側 last_event_ts 欠損（timestamp無しで登録された）→ 分割しない"""
        g = routing.add_to_merge_group({}, "U1", "a.jpg", 1000.0,
                                       event_ts_ms=None)
        self.assertIsNone(g["U1"]["last_event_ts"])
        rest, split = routing.split_backlog_group(g, "U1", 999_000_000, 120)
        self.assertIsNone(split)
        self.assertIn("U1", rest)

    def test_no_group_or_broken_inputs_no_exception(self):
        """グループ不在・userId空・groups破損でも例外なし"""
        rest, split = routing.split_backlog_group({}, "U1", 1_000_000, 120)
        self.assertEqual((rest, split), ({}, None))
        rest, split = routing.split_backlog_group(None, "", 1_000_000, 120)
        self.assertEqual((rest, split), ({}, None))
        rest, split = routing.split_backlog_group(
            {"U1": "broken"}, "U1", 1_000_000, 120)
        self.assertIsNone(split)

    def test_last_event_ts_updated_per_arrival(self):
        """last_event_ts は新着毎に更新される（バッチ内の連続画像は分割されない）"""
        g = routing.add_to_merge_group({}, "U1", "a.jpg", 1000.0,
                                       event_ts_ms=1_000_000)
        g = routing.add_to_merge_group(g, "U1", "b.jpg", 1001.0,
                                       event_ts_ms=1_010_000)  # +10秒
        self.assertEqual(g["U1"]["last_event_ts"], 1010.0)
        # 2枚目から+115秒（1枚目からは+125秒）→ 直前比で判定するので分割しない
        rest, split = routing.split_backlog_group(
            g, "U1", 1_010_000 + 115_000, 120)
        self.assertIsNone(split)


class TestMergeableImageExt(unittest.TestCase):
    """M18: まとめ対象拡張子フィルタ（.jpg/.jpeg/.png のみ）"""

    def test_mergeable_extensions(self):
        for p in (r"D:\x\a.jpg", "a.jpeg", "a.png", "A.JPG", "a.PNG",
                  r"D:\日本語\LINE_田中_20260803_abcd.Jpeg"):
            self.assertTrue(routing.is_mergeable_image(p), p)

    def test_non_mergeable_extensions(self):
        for p in ("a.gif", "a.webp", "a.GIF", "a.bmp", "a.pdf",
                  "a.jpg.part", "noext", "", None, 123):
            self.assertFalse(routing.is_mergeable_image(p), repr(p))


class TestBuildPdfFilename(unittest.TestCase):

    def test_M12_follows_current_naming(self):
        """M12: 1枚目のファイル名（現行命名規則）+ _全N枚.pdf"""
        name = routing.build_pdf_filename(
            r"D:\line\LINE_田中_20260803_120000_abcd1234.jpg", 3)
        self.assertEqual(name, "LINE_田中_20260803_120000_abcd1234_全3枚.pdf")

    def test_M13_broken_paths_no_exception(self):
        """M13: 拡張子なし・空・非文字列でも例外なし"""
        self.assertEqual(routing.build_pdf_filename("noext", 2), "noext_全2枚.pdf")
        self.assertTrue(routing.build_pdf_filename("", 2).endswith("_全2枚.pdf"))
        self.assertTrue(routing.build_pdf_filename(None, 0).endswith(".pdf"))


# ===========================================================================
# pdf_merge.py（Pillow I/O）
# ===========================================================================
class TestPdfMerge(unittest.TestCase):

    def setUp(self):
        import tempfile as _tf
        self.tmpdir = _tf.mkdtemp(prefix="lineprint_pdftest_")

    def tearDown(self):
        import shutil as _sh
        _sh.rmtree(self.tmpdir, ignore_errors=True)

    def _p(self, name):
        return os.path.join(self.tmpdir, name)

    def test_merge_two_jpegs_page_order(self):
        """2枚のJPEG → 2ページのPDF（受信順=ページ順で書かれる）"""
        a = write_jpeg(self._p("a.jpg"), "white")
        b = write_jpeg(self._p("b.jpg"), "black")
        out = pdf_merge.merge_images_to_pdf([a, b], self._p("out.pdf"))
        self.assertTrue(os.path.isfile(out))
        self.assertEqual(count_pdf_pages(out), 2)

    def test_png_rgba_composited_on_white(self):
        """PNG/RGBA（透過あり）→ 白背景に合成してRGB化"""
        p = self._p("t.png")
        Image.new("RGBA", (10, 10), (255, 0, 0, 0)).save(p, "PNG")  # 全透過
        img = pdf_merge.load_page_image(p)
        self.assertEqual(img.mode, "RGB")
        self.assertEqual(img.getpixel((5, 5)), (255, 255, 255))  # 黒でなく白

        out = pdf_merge.merge_images_to_pdf(
            [p, write_jpeg(self._p("j.jpg"))], self._p("mixed.pdf"))
        self.assertEqual(count_pdf_pages(out), 2)

    def test_exif_orientation_transposed(self):
        """EXIF Orientation=6（90度回転）→ 正立化されて縦横が入れ替わる"""
        p = self._p("exif.jpg")
        img = Image.new("RGB", (40, 20), "white")
        exif = Image.Exif()
        exif[274] = 6  # Orientation: Rotate 90 CW
        img.save(p, "JPEG", exif=exif)
        loaded = pdf_merge.load_page_image(p)
        self.assertEqual(loaded.size, (20, 40))  # 正立化で入れ替わる

    def test_unique_path_numbering(self):
        """M14: 出力衝突 → _2, _3 で連番回避"""
        base = self._p("dup.pdf")
        self.assertEqual(pdf_merge.unique_path(base), base)
        open(base, "wb").close()
        self.assertEqual(pdf_merge.unique_path(base), self._p("dup_2.pdf"))
        open(self._p("dup_2.pdf"), "wb").close()
        self.assertEqual(pdf_merge.unique_path(base), self._p("dup_3.pdf"))

    def test_B1_embedded_jpeg_quality_psnr(self):
        """B1: 生成PDFの埋め込みJPEG品質（元画像比 PSNR >= 40dB）。
        quality指定なし（Pillow既定75）では実測32.5dB程度まで劣化し、
        元画像削除後に薬局へ残る唯一の記録が劣化コピーになる（再発防止）"""
        src = write_prescription_like_jpeg(self._p("rx.jpg"))
        other = write_jpeg(self._p("b.jpg"))
        out = pdf_merge.merge_images_to_pdf([src, other], self._p("out.pdf"))
        embedded = extract_first_embedded_jpeg(out)
        original = pdf_merge.load_page_image(src)  # PDF化直前の画素と比較
        value = psnr_db(original, embedded)
        self.assertGreaterEqual(
            value, 40.0, f"埋め込みJPEGのPSNRが {value:.1f}dB（<40dB。品質劣化）")

    def test_no_part_file_left_after_success(self):
        """NB3: 成功時に一時ファイル（.part）を残さない"""
        a = write_jpeg(self._p("a.jpg"))
        b = write_jpeg(self._p("b.jpg"))
        pdf_merge.merge_images_to_pdf([a, b], self._p("out.pdf"))
        self.assertEqual([f for f in os.listdir(self.tmpdir)
                          if f.endswith(".part")], [])

    def test_part_file_cleaned_on_replace_failure(self):
        """NB3: 最終名への置換失敗 → PdfMergeError + 一時ファイル掃除 +
        最終名のPDFは出現しない（書きかけを外部に見せない）"""
        a = write_jpeg(self._p("a.jpg"))
        b = write_jpeg(self._p("b.jpg"))
        orig_replace = os.replace
        def _boom(src, dst):
            raise OSError("模擬置換失敗")
        pdf_merge.os.replace = _boom
        try:
            with self.assertRaises(pdf_merge.PdfMergeError):
                pdf_merge.merge_images_to_pdf([a, b], self._p("out.pdf"))
        finally:
            pdf_merge.os.replace = orig_replace
        self.assertFalse(os.path.isfile(self._p("out.pdf")))
        self.assertEqual([f for f in os.listdir(self.tmpdir)
                          if f.endswith(".part")], [])

    def test_merge_collision_writes_numbered_file(self):
        a = write_jpeg(self._p("a.jpg"))
        b = write_jpeg(self._p("b.jpg"))
        open(self._p("out.pdf"), "wb").close()  # 既存の同名PDF
        out = pdf_merge.merge_images_to_pdf([a, b], self._p("out.pdf"))
        self.assertEqual(out, self._p("out_2.pdf"))
        self.assertEqual(count_pdf_pages(out), 2)

    def test_missing_source_raises_pdf_merge_error(self):
        """読込失敗 → PdfMergeError（呼び出し側が捕捉して元画像残置）"""
        a = write_jpeg(self._p("a.jpg"))
        with self.assertRaises(pdf_merge.PdfMergeError):
            pdf_merge.merge_images_to_pdf(
                [a, self._p("ghost.jpg")], self._p("out.pdf"))
        self.assertFalse(os.path.isfile(self._p("out.pdf")))  # 半端なPDFを残さない
        self.assertEqual([f for f in os.listdir(self.tmpdir)
                          if f.endswith(".part")], [])        # 一時ファイルも残さない

    def test_empty_list_raises(self):
        with self.assertRaises(pdf_merge.PdfMergeError):
            pdf_merge.merge_images_to_pdf([], self._p("out.pdf"))

    def test_source_files_not_locked_after_merge(self):
        """統合後に元画像を削除できる（ファイルハンドルを掴んだままにしない）"""
        a = write_jpeg(self._p("a.jpg"))
        b = write_jpeg(self._p("b.jpg"))
        pdf_merge.merge_images_to_pdf([a, b], self._p("out.pdf"))
        os.remove(a)  # PermissionError が出ないこと
        os.remove(b)


# ===========================================================================
# アプリ層（app.pyw）
# ===========================================================================
class TestAppMergePipeline(unittest.TestCase):
    """受信→まとめ窓登録→確定→PDF統合→元画像削除→saved_files付け替えの
    アプリ層検証。印刷はOFF・DL/LINE APIはスタブ（実プリンター・実LINE不要）。"""

    def setUp(self):
        import tempfile as _tf
        self.m = _app_module
        self.tmpdir = _tf.mkdtemp(prefix="lineprint_mergetest_")
        self.app = make_app(self.m)
        self.app.app_dir = self.tmpdir            # saved_files.json をtmpへ
        self.app._save_config = lambda: None      # config.json を作らない
        self.app._get_display_name = lambda uid: "テスト患者"
        self.app._record_sender = lambda uid, name: None
        self.app._mark_processed = lambda mid: None
        self.app._mark_as_read = lambda tok: None
        self.app._download_image = lambda mid, ts=None: (make_jpeg_bytes(), ".jpg")
        self.app.var_default_folder.set(self.tmpdir)
        self.app.var_print_enabled.set(False)     # 印刷経路は対象外（printing不要）
        self.app.var_merge_pdf.set(True)

    def tearDown(self):
        try:
            self.app.root.destroy()
        except Exception:
            pass
        import shutil as _sh
        _sh.rmtree(self.tmpdir, ignore_errors=True)

    def _image_event(self, msg_id, user_id="Umerge", ts_ms=None):
        return {
            "type": "message", "replyToken": "RT",
            "timestamp": int(time.time() * 1000) if ts_ms is None else ts_ms,
            "source": {"type": "user", "userId": user_id},
            "message": {"type": "image", "id": msg_id},
        }

    def _files(self, ext):
        return sorted(f for f in os.listdir(self.tmpdir) if f.endswith(ext))

    def _log(self):
        self.app.root.update()  # _log_safe は after(0) 経由
        return self.app.log_text.get("1.0", "end")

    # --- 登録（受信フロー） ---

    def test_dispatch_registers_group_in_receive_order(self):
        """3枚受信 → 即保存されつつグループに受信順で登録される"""
        for i in range(3):
            status = self.app._dispatch_event(self._image_event(f"MG00{i}"))
            self.assertEqual(status, "done")
        self.assertEqual(len(self._files(".jpg")), 3)  # 即保存は不変
        g = self.app._merge_groups
        self.assertIn("Umerge", g)
        paths = g["Umerge"]["paths"]
        self.assertEqual(len(paths), 3)
        for path, suffix in zip(paths, ["_MG000.jpg", "_MG001.jpg", "_MG002.jpg"]):
            self.assertTrue(path.endswith(suffix),
                            f"受信順が保持されていない: {path} / {suffix}")

    def test_interleave_a_b_a_groups_by_user(self):
        """A,B,A の interleave → Aは2枚グループ・Bは単独（アプリ層）"""
        self.app._dispatch_event(self._image_event("IL001", "Ua"))
        self.app._dispatch_event(self._image_event("IL002", "Ub"))
        self.app._dispatch_event(self._image_event("IL003", "Ua"))
        g = self.app._merge_groups
        self.assertEqual(len(g["Ua"]["paths"]), 2)
        self.assertEqual(len(g["Ub"]["paths"]), 1)

    def test_merge_off_keeps_current_behavior(self):
        """OFF時: グループ登録されず（現行挙動）、tickは既存グループを破棄"""
        self.app.var_merge_pdf.set(False)
        status = self.app._dispatch_event(self._image_event("OFF001"))
        self.assertEqual(status, "done")
        self.assertEqual(self.app._merge_groups, {})
        self.assertEqual(len(self._files(".jpg")), 1)  # 画像は画像のまま
        # ON中に溜まったグループがあってもOFF後のtickで破棄（統合しない）
        self.app._merge_groups = {"Ux": {"paths": ["x"], "last_received": 0.0}}
        self.app._merge_check_tick()
        self.assertEqual(self.app._merge_groups, {})
        self.assertEqual(self._files(".pdf"), [])

    # --- 確定（統合） ---

    def _dispatch_and_pop_group(self, n, user_id="Umerge"):
        """n枚受信してグループを取り出す（確定処理の入力を作る）"""
        for i in range(n):
            self.app._dispatch_event(self._image_event(f"FN{i:03d}", user_id))
        with self.app._merge_lock:
            group = self.app._merge_groups.pop(user_id)
        return group

    def test_finalize_two_images_creates_pdf_and_deletes_sources(self):
        """2枚以上 → PDF生成・成功時のみ元画像削除・記録付け替え・ログ"""
        self.app.accounts = [{"user_id": "Umerge", "display_name": "テスト患者"}]
        group = self._dispatch_and_pop_group(3)
        self.app._merge_finalize_worker([("Umerge", group)])

        pdfs = self._files(".pdf")
        self.assertEqual(len(pdfs), 1)
        self.assertIn("_全3枚", pdfs[0])
        pdf_path = os.path.join(self.tmpdir, pdfs[0])
        self.assertEqual(count_pdf_pages(pdf_path), 3)
        self.assertEqual(self._files(".jpg"), [])   # 元画像は削除済み
        # saved_files: 画像記録は除去され、PDFが登録されている（登録アカウント）
        keys = set(self.app._saved_files.keys())
        self.assertEqual(keys, {os.path.normcase(pdf_path)})
        self.assertIn("PDF統合完了", self._log())

    def test_finalize_single_image_stays_as_image(self):
        """1枚だけ → 現行どおり画像のまま（PDFを作らない）"""
        group = self._dispatch_and_pop_group(1)
        self.app._merge_finalize_worker([("Umerge", group)])
        self.assertEqual(self._files(".pdf"), [])
        self.assertEqual(len(self._files(".jpg")), 1)

    def test_finalize_unregistered_sender_creates_pdf_without_record(self):
        """未登録送信者（全体設定保存先）でも統合される。saved_filesには載せない"""
        self.app.accounts = []
        group = self._dispatch_and_pop_group(2, user_id="Uunknown")
        self.app._merge_finalize_worker([("Uunknown", group)])
        self.assertEqual(len(self._files(".pdf")), 1)
        self.assertEqual(self._files(".jpg"), [])
        self.assertEqual(self.app._saved_files, {})  # 未登録は記録対象外（現行契約）

    def test_finalize_merge_failure_keeps_sources(self):
        """統合失敗 → 元画像残置 + ログ（無言死禁止）"""
        group = self._dispatch_and_pop_group(2)
        orig = self.m.pdf_merge.merge_images_to_pdf
        def _boom(paths, out):
            raise self.m.pdf_merge.PdfMergeError("模擬ディスクフル")
        self.m.pdf_merge.merge_images_to_pdf = _boom
        try:
            self.app._merge_finalize_worker([("Umerge", group)])
        finally:
            self.m.pdf_merge.merge_images_to_pdf = orig
        self.assertEqual(self._files(".pdf"), [])
        self.assertEqual(len(self._files(".jpg")), 2)   # 元画像は残っている
        self.assertIn("PDF統合失敗", self._log())

    def test_finalize_delete_failure_keeps_locked_image_and_record(self):
        """元画像削除失敗（他プロセスがロック）→ PDFは残し、画像残留をログ。
        削除できなかった画像の記録は保持（後続の自動削除で掃除可能）"""
        self.app.accounts = [{"user_id": "Umerge", "display_name": "テスト患者"}]
        group = self._dispatch_and_pop_group(2)
        locked_path = group["paths"][0]
        with open(locked_path, "rb") as _lock:  # Windows: open中は削除不可
            self.app._merge_finalize_worker([("Umerge", group)])
            log = self._log()
        self.assertEqual(len(self._files(".pdf")), 1)   # PDFは生成済み
        remaining = self._files(".jpg")
        self.assertEqual(len(remaining), 1)             # ロック分のみ残留
        self.assertIn("元画像削除に失敗", log)
        keys = set(self.app._saved_files.keys())
        self.assertIn(os.path.normcase(locked_path), keys)  # 残留分の記録は保持

    def test_race_new_image_during_finalize_becomes_new_group(self):
        """レース: 確定処理中の新着 → 新グループとして扱われ二重統合なし"""
        self.app.accounts = []
        group = self._dispatch_and_pop_group(2)   # 確定側スナップショット
        # 確定処理前に同一userIdから新着（実アプリではロック内popと等価な順序）
        self.app._dispatch_event(self._image_event("RACE99"))
        self.app._merge_finalize_worker([("Umerge", group)])
        self.assertEqual(len(self._files(".pdf")), 1)
        pdfs = self._files(".pdf")
        self.assertIn("_全2枚", pdfs[0])          # 新着は混入しない
        self.assertEqual(len(self._files(".jpg")), 1)  # 新着画像は残っている
        g = self.app._merge_groups
        self.assertEqual(len(g["Umerge"]["paths"]), 1)  # 新グループ

    def test_gif_not_registered_stays_as_image(self):
        """M18: .gif/.webp 等は対象外 → グループに入れず画像のまま（現行挙動）"""
        self.app._download_image = lambda mid, ts=None: (b"GIF89a-fake", ".gif")
        status = self.app._dispatch_event(self._image_event("GIF001"))
        self.assertEqual(status, "done")
        self.assertEqual(self.app._merge_groups, {})     # 登録されない
        self.assertEqual(len(self._files(".gif")), 1)    # 画像は即保存（不変）

    def test_delete_guard_when_pdf_not_verifiable(self):
        """NB2: 生成PDFの実在+サイズ>0 が確認できない → 元画像を削除しない"""
        ghost = os.path.join(self.tmpdir, "ghost_out.pdf")
        empty = os.path.join(self.tmpdir, "empty_out.pdf")
        open(empty, "wb").close()  # 0バイトPDF
        for fake_result in (ghost, empty):
            group = self._dispatch_and_pop_group(2)
            orig = self.m.pdf_merge.merge_images_to_pdf
            self.m.pdf_merge.merge_images_to_pdf = \
                lambda paths, out, _r=fake_result: _r
            try:
                self.app._merge_finalize_worker([("Umerge", group)])
            finally:
                self.m.pdf_merge.merge_images_to_pdf = orig
            self.assertEqual(len(self._files(".jpg")), 2,
                             f"{fake_result} で元画像が削除された")
            self.assertIn("生成確認に失敗", self._log())
            for f in self._files(".jpg"):   # 次のsubcaseへ向けて掃除
                os.remove(os.path.join(self.tmpdir, f))

    def test_backlog_split_separates_old_and_new_sendings(self):
        """M15（アプリ層）: PC停止明けバックログで数分〜数日離れた送信は
        混合せず、前グループを即PDF確定して新グループを開始する"""
        now_ms = int(time.time() * 1000)
        old_ms = now_ms - 400_000  # 送信400秒前（待ち120秒を大きく超える）
        self.app._dispatch_event(self._image_event("BL001", ts_ms=old_ms))
        self.app._dispatch_event(self._image_event("BL002", ts_ms=old_ms + 5000))
        self.assertEqual(len(self.app._merge_groups["Umerge"]["paths"]), 2)
        # 別回の送信（イベント時刻差 > 待ち秒数）
        self.app._dispatch_event(self._image_event("BL003", ts_ms=now_ms))
        for _ in range(100):  # 分割確定はワーカースレッド → 完了を待つ
            if self._files(".pdf"):
                break
            time.sleep(0.1)
        pdfs = self._files(".pdf")
        self.assertEqual(len(pdfs), 1)
        self.assertIn("_全2枚", pdfs[0])                # 旧2枚のみのPDF
        self.assertEqual(len(self._files(".jpg")), 1)   # 新着は新グループで画像のまま
        g = self.app._merge_groups
        self.assertEqual(len(g["Umerge"]["paths"]), 1)

    def test_same_batch_close_timestamps_not_split(self):
        """M17（アプリ層）: 同一回の連続送信（イベント時刻が近い）は分割しない"""
        now_ms = int(time.time() * 1000)
        for i in range(3):
            self.app._dispatch_event(
                self._image_event(f"NB{i:03d}", ts_ms=now_ms + i * 3000))
        self.assertEqual(len(self.app._merge_groups["Umerge"]["paths"]), 3)
        self.assertEqual(self._files(".pdf"), [])       # 分割確定は起きない

    # --- tick / 終了時フラッシュ ---

    def test_tick_finalizes_expired_group(self):
        """tick: 窓が閉じたグループを取り出してワーカーへ（同期検証のため直呼び）"""
        self.app._dispatch_event(self._image_event("TK001"))
        self.app._dispatch_event(self._image_event("TK002"))
        # 最終受信を過去に偽装（窓クローズ状態にする）
        with self.app._merge_lock:
            self.app._merge_groups["Umerge"]["last_received"] = time.time() - 9999
        due, keep = routing.select_groups_to_finalize(
            self.app._merge_groups, time.time(),
            self.app._get_merge_wait_seconds())
        self.assertEqual(len(due), 1)
        self.assertEqual(keep, {})

    def test_quit_app_flushes_pending_groups(self):
        """アプリ終了時: 未確定グループを即時フラッシュしてから終了"""
        self.app._dispatch_event(self._image_event("QT001"))
        self.app._dispatch_event(self._image_event("QT002"))
        self.assertEqual(self._files(".pdf"), [])
        self.app._quit_app()
        self.assertEqual(len(self._files(".pdf")), 1)   # 窓を待たずPDF化
        self.assertEqual(self._files(".jpg"), [])
        self.assertEqual(self.app._merge_groups, {})

    def test_quit_app_flush_failure_does_not_block_exit(self):
        """フラッシュ失敗でも終了はブロックされない"""
        self.app._dispatch_event(self._image_event("QF001"))
        self.app._dispatch_event(self._image_event("QF002"))
        orig = self.app._finalize_merge_group
        self.app._finalize_merge_group = \
            lambda uid, g: (_ for _ in ()).throw(RuntimeError("模擬失敗"))
        try:
            self.app._quit_app()   # 例外が外へ漏れないこと
        finally:
            self.app._finalize_merge_group = orig
        self.assertEqual(len(self._files(".jpg")), 2)  # 画像は保存済みのまま


class TestMergeWaitConfigRoundTrip(unittest.TestCase):
    """GUI設定値の収集（config キー merge_pdf_enabled / merge_pdf_wait_seconds）"""

    def setUp(self):
        self.m = _app_module
        self.app = make_app(self.m)
        self.app._save_config = lambda: None

    def tearDown(self):
        try:
            self.app.root.destroy()
        except Exception:
            pass

    def test_collect_config_contains_merge_keys(self):
        self.app.var_merge_pdf.set(False)
        self.app.var_merge_wait.set(300)
        cfg = self.app._collect_config()
        self.assertEqual(cfg["merge_pdf_enabled"], False)
        self.assertEqual(cfg["merge_pdf_wait_seconds"], 300)

    def test_collect_config_normalizes_out_of_range_wait(self):
        self.app.var_merge_wait.set(5)      # 範囲外 → 10 にクランプ
        self.assertEqual(self.app._collect_config()["merge_pdf_wait_seconds"], 10)
        self.app.var_merge_wait.set(9999)
        self.assertEqual(self.app._collect_config()["merge_pdf_wait_seconds"], 600)


if __name__ == "__main__":
    unittest.main(verbosity=2)
