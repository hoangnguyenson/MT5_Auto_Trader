@echo off
chcp 65001 >nul
set PYTHONIOENCODING=utf-8
title APEX SNIPER VIP - BAN CA NHAN (EXNESS REAL AUTO)
cd /d "%~dp0"

set "PY_EXE="
set "PYW_EXE="
for %%V in (Python310 Python311 Python312 Python313) do (
    if not defined PY_EXE if exist "%LOCALAPPDATA%\Programs\Python\%%V\python.exe" (
        set "PY_EXE=%LOCALAPPDATA%\Programs\Python\%%V\python.exe"
        set "PYW_EXE=%LOCALAPPDATA%\Programs\Python\%%V\pythonw.exe"
    )
)

if not defined PY_EXE (
    for /f "delims=" %%P in ('where python 2^>nul') do (
        if not defined PY_EXE set "PY_EXE=%%P"
    )
    for /f "delims=" %%W in ('where pythonw 2^>nul') do (
        if not defined PYW_EXE set "PYW_EXE=%%W"
    )
)

if not defined PY_EXE (
    echo [LOI] May tinh nay chua cai Python 3.10 - 3.12 ^(64-bit^)!
    pause
    exit /b 1
)

"%PY_EXE%" -c "import PySide6, MetaTrader5, numpy, pandas, requests" >nul 2>nul
if errorlevel 1 (
    echo [*] Dang tu dong cai thu vien cho MT5 AI Quant Auto-Trader...
    echo [!] Luu y: Thu vien MetaTrader5 chinh hang yeu cau Python 3.10, 3.11 hoac 3.12 ^(64-bit^).
    "%PY_EXE%" -m pip install PySide6 MetaTrader5 numpy pandas requests pytz lightgbm torch
    "%PY_EXE%" "%~dp0main.py"
    pause
    exit /b
)

start "" "%PYW_EXE%" "%~dp0main.py"
