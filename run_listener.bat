@echo off
setlocal
chcp 65001 >nul
set PYTHONUTF8=1
title Haas Listener for Muse

set "PY_EXE=%LOCALAPPDATA%\Programs\Python\Python311\python.exe"
if not exist "%PY_EXE%" (
    set "PY_EXE=python"
)

echo ============================================================
echo  Haas Listener (default: Confirmation Mode; auto-send only with --auto-send)
echo  - Arm / Disarm Mic      : Ctrl+Alt+M
echo  - Auto-Send Mode        : Ctrl+Alt+A
echo  - Push-to-Talk Mode     : Ctrl+Alt+P (hold Right Ctrl to talk)
echo  - Background Delivery   : Ctrl+Alt+B (ON by default)
echo  - Game Mode (Inbox)     : Ctrl+Alt+G
echo  - Close this window     : Stop listener cleanly
echo ============================================================
echo.

"%PY_EXE%" "%~dp0listener.py" %*
set "EXIT_CODE=%ERRORLEVEL%"

if not "%EXIT_CODE%"=="0" (
    echo.
    echo [ERROR] listener.py exited with code %EXIT_CODE%.
    pause
)
exit /b %EXIT_CODE%
