import os
import sys

# Khóa trần đa luồng OpenMP / BLAS / MKL ngay trước khi nạp NumPy, LightGBM, PyTorch:
# Ngăn chặn hiện tượng spin-wait 100% CPU gây giật lag nghiêm trọng trên máy 1-4 nhân / VPS cấu hình yếu!
for _thr_env in (
    "OMP_NUM_THREADS",
    "MKL_NUM_THREADS",
    "OPENBLAS_NUM_THREADS",
    "VECLIB_MAXIMUM_THREADS",
    "NUMEXPR_NUM_THREADS",
):
    os.environ.setdefault(_thr_env, "1")
os.environ.setdefault("OMP_WAIT_POLICY", "PASSIVE")
os.environ.setdefault("KMP_BLOCKTIME", "0")

import ctypes
import datetime
import faulthandler
import time
import traceback

if getattr(sys, "frozen", False):
    BASE_DIR = os.path.dirname(os.path.abspath(sys.executable))
else:
    BASE_DIR = os.path.dirname(os.path.abspath(__file__))
os.chdir(BASE_DIR)
if BASE_DIR not in sys.path:
    sys.path.insert(0, BASE_DIR)
os.environ.setdefault("PYTHONIOENCODING", "utf-8")

STARTUP_ERROR_LOG = os.path.join(BASE_DIR, "startup_error.log")

if sys.stdout is None:
    try:
        sys.stdout = open(os.devnull, "w", encoding="utf-8", errors="replace")
    except Exception:
        pass
elif hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

if sys.stderr is None:
    try:
        sys.stderr = open(STARTUP_ERROR_LOG, "a", encoding="utf-8", errors="replace")
    except Exception:
        pass
elif hasattr(sys.stderr, "reconfigure"):
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")

try:
    if sys.stderr is not None:
        faulthandler.enable(file=sys.stderr, all_threads=True)
except Exception:
    pass

WINDOW_TITLE = (
    "👑 APEX SNIPER VIP (Bản Cá Nhân) | Lãi Kép Tự Động Exness Real & Bắn Tỉa Đa Khung"
)
APP_DISPLAY_NAME = "APEX SNIPER VIP (Bản Cá Nhân)"
APP_USER_MODEL_ID = "ApexSniperVIP.PersonalEdition.ExnessLive.v1"
MUTEX_NAME = "Local\\MT5_AI_QUANT_AUTO_TRADER_SINGLE_INSTANCE"
_SINGLE_INSTANCE_HANDLE = None


def _parse_delay_seconds(argv) -> float:
    for i, arg in enumerate(argv[1:], start=1):
        if arg == "--delay" and i + 1 < len(argv):
            try:
                return max(0.0, float(argv[i + 1]))
            except ValueError:
                return 0.0
    return 0.0


def _activate_existing_window() -> bool:
    if sys.platform != "win32":
        return False
    try:
        user32 = ctypes.windll.user32
        for candidate_title in (f"{WINDOW_TITLE} - {APP_DISPLAY_NAME}", f"{WINDOW_TITLE} — {APP_DISPLAY_NAME}", WINDOW_TITLE):
            hwnd = user32.FindWindowW(None, candidate_title)
            if hwnd:
                user32.ShowWindow(hwnd, 9)  # SW_RESTORE
                user32.SetForegroundWindow(hwnd)
                return True
    except Exception:
        pass
    return False


def _acquire_single_instance() -> bool:
    global _SINGLE_INSTANCE_HANDLE
    if sys.platform != "win32":
        return True
    try:
        kernel32 = ctypes.windll.kernel32
        handle = kernel32.CreateMutexW(None, False, MUTEX_NAME)
        last_err = kernel32.GetLastError()
        _SINGLE_INSTANCE_HANDLE = handle
        if last_err == 183:  # ERROR_ALREADY_EXISTS
            _activate_existing_window()
            return False
        if _activate_existing_window():
            return False
    except Exception:
        pass
    return True


def _log_startup_error(exc: BaseException):
    tb_text = "".join(traceback.format_exception(type(exc), exc, exc.__traceback__))
    try:
        with open(STARTUP_ERROR_LOG, "a", encoding="utf-8") as f:
            f.write(f"\n[{datetime.datetime.now().strftime('%Y-%m-%d %H:%M:%S')}] Fatal startup error:\n")
            f.write(tb_text)
    except Exception:
        pass
    if sys.platform == "win32":
        try:
            ctypes.windll.user32.MessageBoxW(
                0,
                f"Không thể khởi động APEX SNIPER VIP:\n\n{type(exc).__name__}: {exc}\n\nChi tiết đã ghi vào startup_error.log.",
                APP_DISPLAY_NAME,
                0x10,
            )
        except Exception:
            pass


def main():
    try:
        delay_sec = _parse_delay_seconds(sys.argv)
        if delay_sec > 0:
            time.sleep(delay_sec)

        if not _acquire_single_instance():
            return

        if sys.platform == "win32":
            try:
                ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID(APP_USER_MODEL_ID)
            except Exception:
                pass

        from PySide6.QtCore import Qt
        from PySide6.QtWidgets import QApplication, QDialog
        from PySide6.QtGui import QIcon

        try:
            QApplication.setHighDpiScaleFactorRoundingPolicy(
                Qt.HighDpiScaleFactorRoundingPolicy.PassThrough
            )
        except Exception:
            pass

        from auth_license import AuthAndServerSyncManager
        from login_dialog import LoginGateDialog
        from gui_app import MT5AutoTraderWindow

        app = QApplication(sys.argv)
        app.setApplicationName(APP_DISPLAY_NAME)
        app.setApplicationDisplayName(APP_DISPLAY_NAME)
        ico_path = os.path.join(BASE_DIR, "apex_vip_icon.ico")
        if not os.path.exists(ico_path):
            ico_path = os.path.join(BASE_DIR, "app_icon.ico")
        if os.path.exists(ico_path):
            app.setWindowIcon(QIcon(ico_path))

        # Cổng Đăng Nhập & Đồng Bộ Bản Quyền Server (Bắt buộc nhận sự đồng ý mới mở App)
        auth_mgr = AuthAndServerSyncManager()
        ok_resume, _ = auth_mgr.try_auto_resume_session()
        if not ok_resume:
            login_dlg = LoginGateDialog(auth_mgr)
            if os.path.exists(ico_path):
                login_dlg.setWindowIcon(QIcon(ico_path))
            if login_dlg.exec() != QDialog.Accepted:
                sys.exit(0)

        window = MT5AutoTraderWindow(auth_manager=auth_mgr)
        if os.path.exists(ico_path):
            window.setWindowIcon(QIcon(ico_path))
        window.showMaximized()
        window.raise_()
        window.activateWindow()
        sys.exit(app.exec())
    except SystemExit:
        raise
    except Exception as exc:
        _log_startup_error(exc)
        raise


if __name__ == "__main__":
    main()
