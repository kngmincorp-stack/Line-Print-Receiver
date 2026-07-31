@echo off
chcp 65001 > nul
setlocal enabledelayedexpansion

cd /d "%~dp0"

set REPO=kngmincorp-stack/Line-Print-Receiver
set ZIP_NAME=LinePrintReceiver.zip

echo ========================================
echo   LINE Print Receiver - Publish Patch
echo ========================================
echo.

:: gh CLI チェック
gh --version > nul 2>&1
if errorlevel 1 (
    echo [ERROR] gh CLI が見つかりません。インストールしてください。
    pause
    exit /b 1
)

:: ログインチェック
gh auth status > nul 2>&1
if errorlevel 1 (
    echo [ERROR] gh にログインしていません。gh auth login を実行してください。
    pause
    exit /b 1
)

:: リポジトリ存在チェック（無ければ自動作成＋初期コミット）
gh repo view %REPO% > nul 2>&1
if errorlevel 1 (
    echo リポジトリ %REPO% が見つかりません。作成します...
    gh repo create %REPO% --public --description "LINE Print Receiver"
    if errorlevel 1 (
        echo [ERROR] リポジトリ作成に失敗しました。
        pause
        exit /b 1
    )
    :: 空リポジトリだとReleaseが作れないので初期コミットを作成
    set TMPDIR=%TEMP%\lineprint_repo_init
    mkdir "!TMPDIR!" 2>nul
    pushd "!TMPDIR!"
    git init
    echo # Line-Print-Receiver > README.md
    git add README.md
    git commit -m "Initial commit"
    git branch -M main
    git remote add origin https://github.com/%REPO%.git
    git push -u origin main
    popd
    rmdir /s /q "!TMPDIR!"
    echo リポジトリ作成・初期化完了: %REPO%
    echo.
)

:: VERSIONファイル読み込み
if not exist VERSION (
    echo [ERROR] VERSION file not found.
    pause
    exit /b 1
)
set /p CURRENT_VER=<VERSION

:: バージョンをパース（major.minor.patch）
for /f "tokens=1,2,3 delims=." %%a in ("%CURRENT_VER%") do (
    set MAJOR=%%a
    set MINOR=%%b
    set PATCH=%%c
)

:: パッチ番号をインクリメント
set /a PATCH=%PATCH%+1
set NEW_VER=%MAJOR%.%MINOR%.%PATCH%

echo Current version: %CURRENT_VER%
echo New version:     %NEW_VER%
echo.

:: VERSIONファイル更新
echo %NEW_VER%> VERSION

:: ビルド実行
echo [1/2] Building EXE...
python build_exe.py
if errorlevel 1 (
    echo [ERROR] Build failed.
    echo %CURRENT_VER%> VERSION
    pause
    exit /b 1
)

:: ZIPファイル確認
if not exist "dist\%ZIP_NAME%" (
    echo [ERROR] dist\%ZIP_NAME% not found.
    echo %CURRENT_VER%> VERSION
    pause
    exit /b 1
)

:: GitHub Release作成
echo.
echo [2/2] Creating GitHub Release v%NEW_VER%...
gh release create "v%NEW_VER%" "dist\%ZIP_NAME%" --repo %REPO% --title "v%NEW_VER%" --notes "Update to v%NEW_VER%"
if errorlevel 1 (
    echo [ERROR] gh release create failed.
    pause
    exit /b 1
)

echo.
echo ========================================
echo   Published v%NEW_VER% successfully!
echo   Repo: %REPO%
echo ========================================
echo.
pause
