@echo off
title LINE Print Receiver - Build
cd /d "%~dp0"

where py >nul 2>&1
if %errorlevel%==0 (
    set PY=py
    goto :found
)
where python >nul 2>&1
if %errorlevel%==0 (
    set PY=python
    goto :found
)
echo ERROR: Python not found.
pause
exit /b 1

:found
echo Python: %PY%
%PY% build_exe.py
echo.
pause
