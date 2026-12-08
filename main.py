import ctypes
import datetime
import os
import sys
import time
import traceback

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
os.chdir(BASE_DIR)
if BASE_DIR not in sys.path:
    sys.path.insert(0, BASE_DIR)
os.environ.setdefault("PYTHONIOENCODING", "utf-8")

if sys.stdout and hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
if sys.stderr and hasattr(sys.stderr, "reconfigure"):
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")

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
        hwnd = user32.FindWindowW(None, WINDOW_TITLE)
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
    try:
        err_path = os.path.join(BASE_DIR, "startup_error.log")
        with open(err_path, "a", encoding="utf-8") as f:
            f.write(f"\n[{datetime.datetime.now().strftime('%Y-%m-%d %H:%M:%S')}] Fatal startup error:\n")
            f.write("".join(traceback.format_exception(type(exc), exc, exc.__traceback__)))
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

        from PySide6.QtWidgets import QApplication
        from PySide6.QtGui import QIcon
        from gui_app import MT5AutoTraderWindow

        app = QApplication(sys.argv)
        app.setApplicationName(APP_DISPLAY_NAME)
        app.setApplicationDisplayName(APP_DISPLAY_NAME)
        ico_path = os.path.join(BASE_DIR, "apex_vip_icon.ico")
        if not os.path.exists(ico_path):
            ico_path = os.path.join(BASE_DIR, "app_icon.ico")
        if os.path.exists(ico_path):
            app.setWindowIcon(QIcon(ico_path))
        window = MT5AutoTraderWindow()
        if os.path.exists(ico_path):
            window.setWindowIcon(QIcon(ico_path))
        window.show()
        sys.exit(app.exec())
    except SystemExit:
        raise
    except Exception as exc:
        _log_startup_error(exc)
        raise


if __name__ == "__main__":
    main()
