@echo off
rem Deploy line-print-relay to Cloudflare Workers.
rem NOTE: wrangler crashes (0xC0000409) on Japanese paths, so this script
rem copies relay/ to an ASCII path (D:\temp\line-print-relay) and deploys there.
setlocal

set SRC=%~dp0
set DST=D:\temp\line-print-relay

echo Copying to ASCII path: %DST%
robocopy "%SRC%." "%DST%" /MIR /XD node_modules .wrangler >nul
if errorlevel 8 (
    echo [ERROR] robocopy failed.
    pause
    exit /b 1
)

cd /d "%DST%"
echo Deploying...
call npx wrangler deploy
if errorlevel 1 (
    echo [ERROR] wrangler deploy failed.
    pause
    exit /b 1
)

echo.
echo Deploy OK.
echo To set the LINE channel secret (first time only):
echo   cd /d %DST%
echo   npx wrangler secret put LINE_CHANNEL_SECRET
echo.
pause
