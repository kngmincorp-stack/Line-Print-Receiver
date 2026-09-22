"""LINE Print Receiver - EXE build script"""
import subprocess
import sys
import os
import shutil
import zipfile


def generate_spec():
    return '''# -*- mode: python ; coding: utf-8 -*-
a = Analysis(
    ['app.pyw'],
    pathex=[],
    binaries=[],
    datas=[('VERSION', '.')],
    hiddenimports=[
        'routing', 'printing', 'pdf_merge', 'relay_client',
        'jpholiday',
        'win32print', 'win32ui', 'win32con', 'win32gui',
        'PIL', 'PIL.Image', 'PIL.ImageWin', 'PIL.ImageDraw', 'PIL.ImageOps',
        'pystray', 'pystray._win32', 'pystray._base', 'pystray._util',
        'pystray._util.win32',
        'certifi',
    ],
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=[],
    noarchive=False,
)
pyz = PYZ(a.pure)
exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name='LinePrintReceiver',
    debug=False,
    strip=False,
    upx=True,
    console=False,
)
coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=True,
    name='LinePrintReceiver',
)
'''


def make_zip(src_dir, zip_path):
    base = os.path.basename(src_dir)
    with zipfile.ZipFile(zip_path, 'w', zipfile.ZIP_DEFLATED) as zf:
        for root, dirs, fnames in os.walk(src_dir):
            for f in fnames:
                full = os.path.join(root, f)
                arc = os.path.join(base, os.path.relpath(full, src_dir))
                zf.write(full, arc)


def main():
    os.chdir(os.path.dirname(os.path.abspath(__file__)))

    print("=" * 48)
    print("  LINE Print Receiver - EXE Build")
    print("=" * 48)
    print()

    # --- deps ---
    print("[1/4] install dependencies...")
    subprocess.run([sys.executable, "-m", "pip", "install",
                    "certifi", "pywin32", "pillow", "pystray", "jpholiday",
                    "pyinstaller", "--quiet"])
    print()

    # --- clean ---
    print("[2/4] clean old build...")
    for d in ['build', 'dist']:
        if os.path.isdir(d):
            shutil.rmtree(d)
            print(f"  removed: {d}/")
    for f in ['LinePrintReceiver.spec']:
        if os.path.isfile(f):
            os.remove(f)
    print()

    # --- spec & build ---
    print("[3/4] generate spec & build...")
    spec = generate_spec()
    with open("LinePrintReceiver.spec", "w", encoding="utf-8") as f:
        f.write(spec)

    print("-" * 40)
    result = subprocess.run([sys.executable, "-m", "PyInstaller", "--clean", "LinePrintReceiver.spec"])
    print("-" * 40)
    print()

    if result.returncode != 0:
        print(f"[ERROR] PyInstaller exited with code {result.returncode}")
        input("Enter to exit...")
        return

    out_dir = os.path.join("dist", "LinePrintReceiver")
    exe_path = os.path.join(out_dir, "LinePrintReceiver.exe")

    if not os.path.isfile(exe_path):
        print("[ERROR] EXE not found at:", os.path.abspath(exe_path))
        input("Enter to exit...")
        return

    # --- zip ---
    print("[4/4] creating zip...")
    zip_path = os.path.join("dist", "LinePrintReceiver.zip")
    make_zip(out_dir, zip_path)
    zip_mb = os.path.getsize(zip_path) / (1024 * 1024)

    print()
    print("=" * 48)
    print("  BUILD OK!")
    print(f"  EXE: dist\\LinePrintReceiver\\LinePrintReceiver.exe")
    print(f"  ZIP: dist\\LinePrintReceiver.zip ({zip_mb:.1f} MB)")
    print("=" * 48)

    # clean intermediate
    if os.path.isdir('build'):
        shutil.rmtree('build')
    if os.path.isfile('LinePrintReceiver.spec'):
        os.remove('LinePrintReceiver.spec')

    print()
    input("Enter to exit...")


if __name__ == "__main__":
    main()
