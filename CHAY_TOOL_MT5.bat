@echo off
chcp 65001 >nul
set PYTHONIOENCODING=utf-8
title APEX SNIPER VIP — AI QUANT 18D & PROP FIRM MT5
cd /d "%~dp0"

set "PY_EXE="
set "PYW_EXE="

:: 1. Tự động tìm Python 3.11 / 3.12 / 3.10 trên mọi máy Windows (không phụ thuộc tên User)
for %%V in (Python311 Python312 Python310) do (
    if not defined PY_EXE if exist "%LOCALAPPDATA%\Programs\Python\%%V\python.exe" (
        set "PY_EXE=%LOCALAPPDATA%\Programs\Python\%%V\python.exe"
        set "PYW_EXE=%LOCALAPPDATA%\Programs\Python\%%V\pythonw.exe"
    )
    if not defined PY_EXE if exist "%ProgramFiles%\%%V\python.exe" (
        set "PY_EXE=%ProgramFiles%\%%V\python.exe"
        set "PYW_EXE=%ProgramFiles%\%%V\pythonw.exe"
    )
)

:: 2. Dự phòng qua Python Launcher (py.exe) hoặc biến môi trường PATH
if not defined PY_EXE (
    for /f "delims=" %%P in ('py -3.11 -c "import sys; print(sys.executable)" 2^>nul') do set "PY_EXE=%%P"
)
if not defined PY_EXE (
    for /f "delims=" %%P in ('py -3 -c "import sys; print(sys.executable)" 2^>nul') do set "PY_EXE=%%P"
)
if not defined PY_EXE (
    for /f "delims=" %%P in ('where python 2^>nul') do (
        echo "%%P" | findstr /i "WindowsApps" >nul
        if errorlevel 1 if not defined PY_EXE set "PY_EXE=%%P"
    )
)

if not defined PY_EXE (
    echo [LỖI] Máy tính này chưa cài Python 3.10 - 3.12 ^(64-bit^)!
    echo 👉 Cách 1: Cài Python 3.11.9 ^(64-bit^) từ https://www.python.org/downloads/release/python-3119/
    echo 👉 Cách 2: Hoặc chạy thẳng file cài đặt độc lập Output_Installer\Setup_Apex_Sniper_VIP.exe ^(không cần cài Python^)!
    pause
    exit /b 1
)

for %%D in ("%PY_EXE%") do (
    if not defined PYW_EXE if exist "%%~dpDpythonw.exe" set "PYW_EXE=%%~dpDpythonw.exe"
)
if not defined PYW_EXE set "PYW_EXE=%PY_EXE%"

:: 3. Tự động kiểm tra & cài đúng bộ thư viện chuẩn (dùng PyTorch CPU nhẹ 126MB thay vì bản CUDA 5GB)
"%PY_EXE%" -c "import importlib.util, importlib.metadata; assert all(importlib.util.find_spec(m) for m in ('PySide6','MetaTrader5','numpy','pandas','requests','lightgbm','torch')); assert tuple(int(x) for x in importlib.metadata.version('lightgbm').split('.')[:2]) <= (4, 5)" >nul 2>nul
if errorlevel 1 (
    echo [*] Lần đầu chạy trên máy mới: Đang tự động cài bộ thư viện chuẩn từ requirements.txt...
    "%PY_EXE%" -m pip install --upgrade pip --disable-pip-version-check
    "%PY_EXE%" -m pip install -r "%~dp0requirements.txt" --prefer-binary
    if errorlevel 1 (
        echo [LỖI] Không thể tải đủ thư viện. Vui lòng kiểm tra mạng Internet và phiên bản Python ^(64-bit^)!
        pause
        exit /b 1
    )
)

start "" "%PYW_EXE%" "%~dp0main.py"
