"""LINE Print Receiver - 複数画像→1つのPDF統合モジュール（Pillow / v1.4.0）

同一送信者からの複数枚画像を、受信順=ページ順の1つのPDFへ変換する。
グループ確定判定などの純粋ロジックは routing.py 側にあり、
このモジュールは「画像ファイル群 → PDFファイル」の I/O のみを担当する。

契約:
- 失敗時は PdfMergeError を送出する。呼び出し側（app.pyw）はこれを捕捉して
  ログに記録し、元画像を残置する（無言死禁止・データロス経路を作らない）
- EXIF回転（Orientation）は ImageOps.exif_transpose で正立化してからPDF化
- PNG/RGBA/パレット透過は白背景に合成してRGB化（処方箋用途では黒背景合成より
  白が安全。JPEG等の非透過画像は単純にRGB変換）
- 出力パスの衝突は連番（_2, _3, ...）で回避する
- JPEG再エンコードは quality=95（Pillow既定の75では元画像削除後に残る唯一の
  記録が劣化コピーになる。レビュー実測: 75→PSNR 32.5dB / 95→46.4dB）
- 書込みは一時名（.part）→ os.replace の原子的置換（フォルダ監視コピーソフト
  運用下で書きかけPDFがコピーされる事故防止）。失敗時は一時ファイルを掃除
"""

import os

PDF_JPEG_QUALITY = 95  # 埋め込みJPEGの再エンコード品質（B1: 既定75は劣化保存）
_PART_SUFFIX = ".part"  # 書きかけ一時名（.pdf で終わらせず監視コピーに拾わせない）

try:
    from PIL import Image, ImageOps
    HAS_PIL = True
    _IMPORT_ERROR = None
except ImportError as e:  # テスト環境などで Pillow 未導入でも import 自体は成功させる
    HAS_PIL = False
    _IMPORT_ERROR = e


class PdfMergeError(Exception):
    """PDF統合失敗（呼び出し側でログして元画像を残置するための例外型）。"""


def unique_path(path: str) -> str:
    """出力パスが既存なら _2, _3, ... を付けた未使用パスを返す（→ M14）。"""
    if not os.path.exists(path):
        return path
    stem, ext = os.path.splitext(path)
    for i in range(2, 1000):
        candidate = f"{stem}_{i}{ext}"
        if not os.path.exists(candidate):
            return candidate
    raise PdfMergeError(f"出力ファイル名の連番回避に失敗しました: {path}")


def load_page_image(path: str):
    """1ページ分の画像を読み込み、正立化・RGB化した PIL Image を返す。

    - EXIF Orientation を正立化（exif_transpose）
    - 透過あり（RGBA/LA/パレット透過）→ 白背景に合成してRGB
    - その他（グレースケール・CMYK等含む）→ RGB変換
    """
    img = Image.open(path)
    img.load()  # ファイルハンドルを早期に解放（元画像削除の妨げにしない）
    transposed = ImageOps.exif_transpose(img)
    if transposed is not None:
        img = transposed
    has_alpha = (img.mode in ("RGBA", "LA")
                 or (img.mode == "P" and "transparency" in img.info))
    if has_alpha:
        rgba = img.convert("RGBA")
        bg = Image.new("RGB", rgba.size, (255, 255, 255))
        bg.paste(rgba, mask=rgba.split()[-1])
        return bg
    if img.mode != "RGB":
        return img.convert("RGB")
    return img


def merge_images_to_pdf(image_paths, output_path: str) -> str:
    """画像ファイル群を1つのPDFへ統合する（1枚目=1ページ目の順）。

    Args:
        image_paths: 画像ファイルパスのリスト（受信順=ページ順。1枚以上）
        output_path: 出力PDFパス（既存なら連番回避した実パスへ書く）

    Returns:
        実際に書き込んだPDFのフルパス

    Raises:
        PdfMergeError: Pillow未導入 / 画像読込失敗 / PDF書込失敗
    """
    if not HAS_PIL:
        raise PdfMergeError(f"Pillow が見つかりません: {_IMPORT_ERROR}")
    paths = [p for p in (image_paths or []) if isinstance(p, str) and p]
    if not paths:
        raise PdfMergeError("統合対象の画像がありません")

    pages = []
    try:
        for p in paths:
            try:
                pages.append(load_page_image(p))
            except Exception as e:
                raise PdfMergeError(f"画像読込エラー ({os.path.basename(p)}): {e}")
        out = unique_path(output_path)
        tmp = out + _PART_SUFFIX
        try:
            # 一時名で書き切ってから原子的に最終名へ（書きかけPDFを外部に見せない）
            pages[0].save(tmp, "PDF", save_all=True,
                          append_images=pages[1:], quality=PDF_JPEG_QUALITY)
            os.replace(tmp, out)
        except Exception as e:
            # 書きかけの一時ファイルは残さない（半端なファイルの誤コピー・誤印刷防止）
            try:
                if os.path.isfile(tmp):
                    os.remove(tmp)
            except Exception:
                pass
            raise PdfMergeError(f"PDF書込エラー: {e}")
        return out
    finally:
        for im in pages:
            try:
                im.close()
            except Exception:
                pass
