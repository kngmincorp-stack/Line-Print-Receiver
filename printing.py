"""LINE Print Receiver - カラー印刷モジュール（pywin32）

Cloud Printer の画像印刷（GDI + PIL ImageWin.Dib）をベースに、
- DEVMODE dmColor = DMCOLOR_COLOR（カラー印刷強制）
- dmCopies による部数指定（DEVMODE 不取得ドライバはページ繰り返しでフォールバック）
- プリンター名指定（空なら OS デフォルトプリンター）
を追加した単機能モジュール。

このモジュールは印刷失敗時に PrintError を送出する。呼び出し側（app.pyw）は
これを捕捉してログに記録し、後続工程（薬師丸コピー・返信）を継続する。
テストでは本モジュールをモックする（実プリンター不要）。
"""

import os

try:
    import win32print
    import win32ui
    import win32con
    import win32gui
    from PIL import Image, ImageWin
    HAS_WIN32 = True
    _IMPORT_ERROR = None
except ImportError as e:  # テスト環境や pywin32 未導入環境でも import 自体は成功させる
    HAS_WIN32 = False
    _IMPORT_ERROR = e

# DEVMODE 定数（win32con に無い環境でも動くよう明示定義）
DMCOLOR_MONOCHROME = 1
DMCOLOR_COLOR = 2
DM_COLOR = 0x00000800
DM_COPIES = 0x00000100
DM_COLLATE = 0x00008000
DM_IN_BUFFER = 8
DM_OUT_BUFFER = 2


class PrintError(Exception):
    """印刷失敗（呼び出し側でログして続行するための例外型）。"""


def list_printers():
    """利用可能なプリンター名の一覧を返す。取得失敗時は空リスト。"""
    if not HAS_WIN32:
        return []
    try:
        flags = win32print.PRINTER_ENUM_LOCAL | win32print.PRINTER_ENUM_CONNECTIONS
        return [p[2] for p in win32print.EnumPrinters(flags)]
    except Exception:
        return []


def get_default_printer():
    """OS デフォルトプリンター名。無ければ ""。"""
    if not HAS_WIN32:
        return ""
    try:
        return win32print.GetDefaultPrinter()
    except Exception:
        return ""


def _get_color_devmode(printer_name, copies):
    """プリンターの DEVMODE を取得し、カラー・部数を設定して返す。

    取得できないドライバ（None を返す仮想プリンター等）では None を返し、
    呼び出し側がページ繰り返しフォールバックで部数を再現する。
    """
    try:
        hprinter = win32print.OpenPrinter(printer_name)
    except Exception:
        return None
    try:
        try:
            dm = win32print.GetPrinter(hprinter, 2).get("pDevMode")
        except Exception:
            dm = None
        if dm is None:
            return None

        dm.Color = DMCOLOR_COLOR
        dm.Copies = int(copies)
        dm.Collate = 1
        dm.Fields = dm.Fields | DM_COLOR | DM_COPIES | DM_COLLATE

        # ドライバ往復で現行スキーマに正規化（Cloud Printer 実績の手法）。
        # 一部ドライバは往復で値を落とすため、往復後に再度強制する。
        try:
            win32print.DocumentProperties(
                0, hprinter, printer_name, dm, dm, DM_IN_BUFFER | DM_OUT_BUFFER)
        except Exception:
            pass
        try:
            dm.Color = DMCOLOR_COLOR
            dm.Copies = int(copies)
            dm.Collate = 1
            dm.Fields = dm.Fields | DM_COLOR | DM_COPIES | DM_COLLATE
        except Exception:
            return None
        return dm
    finally:
        try:
            win32print.ClosePrinter(hprinter)
        except Exception:
            pass


def print_image_color(filepath, printer_name="", copies=1):
    """画像ファイルをカラーで指定部数印刷する。

    Args:
        filepath: 画像ファイルパス（PNG/JPG/GIF/WEBP/BMP 等 PIL が開ける形式）
        printer_name: プリンター名。空文字/None なら OS デフォルトプリンター
        copies: 部数（1 未満は 1 に補正）

    Raises:
        PrintError: 印刷不能（pywin32 なし / プリンター無し / 描画失敗等）
    """
    if not HAS_WIN32:
        raise PrintError(f"pywin32 / Pillow が見つかりません: {_IMPORT_ERROR}")

    try:
        copies = max(1, int(copies))
    except (TypeError, ValueError):
        copies = 1

    printer = (printer_name or "").strip()
    if not printer:
        printer = get_default_printer()
    if not printer:
        raise PrintError("プリンターが未設定で、OS デフォルトプリンターも見つかりません")

    if not os.path.isfile(filepath):
        raise PrintError(f"印刷対象ファイルが見つかりません: {filepath}")

    try:
        img = Image.open(filepath).convert("RGB")
    except Exception as e:
        raise PrintError(f"画像読込エラー: {e}")

    devmode = _get_color_devmode(printer, copies)

    dc = None
    loop_copies = 1
    try:
        if devmode is not None:
            try:
                hdc_raw = win32gui.CreateDC("WINSPOOL", printer, devmode)
                dc = win32ui.CreateDCFromHandle(hdc_raw)
                loop_copies = 1  # 部数は DEVMODE dmCopies が担当
            except Exception:
                dc = None
        if dc is None:
            # DEVMODE 適用不可 → デフォルト DC + ページ繰り返しで部数を再現
            # （この経路ではカラー強制は不可。ドライバ既定設定に従う）
            dc = win32ui.CreateDC()
            dc.CreatePrinterDC(printer)
            loop_copies = copies
    except Exception as e:
        raise PrintError(f"プリンターDC作成エラー ({printer}): {e}")

    try:
        try:
            dc.StartDoc(os.path.basename(filepath))
            for _ in range(loop_copies):
                dc.StartPage()
                pw = dc.GetDeviceCaps(win32con.HORZRES)
                ph = dc.GetDeviceCaps(win32con.VERTRES)
                iw, ih = img.size
                scale = min(pw / iw, ph / ih)
                dw, dh = max(1, int(iw * scale)), max(1, int(ih * scale))
                x, y = (pw - dw) // 2, (ph - dh) // 2
                dib = ImageWin.Dib(img)
                dib.draw(dc.GetHandleOutput(), (x, y, x + dw, y + dh))
                dc.EndPage()
            dc.EndDoc()
        except Exception as e:
            try:
                dc.AbortDoc()
            except Exception:
                pass
            raise PrintError(f"印刷エラー ({printer}): {e}")
    finally:
        try:
            dc.DeleteDC()
        except Exception:
            pass
