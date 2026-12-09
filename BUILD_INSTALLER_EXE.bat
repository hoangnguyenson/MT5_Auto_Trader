@echo off
chcp 65001 > nul
title ĐÓNG GÓI BỘ CÀI ĐẶT SIÊU NHẸ (ONLINE) — APEX SNIPER VIP v2.6
cd /d "%~dp0"

echo ============================================================================
echo   👑 ĐANG ĐÓNG GÓI BỘ CÀI ĐẶT SIÊU NHẸ (~2 MB): Setup_Apex_Sniper_VIP.exe
echo   (Tự động tải Python 3.11 + AI LightGBM/PyTorch 18D + Nến/Tin Tức Online)
echo ============================================================================
echo.

set "SYS_PY=C:\Users\gland\AppData\Local\Programs\Python\Python311\python.exe"
if not exist "%SYS_PY%" set "SYS_PY=python"

"%SYS_PY%" installer_builder\package_installer.py
if errorlevel 1 (
    echo.
    echo [LỖI] Quá trình đóng gói gặp sự cố. Vui lòng kiểm tra thông báo bên trên!
    pause
    exit /b 1
)

echo.
echo ============================================================================
echo   ✅ ĐÃ TẠO XONG BỘ CÀI ĐẶT EXE SIÊU NHẸ (~2 MB) TẠI:
echo      %~dp0Output_Installer\Setup_Apex_Sniper_VIP.exe
echo   👉 Bạn có thể gửi trực tiếp 1 file Setup_Apex_Sniper_VIP.exe này qua Zalo,
echo      Telegram, Messenger hoặc Email sang bất kỳ máy Windows 10/11 64-bit nào!
echo   👉 Khi bấm Cài Đặt, trình cài sẽ tự tải Python 3.11 & thư viện AI trực tuyến.
echo ============================================================================
pause
