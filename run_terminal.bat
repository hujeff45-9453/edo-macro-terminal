@echo off
chcp 65001 >nul
title 市場指標 // MACRO TERMINAL
cd /d "%~dp0"

set "PYEXE="
if exist "%LOCALAPPDATA%\Programs\Python\Python312\python.exe" set "PYEXE=%LOCALAPPDATA%\Programs\Python\Python312\python.exe"
if not defined PYEXE if exist "%LOCALAPPDATA%\Programs\Python\Python313\python.exe" set "PYEXE=%LOCALAPPDATA%\Programs\Python\Python313\python.exe"
if not defined PYEXE if exist "C:\Program Files\Python312\python.exe" set "PYEXE=C:\Program Files\Python312\python.exe"
if not defined PYEXE set "PYEXE=python"

echo [市場指標] 正在啟動霓虹宏觀金融監控視窗...
"%PYEXE%" "%~dp0app.py"
if errorlevel 1 (
  echo.
  echo 啟動失敗，請確認已安裝 Python 3。
  pause
)
