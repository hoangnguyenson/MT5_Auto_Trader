import ctypes
import sys
import os
import time
import datetime
from PySide6.QtWidgets import (
    QApplication,
    QMainWindow,
    QWidget,
    QVBoxLayout,
    QHBoxLayout,
    QGridLayout,
    QLabel,
    QPushButton,
    QTableWidget,
    QTableWidgetItem,
    QHeaderView,
    QTabWidget,
    QTextEdit,
    QFormLayout,
    QLineEdit,
    QDoubleSpinBox,
    QSpinBox,
    QCheckBox,
    QGroupBox,
    QMessageBox,
    QSplitter,
    QComboBox,
    QFrame,
    QProgressBar,
    QScrollArea,
    QSizePolicy,
    QAbstractItemView,
    QDialog,
)
from PySide6.QtCore import Qt, QTimer, QThread, Signal
from PySide6.QtGui import QColor, QTextCursor

from auth_license import AuthAndServerSyncManager, PING_INTERVAL_SECONDS
from login_dialog import (
    AccountLicenseDialog,
    InAppAccountAndPlansPanel,
    LoginGateDialog,
    ServerPingWorker,
)

from config import (
    BotConfig,
    STRATEGY_METHODS,
    SENSITIVITY_MODES,
    PROP_FIRM_PROFILES,
    detect_broker_or_prop_firm,
    BACKTEST_HORIZONS,
    BACKTEST_TIMEFRAMES,
    INSTRUMENT_CATALOG,
    get_instrument_spec,
    normalize_canonical_symbol,
)
from mt5_engine import MT5TradingEngine
from backtest_engine import (
    run_real_market_backtest,
    compare_all_strategies_backtest,
    run_multi_horizon_progressive_training,
    scan_live_demo_market,
)
from ai_learner import AISelfLearningEngine
from onboarding_tour import OnboardingTourOverlay, should_auto_show_onboarding


def _detect_low_spec_machine() -> bool:
    """
    Tự động nhận diện máy cấu hình yếu / Laptop tiết kiệm điện / VPS ít nhân hoặc chạy qua Remote Desktop (RDP):
    - Số luồng CPU <= 4, hoặc RAM vật lý <= 6.2 GB, hoặc đang kết nối phiên RDP từ xa.
    """
    try:
        cores = os.cpu_count() or 2
        if cores <= 4:
            return True
    except Exception:
        return True

    if sys.platform == "win32":
        try:
            # SM_REMOTESESSION = 0x1000 (Đang điều khiển qua Remote Desktop / VPS)
            if ctypes.windll.user32.GetSystemMetrics(0x1000) != 0:
                return True
        except Exception:
            pass
        try:
            class MEMORYSTATUSEX(ctypes.Structure):
                _fields_ = [
                    ("dwLength", ctypes.c_ulong),
                    ("dwMemoryLoad", ctypes.c_ulong),
                    ("ullTotalPhys", ctypes.c_ulonglong),
                    ("ullAvailPhys", ctypes.c_ulonglong),
                    ("ullTotalPageFile", ctypes.c_ulonglong),
                    ("ullAvailPageFile", ctypes.c_ulonglong),
                    ("ullTotalVirtual", ctypes.c_ulonglong),
                    ("ullAvailVirtual", ctypes.c_ulonglong),
                    ("ullAvailExtendedVirtual", ctypes.c_ulonglong),
                ]

            mem = MEMORYSTATUSEX()
            mem.dwLength = ctypes.sizeof(MEMORYSTATUSEX)
            k32 = ctypes.WinDLL("kernel32", use_last_error=True)
            fn_mem = k32.GlobalMemoryStatusEx
            fn_mem.argtypes = [ctypes.POINTER(MEMORYSTATUSEX)]
            fn_mem.restype = ctypes.c_int
            if fn_mem(ctypes.byref(mem)):
                total_gb = float(mem.ullTotalPhys) / (1024.0 ** 3)
                if total_gb <= 6.2:
                    return True
        except Exception:
            pass
    return False


class LiveScanWorker(QThread):
    """
    Luồng chạy ngầm chuyên biệt cho Chu Kỳ Quét Live MT5 & Radar Offline (5 giây/lần):
    - Giải phóng 100% Main Qt UI Thread khỏi mọi lệnh IPC MetaTrader5, tính toán chỉ báo Pandas & chấm điểm AI 18D.
    - Chống chồng chéo (Non-Overlapping): Nếu máy yếu chưa xử lý xong chu kỳ trước, chu kỳ sau tự nhường nhịp, không bao giờ gây nghẽn hàng đợi.
    """

    finished_signal = Signal(dict)

    def __init__(
        self,
        engine: MT5TradingEngine,
        config: BotConfig,
        symbols_snapshot: list,
        auto_execute: bool,
        user_manually_disconnected: bool,
        log_full_report: bool = False,
        allow_network_fetch: bool = False,
    ):
        super().__init__()
        self.engine = engine
        self.config = config
        self.symbols_snapshot = list(symbols_snapshot)
        self.auto_execute = bool(auto_execute)
        self.user_manually_disconnected = bool(user_manually_disconnected)
        self.log_full_report = bool(log_full_report)
        self.allow_network_fetch = bool(allow_network_fetch)

    def run(self):
        payload = {
            "connected": False,
            "newly_connected": False,
            "lost_connection": False,
            "summary": None,
            "positions": [],
            "scan_rows": [],
            "cycle": 0,
            "now_str": datetime.datetime.now().strftime("%H:%M:%S"),
            "log_full_report": self.log_full_report,
        }
        try:
            if not self.user_manually_disconnected and not self.engine.connected:
                if self.engine.ensure_connected(quiet=True):
                    payload["newly_connected"] = True

            if not self.engine.connected:
                rows = scan_live_demo_market(
                    self.symbols_snapshot,
                    self.config,
                    allow_network_fetch=self.allow_network_fetch,
                )
                payload["scan_rows"] = rows
                self.finished_signal.emit(payload)
                return

            summary = self.engine.get_account_summary()
            if summary is None and not self.user_manually_disconnected:
                if not self.engine.ensure_connected(quiet=True):
                    payload["lost_connection"] = True
                    self.finished_signal.emit(payload)
                    return
                summary = self.engine.get_account_summary()

            positions = self.engine.manage_open_positions()
            scan_rows = self.engine.scan_and_trade(
                auto_execute=self.auto_execute,
                log_full_report=self.log_full_report,
            )
            payload["connected"] = True
            payload["summary"] = summary
            payload["positions"] = list(positions or [])
            payload["scan_rows"] = list(scan_rows or [])
            payload["cycle"] = int(getattr(self.engine, "scan_cycle_count", 0))
            payload["now_str"] = datetime.datetime.now().strftime("%H:%M:%S")
        except Exception:
            pass
        self.finished_signal.emit(payload)


class BacktestWorker(QThread):
    """Luồng chạy ngầm Backtest / Tối ưu chỉ số không làm đơ giao diện Live MT5, báo tiến trình 0% -> 100%."""

    progress_signal = Signal(int, str)
    finished_signal = Signal(str, object, int, str, str)
    error_signal = Signal(str)

    def __init__(self, mode: str, kwargs: dict, days: int, method_key: str, change_desc: str = ""):
        super().__init__()
        self.mode = mode  # "SINGLE", "TOURNAMENT", "MULTI_HORIZON"
        self.kwargs = dict(kwargs)
        self.days = int(days)
        self.method_key = str(method_key)
        self.change_desc = str(change_desc)

    def run(self):
        try:
            def _cb(pct: int, msg: str):
                self.progress_signal.emit(int(pct), str(msg))

            kw = dict(self.kwargs)
            kw["progress_cb"] = _cb
            if self.mode == "SINGLE":
                res = run_real_market_backtest(**kw)
            elif self.mode == "TOURNAMENT":
                res = compare_all_strategies_backtest(**kw)
            elif self.mode == "MULTI_HORIZON":
                res = run_multi_horizon_progressive_training(**kw)
            else:
                res = {"error": f"Unknown mode {self.mode}"}
            self.finished_signal.emit(self.mode, res, self.days, self.method_key, self.change_desc)
        except Exception as exc:
            self.error_signal.emit(str(exc))


DARK_STYLESHEET = """
QMainWindow, QWidget {
    background-color: #0f172a;
    color: #e2e8f0;
    font-family: 'Segoe UI', Arial, sans-serif;
    font-size: 13px;
}
QGroupBox {
    border: 1px solid #334155;
    border-radius: 8px;
    margin-top: 8px;
    padding-top: 10px;
    font-weight: bold;
    color: #38bdf8;
    background-color: #1e293b;
}
QGroupBox::title {
    subcontrol-origin: margin;
    left: 12px;
    padding: 0 6px;
}
QFrame#KpiCard {
    background-color: #1e293b;
    border: 1px solid #334155;
    border-radius: 8px;
    padding: 6px 10px;
}
QTableWidget {
    background-color: #1e293b;
    alternate-background-color: #172033;
    gridline-color: #334155;
    border: 1px solid #334155;
    border-radius: 6px;
    color: #f8fafc;
}
QHeaderView::section {
    background-color: #0f172a;
    color: #94a3b8;
    font-weight: bold;
    padding: 6px;
    border: 1px solid #334155;
}
QPushButton {
    background-color: #2563eb;
    color: #ffffff;
    border: none;
    border-radius: 6px;
    padding: 7px 14px;
    font-weight: bold;
}
QPushButton:hover {
    background-color: #3b82f6;
}
QPushButton:disabled {
    background-color: #475569;
    color: #94a3b8;
}
QLineEdit, QDoubleSpinBox, QSpinBox, QComboBox {
    background-color: #0f172a;
    border: 1px solid #475569;
    border-radius: 5px;
    padding: 5px 8px;
    color: #f8fafc;
    font-weight: bold;
}
QComboBox QAbstractItemView {
    background-color: #0f172a;
    color: #f8fafc;
    selection-background-color: #2563eb;
}
QTabWidget::pane {
    border: 1px solid #334155;
    border-radius: 6px;
    background-color: #0f172a;
}
QTabBar::tab {
    background-color: #1e293b;
    color: #94a3b8;
    padding: 9px 18px;
    border-top-left-radius: 6px;
    border-top-right-radius: 6px;
    margin-right: 4px;
    font-weight: bold;
}
QTabBar::tab:selected {
    background-color: #2563eb;
    color: #ffffff;
}
QTextEdit {
    background-color: #090d16;
    color: #cbd5e1;
    border: 1px solid #334155;
    border-radius: 6px;
    font-family: 'Consolas', monospace;
    font-size: 12px;
}
QToolTip {
    background-color: #140d2b;
    color: #f8fafc;
    border: 2px solid #a855f7;
    border-radius: 7px;
    padding: 7px 10px;
    font-family: 'Segoe UI', Arial, sans-serif;
    font-size: 12px;
}
"""


class MT5AutoTraderWindow(QMainWindow):
    engine_log_signal = Signal(str)
    engine_new_data_signal = Signal()

    def __init__(self, auth_manager: AuthAndServerSyncManager = None):
        super().__init__()
        self.auth_manager = auth_manager if auth_manager is not None else AuthAndServerSyncManager()
        self._low_spec_mode = _detect_low_spec_machine()
        self._ping_worker = None
        self._live_scan_worker = None
        self._pending_manual_inspect = False
        self._manual_ping_notify = False
        self._auth_lock_dialog_open = False
        self._last_positions_cache = []
        self._last_summary_cache = None
        self._tab2_scanner_dirty = False
        self._tab2_positions_dirty = False
        self._last_scan_report_body = None
        self.engine_log_signal.connect(self._append_log_ui_slot)
        self.engine_new_data_signal.connect(self._on_mt5_new_data_ui_slot)
        self.setWindowTitle(
            "👑 APEX SNIPER VIP (Bản Cá Nhân) | Lãi Kép Tự Động Exness Real & Bắn Tỉa Đa Khung"
        )
        self._compact_screen = self._detect_compact_screen()
        self.setStyleSheet(self._get_adaptive_stylesheet())

        self.config = BotConfig.load()
        if self.config.strategy_method not in STRATEGY_METHODS:
            self.config.strategy_method = "AI_SUPER_SYNTHESIS"
        self.current_backtest_days = int(getattr(self.config, "backtest_days", 30))
        self.current_backtest_tf = str(getattr(self.config, "backtest_tf_mode", "AUTO"))
        self.last_data_source = "Exness MT5 Live"
        self.last_updated_at = datetime.datetime.now().strftime("%H:%M:%S")
        self.tournament_cache = {}

        self.engine = MT5TradingEngine(
            self.config,
            log_callback=self.append_log,
            on_data_updated_callback=self.on_mt5_new_data_event,
        )
        self.auto_trading_enabled = bool(getattr(self.config, "auto_trade_enabled", False))
        self.user_manually_disconnected = False
        self.heartbeat_pulse_toggle = False
        self.last_scan_rows_cache = []
        self.last_open_positions_count = 0
        self.selected_scanner_symbol = None
        self._bt_worker = None
        self._last_bt_params = None
        self._pending_bt_request = None
        self._latest_recommendation = None
        self._bt_debounce_timer = QTimer(self)
        self._bt_debounce_timer.setSingleShot(True)
        self._bt_debounce_timer.timeout.connect(self._execute_debounced_single_backtest)

        self._build_ui()
        self._stabilize_all_widget_minimum_widths()
        self._fit_window_to_screen()
        self._load_config_to_ui()
        self.refresh_ai_brain_ui(reload_from_disk=False)

        self.scan_timer = QTimer(self)
        self.scan_timer.timeout.connect(self.on_timer_tick)

        self.heartbeat_timer = QTimer(self)
        self.heartbeat_timer.timeout.connect(self.update_live_heartbeat_banner)
        self.heartbeat_timer.start(2000 if self._low_spec_mode else 1000)

        self.server_ping_timer = QTimer(self)
        self.server_ping_timer.timeout.connect(self._trigger_server_ping)
        self.server_ping_timer.start(max(30, int(self.auth_manager.get_ping_interval_seconds())) * 1000)
        self._apply_subscription_tier_ui_locks()

        # Nếu chưa đăng nhập hoặc đã hết hạn gói -> Mở ngay Tab 4 (Đăng Nhập • 7 Ngày Dùng Thử • Gia Hạn Gói) bên trong Tool!
        if not self.auth_manager.authenticated or self.auth_manager.is_expired:
            self._try_auto_connect_on_startup()
            self.tabs.setCurrentIndex(3)
        else:
            self.tabs.setCurrentIndex(1)
            self._try_auto_connect_on_startup()
        if self.auth_manager.authenticated:
            QTimer.singleShot(900, self._trigger_server_ping)
        self._onboarding_overlay = None
        QTimer.singleShot(650, self._maybe_launch_first_time_onboarding_tour)

    def _detect_compact_screen(self) -> bool:
        scr = QApplication.primaryScreen()
        if scr is None:
            return False
        av = scr.availableGeometry()
        return av.width() <= 1560 or av.height() <= 860

    def _get_adaptive_stylesheet(self) -> str:
        if not getattr(self, "_compact_screen", False):
            return DARK_STYLESHEET
        return (
            DARK_STYLESHEET
            + "\nQMainWindow, QWidget { font-size: 12px; }"
            + "\nQTabBar::tab { padding: 6px 14px; }"
            + "\nQPushButton { padding: 5px 10px; }"
            + "\nQHeaderView::section { padding: 4px; font-size: 11.5px; }"
        )

    def _fit_window_to_screen(self):
        """Tự động căn chỉnh kích thước tối thiểu và khung cửa sổ vừa khít 100% mọi độ phân giải & tỷ lệ DPI."""
        scr = self.screen() or QApplication.primaryScreen()
        if scr is None:
            self.setMinimumSize(960, 600)
            self.resize(1360, 760)
            return
        av = scr.availableGeometry()
        min_w = min(980, max(780, av.width() - 40))
        min_h = min(600, max(500, av.height() - 40))
        self.setMinimumSize(min_w, min_h)

        norm_w = min(av.width(), max(min_w, int(av.width() * 0.96)))
        norm_h = min(av.height(), max(min_h, int(av.height() * 0.95)))
        pos_x = av.x() + max(0, (av.width() - norm_w) // 2)
        pos_y = av.y() + max(0, (av.height() - norm_h) // 2)
        self.setGeometry(pos_x, pos_y, norm_w, norm_h)

    def _lock_dynamic_label(self, lbl: QLabel, fixed_h: int = 0):
        """Khóa nhãn động không bao giờ tự phình ngang/dọc làm lệch view khi nội dung số liệu thay đổi."""
        lbl.setMinimumWidth(0)
        if fixed_h > 0:
            lbl.setFixedHeight(fixed_h)
            lbl.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Fixed)
        else:
            lbl.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)

    def _configure_flexible_combo(self, cb: QComboBox, min_chars: int = 7, popup_min_w: int = 420):
        """Cho phép QComboBox co giãn mượt theo màn hình mà menu xổ xuống vẫn hiển thị trọn vẹn chữ dài."""
        cb.setSizeAdjustPolicy(QComboBox.AdjustToMinimumContentsLengthWithIcon)
        cb.setMinimumContentsLength(min_chars)
        cb.setMinimumWidth(62)
        cb.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Fixed)
        if cb.view() is not None:
            cb.view().setMinimumWidth(popup_min_w)

    def _configure_stable_table(self, tbl: QTableWidget, col_widths: dict, stretch_col: int):
        """Khóa cột bảng ổn định (không dùng ResizeToContents gây nhảy giật cột mỗi khi đổi số liệu/backtest)."""
        hdr = tbl.horizontalHeader()
        hdr.setStretchLastSection(False)
        for c in range(tbl.columnCount()):
            if c == stretch_col:
                hdr.setSectionResizeMode(c, QHeaderView.Stretch)
            else:
                hdr.setSectionResizeMode(c, QHeaderView.Interactive)
                if c in col_widths:
                    tbl.setColumnWidth(c, col_widths[c])
        tbl.verticalHeader().setVisible(False)
        tbl.verticalHeader().setDefaultSectionSize(26 if getattr(self, "_compact_screen", False) else 28)
        tbl.setVerticalScrollBarPolicy(Qt.ScrollBarAlwaysOn)
        tbl.setAutoScroll(False)
        tbl.setHorizontalScrollMode(QAbstractItemView.ScrollPerPixel)
        tbl.setVerticalScrollMode(QAbstractItemView.ScrollPerPixel)

    def _stabilize_all_widget_minimum_widths(self):
        """Đảm bảo không một QGroupBox, QCheckBox hay QComboBox nào ép cửa sổ phình quá màn hình."""
        for gb in self.findChildren(QGroupBox):
            gb.setMinimumWidth(0)
        for cb in self.findChildren(QComboBox):
            if cb.sizeAdjustPolicy() != QComboBox.AdjustToMinimumContentsLengthWithIcon:
                self._configure_flexible_combo(cb, min_chars=8, popup_min_w=380)

    def _create_kpi_card(self, title: str, default_val: str, val_color: str = "#4ade80"):
        card = QFrame()
        card.setObjectName("KpiCard")
        card.setMinimumWidth(0)
        card.setFixedHeight(50 if getattr(self, "_compact_screen", False) else 56)
        card.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
        vbox = QVBoxLayout(card)
        vbox.setContentsMargins(10, 4, 10, 4)
        vbox.setSpacing(2)
        lbl_t = QLabel(title)
        lbl_t.setStyleSheet("color: #94a3b8; font-size: 11px; font-weight: bold;")
        self._lock_dynamic_label(lbl_t)
        lbl_v = QLabel(default_val)
        lbl_v.setStyleSheet(f"color: {val_color}; font-size: 13px; font-weight: bold;")
        self._lock_dynamic_label(lbl_v)
        vbox.addWidget(lbl_t)
        vbox.addWidget(lbl_v)
        return card, lbl_v

    def _build_ui(self):
        central = QWidget()
        self.setCentralWidget(central)
        main_layout = QVBoxLayout(central)
        main_layout.setContentsMargins(8, 6, 8, 6)
        main_layout.setSpacing(4 if self._compact_screen else 6)

        # ==================== THANH HEADER TINH GỌN (CỐ ĐỊNH CHIỀU CAO, KHÔNG LỆCH VIEW KHI ĐỔI SỐ DƯ) ====================
        header_frame = QFrame()
        header_frame.setFixedHeight(38 if self._compact_screen else 42)
        header_frame.setStyleSheet(
            "background-color: #1e293b; border: 1px solid #334155; border-radius: 8px; padding: 2px 8px;"
        )
        header_row = QHBoxLayout(header_frame)
        header_row.setContentsMargins(6, 2, 6, 2)
        header_row.setSpacing(8)

        self.lbl_app_brand = QLabel("👑 APEX SNIPER VIP")
        self.lbl_app_brand.setStyleSheet(
            "background-color: #451a03; color: #fde047; border: 1px solid #f59e0b; "
            "border-radius: 5px; padding: 3px 8px; font-size: 12px; font-weight: bold;"
        )

        self.lbl_conn_status = QLabel("🟢 EXNESS MT5 READY")
        self.lbl_conn_status.setStyleSheet("font-size: 12.5px; font-weight: bold; color: #4ade80; border: none;")

        self.lbl_account = QLabel("Đang kiểm tra MT5...")
        self.lbl_account.setStyleSheet("color: #cbd5e1; font-weight: bold; border: none;")
        self._lock_dynamic_label(self.lbl_account)

        self.lbl_strategy_badge = QLabel("")
        self.lbl_strategy_badge.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
        self.lbl_strategy_badge.setStyleSheet("color: #38bdf8; font-weight: bold; border: none;")
        self._lock_dynamic_label(self.lbl_strategy_badge)

        self.btn_account_server = QPushButton("🔐 Đăng Nhập / Gói 7N")
        self.btn_account_server.setFixedWidth(186)
        self.btn_account_server.setStyleSheet(
            "background-color: #312e81; color: #fde047; border: 1px solid #818cf8; padding: 4px 8px; font-size: 11.5px;"
        )
        self.btn_account_server.clicked.connect(lambda: self.tabs.setCurrentIndex(3))

        self.btn_connect = QPushButton("🔌 Kết Nối MT5")
        self.btn_connect.setFixedWidth(124)
        self.btn_connect.setToolTip(
            "<b>🔌 Kết Nối Trực Tiếp MetaTrader 5:</b><br>"
            "• Tự động liên kết với phần mềm MT5 đang mở trên máy.<br>"
            "• Tự động nhận diện Sàn (Exness, ICMarkets...) hoặc Quỹ Prop Firm (FTMO, The5ers, FundedNext...) để kích hoạt luật bảo vệ vốn!"
        )
        self.btn_connect.setStyleSheet("background-color: #0284c7; padding: 5px 8px;")
        self.btn_connect.clicked.connect(self.toggle_connection)

        self.btn_auto = QPushButton("▶️ BẬT AUTO TRADE")
        self.btn_auto.setFixedWidth(205)
        self.btn_auto.setToolTip(
            "<b>▶️ Bật / Tạm Dừng Giao Dịch Tự Động AI 18D:</b><br>"
            "• Khi bật, AI quét tín hiệu mỗi 5 giây, tự tính Lot lãi kép chuẩn rủi ro %, tự chặn bẫy Spread/Tin đỏ và tự dời SL hòa vốn (BE) + Trailing Stop!"
        )
        self.btn_auto.setStyleSheet("background-color: #0d9488; padding: 5px 8px;")
        self.btn_auto.clicked.connect(self.toggle_auto_trade)

        self.btn_panic = QPushButton("🛑 Đóng Khẩn")
        self.btn_panic.setFixedWidth(110)
        self.btn_panic.setToolTip(
            "<b>🛑 Cầu Chì Đóng Khẩn Cấp (Panic Close):</b><br>"
            "• Bấm 1 chạm để đóng toàn bộ các lệnh đang mở trên MT5 và tạm dừng Auto-Trade ngay lập tức khi có biến động bất thường."
        )
        self.btn_panic.setStyleSheet("background-color: #dc2626; padding: 5px 8px;")
        self.btn_panic.clicked.connect(self.panic_close_all)

        header_row.addWidget(self.lbl_app_brand)
        header_row.addWidget(self.lbl_conn_status)
        header_row.addWidget(self.lbl_account, 3)
        header_row.addWidget(self.lbl_strategy_badge, 3)
        header_row.addWidget(self.btn_account_server)
        header_row.addWidget(self.btn_connect)
        header_row.addWidget(self.btn_auto)
        header_row.addWidget(self.btn_panic)

        main_layout.addWidget(header_frame)

        # ==================== THANH NHỊP TIM TRỰC TUYẾN (KHÓA CỐ ĐỊNH KHUNG NHÌN) ====================
        self.heartbeat_frame = QFrame()
        self.heartbeat_frame.setFixedHeight(28 if self._compact_screen else 31)
        self.heartbeat_frame.setStyleSheet(
            "background-color: #0b1324; border: 1px solid #f59e0b; border-radius: 6px; padding: 2px 8px;"
        )
        hb_row = QHBoxLayout(self.heartbeat_frame)
        hb_row.setContentsMargins(6, 1, 6, 1)

        self.lbl_heartbeat_status = QLabel("💓 Đang khởi tạo bộ quét tín hiệu trực tuyến...")
        self.lbl_heartbeat_status.setStyleSheet("font-size: 12px; font-weight: bold; color: #fbbf24; border: none;")
        self._lock_dynamic_label(self.lbl_heartbeat_status)

        self.btn_jump_live = QPushButton("📡 Mở Bảng Radar Trực Tiếp")
        self.btn_jump_live.setStyleSheet(
            "background-color: #1e293b; color: #38bdf8; border: 1px solid #38bdf8; padding: 2px 10px; font-size: 11px;"
        )
        self.btn_jump_live.clicked.connect(lambda: self.tabs.setCurrentIndex(1))

        hb_row.addWidget(self.lbl_heartbeat_status, 1)
        hb_row.addWidget(self.btn_jump_live)
        main_layout.addWidget(self.heartbeat_frame)

        # ==================== DẢI TÍNH NĂNG AI & GỢI Ý AI NỔI BẬT (CỐ ĐỊNH VỊ TRÍ NÚT — KHÔNG GIẬT KHI CÓ GỢI Ý) ====================
        self.ai_global_strip = QFrame()
        self.ai_global_strip.setFixedHeight(34 if self._compact_screen else 38)
        self.ai_global_strip.setStyleSheet(
            "QFrame { background-color: #190f36; border: 2px solid #a855f7; border-radius: 7px; padding: 1px 6px; }"
        )
        ai_strip_row = QHBoxLayout(self.ai_global_strip)
        ai_strip_row.setContentsMargins(6, 2, 6, 2)
        ai_strip_row.setSpacing(6)

        self.lbl_ai_core_pill = QLabel("🧠 SIÊU AI 18D")
        self.lbl_ai_core_pill.setToolTip(
            "<b>🧠 Lõi Trí Tuệ Nhân Tạo AI Quant 18 Chiều:</b><br>"
            "• Kết hợp <b>LightGBM 280 Cây Quyết Định</b> + <b>Mạng Nơ-ron PyTorch Self-Attention</b>.<br>"
            "• Tự động chấm điểm xác suất thắng (AI Win %), chặn bẫy quét thanh khoản và tự học sửa sai từ lịch sử lệnh!"
        )
        self.lbl_ai_core_pill.setStyleSheet(
            "background-color: #7e22ce; color: #fde047; border: 1.5px solid #fde047; "
            "border-radius: 5px; padding: 2px 8px; font-size: 11px; font-weight: bold;"
        )

        self.lbl_ai_core_badges = QLabel(
            "🌲 <b>LightGBM</b> • 🧬 <b>PyTorch 18D</b>"
        )
        self.lbl_ai_core_badges.setStyleSheet("color: #f3e8ff; font-size: 11.5px; border: none;")
        self._lock_dynamic_label(self.lbl_ai_core_badges)
        self.lbl_ai_core_badges.setMaximumWidth(310)

        self.lbl_global_ai_hint = QLabel("💡 <b>GỢI Ý AI:</b> Đang tổng hợp dữ liệu thị trường & cấu hình tối ưu...")
        self.lbl_global_ai_hint.setToolTip(
            "<b>💡 Thanh Gợi Ý AI Toàn Cục:</b><br>"
            "• Luôn túc trực ở đầu phần mềm để báo ngay khi AI phát hiện Khung Nến, Tỷ lệ R:R hoặc Phương Pháp tốt hơn cấu hình hiện tại!"
        )
        self.lbl_global_ai_hint.setStyleSheet(
            "background-color: #2e1065; color: #fde047; border: 1px solid #c084fc; "
            "border-radius: 5px; padding: 2px 8px; font-size: 11.5px;"
        )
        self._lock_dynamic_label(self.lbl_global_ai_hint)

        self.btn_global_ai_apply = QPushButton("✅ Cấu Hình Chuẩn")
        self.btn_global_ai_apply.setFixedWidth(144)
        self.btn_global_ai_apply.setToolTip(
            "<b>✨ Áp Dụng Gợi Ý Tối Ưu Của AI (1-Click):</b><br>"
            "• Khi nút này sáng vàng/xanh, bấm 1 chạm để tự động cập nhật toàn bộ thông số tối ưu AI vừa tìm được sang cả Backtest & Live MT5!"
        )
        self.btn_global_ai_apply.setStyleSheet(
            "background-color: #1e293b; color: #86efac; border: 1px solid #16a34a; "
            "border-radius: 5px; padding: 3px 8px; font-size: 11px; font-weight: bold;"
        )
        self.btn_global_ai_apply.clicked.connect(self.on_apply_recommendation_clicked)
        self.btn_global_ai_apply.setEnabled(False)

        self.btn_global_ai_autofind = QPushButton("🤖 AI Tự Chọn Khung & PP")
        self.btn_global_ai_autofind.setToolTip(
            "<b>🤖 AI Tự Đua Top Chọn Khung Nến & Phương Pháp:</b><br>"
            "• Chưa biết nên dùng Khung Nến hay Phương Pháp nào?<br>"
            "• Bấm 1 chạm để AI tự quét chéo <b>7 Phương Pháp × Đa Khung Nến (M5/M15/H1)</b> và tự chọn cấu hình tối ưu nhất!"
        )
        self.btn_global_ai_autofind.setStyleSheet(
            "background-color: #059669; color: #ffffff; border: 1.5px solid #fde047; "
            "border-radius: 5px; padding: 3px 9px; font-size: 11px; font-weight: bold;"
        )
        self.btn_global_ai_autofind.clicked.connect(
            lambda: (
                self.tabs.setCurrentIndex(0),
                self.run_strategy_tournament_view(days=self.current_backtest_days, auto_apply_best=True),
            )
        )

        self.btn_jump_prop_cfg = QPushButton("🏛️ Trade Quỹ")
        self.btn_jump_prop_cfg.setToolTip(
            "<b>🏛️ Tự Động Nhận Diện & Bảo Vệ Luật Quỹ Prop Firm:</b><br>"
            "• Tự nhận diện FTMO, The5ers, FundedNext, FundingPips, Exness...<br>"
            "• Tự khóa phanh Daily Drawdown, Max Drawdown & Lá chắn Tin Đỏ 3 tầng!"
        )
        self.btn_jump_prop_cfg.setStyleSheet(
            "background-color: #0c4a6e; color: #7dd3fc; border: 1px solid #38bdf8; "
            "border-radius: 5px; padding: 3px 8px; font-size: 11px; font-weight: bold;"
        )
        self.btn_jump_prop_cfg.clicked.connect(lambda: self.tabs.setCurrentIndex(2))

        self.btn_jump_ai_tab = QPushButton("🧠 Trung Tâm AI")
        self.btn_jump_ai_tab.setToolTip(
            "<b>🧠 Mở Trung Tâm Bộ Não AI 18D:</b><br>"
            "• Xem trọng số 18 chiều chỉ báo AI đang ưu tiên, ký ức tự học sửa sai và cấu hình chi tiết."
        )
        self.btn_jump_ai_tab.setStyleSheet(
            "background-color: #4c1d95; color: #fde047; border: 1px solid #e879f9; "
            "border-radius: 5px; padding: 3px 8px; font-size: 11px; font-weight: bold;"
        )
        self.btn_jump_ai_tab.clicked.connect(lambda: self.tabs.setCurrentIndex(2))

        self.btn_ai_tour_help = QPushButton("✨ Hướng Dẫn AI")
        self.btn_ai_tour_help.setToolTip(
            "<b>✨ Xem Hướng Dẫn Trực Quan (Spotlight Tour):</b><br>"
            "• Khoanh sáng & giới thiệu nhanh từng phần quan trọng của App và các tính năng nổi bật của AI 18D."
        )
        self.btn_ai_tour_help.setStyleSheet(
            "background-color: #b45309; color: #fef08a; border: 1.5px solid #fde047; "
            "border-radius: 5px; padding: 3px 8px; font-size: 11px; font-weight: bold;"
        )
        self.btn_ai_tour_help.clicked.connect(lambda: self.start_interactive_onboarding_tour(force=True))

        ai_strip_row.addWidget(self.lbl_ai_core_pill)
        ai_strip_row.addWidget(self.lbl_ai_core_badges, 1)
        ai_strip_row.addWidget(self.lbl_global_ai_hint, 2)
        ai_strip_row.addWidget(self.btn_global_ai_apply)
        ai_strip_row.addWidget(self.btn_global_ai_autofind)
        ai_strip_row.addWidget(self.btn_jump_prop_cfg)
        ai_strip_row.addWidget(self.btn_jump_ai_tab)
        ai_strip_row.addWidget(self.btn_ai_tour_help)
        main_layout.addWidget(self.ai_global_strip)

        # ==================== 4 TABS TINH GỌN (TÍCH HỢP ĐĂNG NHẬP & GÓI GIA HẠN NGAY BÊN TRONG TOOL) ====================
        self.tabs = QTabWidget()
        main_layout.addWidget(self.tabs, 1)

        self._build_tab_backtest()
        self._build_tab_live_mt5()
        self._build_tab_ai_and_settings()
        self._build_tab_account_and_plans()
        self.tabs.currentChanged.connect(self._on_active_tab_changed)

    # -------------------------------------------------------------------------
    # TAB 1: BACKTEST LÃI KÉP & TỔNG HỢP SIÊU PHƯƠNG PHÁP AI
    # -------------------------------------------------------------------------
    def _build_tab_backtest(self):
        tab = QWidget()
        layout = QVBoxLayout(tab)
        layout.setSpacing(6)

        # 1. Thanh điều khiển gọn trong 1 khung duy nhất + Phác đồ Acc Real tự động theo Vốn
        ctrl_group = QGroupBox("BỘ ĐIỀU KHIỂN CHIẾN THUẬT & AI HỌC MÔ HÌNH / CHỈ SỐ KỸ THUẬT")
        ctrl_vbox = QVBoxLayout(ctrl_group)
        ctrl_vbox.setContentsMargins(8, 8, 8, 6)
        ctrl_vbox.setSpacing(5)

        row1 = QHBoxLayout()
        row1.setSpacing(5)

        lbl_cap = QLabel("💰 Vốn ($):")
        lbl_cap.setStyleSheet("font-weight: bold; color: #4ade80;")
        self.inp_bt_cap = QDoubleSpinBox()
        self.inp_bt_cap.setRange(10.0, 1000000.0)
        self.inp_bt_cap.setDecimals(0)
        self.inp_bt_cap.setSingleStep(50.0)
        self.inp_bt_cap.setFixedWidth(88)
        self.inp_bt_cap.editingFinished.connect(self.on_quick_capital_or_risk_changed)

        lbl_risk = QLabel("🛡️ Risk:")
        lbl_risk.setStyleSheet("font-weight: bold; color: #fb923c;")
        self.inp_bt_risk = QDoubleSpinBox()
        self.inp_bt_risk.setRange(0.2, 15.0)
        self.inp_bt_risk.setDecimals(1)
        self.inp_bt_risk.setSingleStep(0.5)
        self.inp_bt_risk.setSuffix(" %")
        self.inp_bt_risk.setFixedWidth(70)
        self.inp_bt_risk.editingFinished.connect(self.on_quick_capital_or_risk_changed)

        lbl_sc = QLabel("🎚️ Điểm:")
        lbl_sc.setStyleSheet("font-weight: bold; color: #a78bfa;")
        self.inp_bt_min_score = QSpinBox()
        self.inp_bt_min_score.setRange(45, 95)
        self.inp_bt_min_score.setFixedWidth(58)
        self.inp_bt_min_score.editingFinished.connect(self.on_quick_indicator_param_changed)

        lbl_rr = QLabel("⚖️ R:R:")
        lbl_rr.setStyleSheet("font-weight: bold; color: #34d399;")
        self.inp_bt_rr = QDoubleSpinBox()
        self.inp_bt_rr.setRange(1.0, 10.0)
        self.inp_bt_rr.setDecimals(1)
        self.inp_bt_rr.setSingleStep(0.1)
        self.inp_bt_rr.setFixedWidth(58)
        self.inp_bt_rr.editingFinished.connect(self.on_quick_indicator_param_changed)

        lbl_m = QLabel("🎯 PP:")
        lbl_m.setStyleSheet("font-weight: bold; color: #38bdf8;")
        self.cb_bt_method = QComboBox()
        for m_key, m_name in STRATEGY_METHODS.items():
            self.cb_bt_method.addItem(m_name, m_key)
        self._configure_flexible_combo(self.cb_bt_method, min_chars=12, popup_min_w=520)
        self.cb_bt_method.currentIndexChanged.connect(self.on_bt_method_combo_changed)

        lbl_tf = QLabel("⏱️ Khung:")
        lbl_tf.setStyleSheet("font-weight: bold; color: #f472b6;")
        self.cb_bt_tf = QComboBox()
        for tf_code, tf_label in BACKTEST_TIMEFRAMES.items():
            self.cb_bt_tf.addItem(tf_label, tf_code)
        self._configure_flexible_combo(self.cb_bt_tf, min_chars=9, popup_min_w=440)
        self.cb_bt_tf.currentIndexChanged.connect(self.on_bt_tf_combo_changed)

        lbl_h = QLabel("⏳ Thời Gian:")
        lbl_h.setStyleSheet("font-weight: bold; color: #fbbf24;")
        self.cb_bt_horizon = QComboBox()
        for h_days, h_label in BACKTEST_HORIZONS:
            self.cb_bt_horizon.addItem(h_label, h_days)
        self._configure_flexible_combo(self.cb_bt_horizon, min_chars=9, popup_min_w=320)
        self.cb_bt_horizon.currentIndexChanged.connect(self.on_bt_horizon_combo_changed)

        row1.addWidget(lbl_cap)
        row1.addWidget(self.inp_bt_cap)
        row1.addWidget(lbl_risk)
        row1.addWidget(self.inp_bt_risk)
        row1.addWidget(lbl_sc)
        row1.addWidget(self.inp_bt_min_score)
        row1.addWidget(lbl_rr)
        row1.addWidget(self.inp_bt_rr)
        row1.addWidget(lbl_m)
        row1.addWidget(self.cb_bt_method, 3)
        row1.addWidget(lbl_tf)
        row1.addWidget(self.cb_bt_tf, 2)
        row1.addWidget(lbl_h)
        row1.addWidget(self.cb_bt_horizon, 2)
        ctrl_vbox.addLayout(row1)

        # Thanh Chọn Nhanh Danh Mục Cặp Tiền & Chỉ Số Mỹ (Forex / Vàng / US500 / NAS100 / US30 / BTC)
        sym_bar = QHBoxLayout()
        sym_bar.setSpacing(3)
        lbl_sym_bar = QLabel("🌐 Mã:")
        lbl_sym_bar.setStyleSheet("font-weight: bold; color: #34d399;")
        sym_bar.addWidget(lbl_sym_bar)

        self.cb_market_preset = QComboBox()
        self.cb_market_preset.addItem(
            "📊 Gói Tối Ưu Vốn $50 (Forex + Vàng + S&P500 US500m — Đề xuất)",
            ["EURUSD", "GBPUSD", "USDJPY", "USDCAD", "XAUUSD", "US500"],
        )
        self.cb_market_preset.addItem(
            "🛡️ Gói Thuần Forex + Vàng ($40–$80 — Siêu An Toàn)",
            ["EURUSD", "GBPUSD", "USDJPY", "AUDUSD", "USDCAD", "XAUUSD"],
        )
        self.cb_market_preset.addItem(
            "⚡ Gói Săn Sóng Mỹ + NAS100 ($100+ — USTECm + US500m)",
            ["EURUSD", "GBPUSD", "USDJPY", "USDCAD", "XAUUSD", "US500", "NAS100"],
        )
        self.cb_market_preset.addItem(
            "🔥 Gói Full Chỉ Số Mỹ & BTC 24/7 ($180+)",
            ["EURUSD", "GBPUSD", "USDJPY", "GBPJPY", "XAUUSD", "US500", "NAS100", "US30", "BTCUSD"],
        )
        self.cb_market_preset.addItem("✍️ Tùy Chỉnh Thủ Công (Tích chọn bên phải)", None)
        self._configure_flexible_combo(self.cb_market_preset, min_chars=7, popup_min_w=460)
        self.cb_market_preset.currentIndexChanged.connect(self.on_market_preset_selected)
        sym_bar.addWidget(self.cb_market_preset, 1)

        self.symbol_checkboxes = {}
        quick_Order = [
            "EURUSD", "GBPUSD", "USDJPY", "AUDUSD", "USDCAD", "GBPJPY",
            "XAUUSD", "US500", "NAS100", "US30", "BTCUSD",
        ]
        for s_code in quick_Order:
            sp = get_instrument_spec(s_code)
            cat = sp.get("category", "FOREX")
            chk = QCheckBox(s_code)
            chk.setSizePolicy(QSizePolicy.Preferred, QSizePolicy.Fixed)
            if cat == "INDEX":
                chk.setStyleSheet("QCheckBox { spacing: 2px; font-weight: bold; color: #38bdf8; font-size: 10.5px; }")
            elif cat == "GOLD":
                chk.setStyleSheet("QCheckBox { spacing: 2px; font-weight: bold; color: #fbbf24; font-size: 10.5px; }")
            elif cat == "CRYPTO":
                chk.setStyleSheet("QCheckBox { spacing: 2px; font-weight: bold; color: #c084fc; font-size: 10.5px; }")
            else:
                chk.setStyleSheet("QCheckBox { spacing: 2px; color: #e2e8f0; font-size: 10.5px; }")
            ex_alias = sp.get("mt5_aliases", [s_code])[0]
            chk.setToolTip(
                f"{sp.get('label', s_code)}\n"
                f"• Mã trên Exness MT5: {ex_alias}\n"
                f"• Lot tối thiểu sàn quy định: {sp.get('min_lot', 0.01)} lot\n"
                f"• Vốn khuyến nghị an toàn: >= ${sp.get('min_capital', 40)}"
            )
            self.symbol_checkboxes[s_code] = chk
            sym_bar.addWidget(chk)

        btn_apply_syms = QPushButton("✅ Áp Dụng")
        btn_apply_syms.setStyleSheet("background-color: #0d9488; padding: 4px 8px; font-size: 11px; font-weight: bold;")
        btn_apply_syms.clicked.connect(self.on_apply_quick_symbols_clicked)
        sym_bar.addWidget(btn_apply_syms)
        ctrl_vbox.addLayout(sym_bar)

        # Thanh hiển thị Phác Đồ Acc Real Tự Động Theo Vốn Đầu Vào (Cố định chiều cao 2 dòng — Không giật layout)
        self.lbl_real_prescription = QLabel("")
        self.lbl_real_prescription.setWordWrap(True)
        self._lock_dynamic_label(self.lbl_real_prescription, fixed_h=38 if self._compact_screen else 42)
        self.lbl_real_prescription.setStyleSheet(
            "background-color: #0f172a; color: #38bdf8; border: 1px solid #0284c7; "
            "border-radius: 6px; padding: 3px 8px; font-size: 11.5px; font-weight: bold;"
        )
        ctrl_vbox.addWidget(self.lbl_real_prescription)

        row2 = QHBoxLayout()
        row2.setSpacing(6)
        self.btn_multi_horizon = QPushButton(
            "🧠 Huấn Luyện Sâu AI 18D (LightGBM + PyTorch)"
        )
        self.btn_multi_horizon.setMinimumWidth(160)
        self.btn_multi_horizon.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
        self.btn_multi_horizon.setToolTip(
            "<b>🧠 Huấn Luyện Sâu AI 18 Chiều Đa Chu Kỳ:</b><br>"
            "• Dạy trực tiếp <b>LightGBM 280 Cây Quyết Định</b> + <b>Mạng Nơ-ron PyTorch Self-Attention</b> qua 12 chu kỳ (1 Tuần ➔ 10 Năm).<br>"
            "• AI tự ghi nhớ mô hình nến thắng cao và chặn các bẫy quét thanh khoản!"
        )
        self.btn_multi_horizon.setStyleSheet(
            "background-color: #6d28d9; color: #fde047; border: 1.5px solid #e879f9; "
            "padding: 6px 8px; font-size: 12px; font-weight: bold;"
        )
        self.btn_multi_horizon.clicked.connect(self.run_multi_horizon_training_view)

        self.btn_synthesize = QPushButton(
            "🤖 AI Tự Chọn Phương Pháp & Khung Nến Tối Ưu"
        )
        self.btn_synthesize.setMinimumWidth(180)
        self.btn_synthesize.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
        self.btn_synthesize.setToolTip(
            "<b>🤖 Giải Đấu AI Tự Chọn Cấu Hình Tối Ưu Nhất:</b><br>"
            "• AI tự động quét chéo toàn bộ <b>7 Chiến Thuật Tinh Hoa × Đa Khung Nến (M5, M15, H1)</b>.<br>"
            "• Loại bỏ phương án âm tiền, loại bỏ nhiễu Spread nến M1.<br>"
            "• Tự động chọn & đồng bộ cặp <b>[Phương Pháp + Khung Nến] Hạng #1</b> sang cả Backtest lẫn Chạy Live MT5!"
        )
        self.btn_synthesize.setStyleSheet(
            "background-color: #059669; color: #ffffff; border: 2px solid #fde047; "
            "padding: 6px 8px; font-size: 12px; font-weight: bold;"
        )
        self.btn_synthesize.clicked.connect(
            lambda: self.run_strategy_tournament_view(days=self.current_backtest_days, auto_apply_best=True)
        )

        self.btn_run_single = QPushButton("⚡ Backtest Nhanh")
        self.btn_run_single.setMinimumWidth(120)
        self.btn_run_single.setSizePolicy(QSizePolicy.Preferred, QSizePolicy.Fixed)
        self.btn_run_single.setToolTip(
            "<b>⚡ Kiểm Định Lãi Kép Thực Chiến Acc Real:</b><br>"
            "• Chạy mô phỏng lãi kép trên dữ liệu nến thực tế (đã trừ Spread & Slippage thật) cho Phương Pháp và Khung Nến đang chọn."
        )
        self.btn_run_single.setStyleSheet("background-color: #2563eb; padding: 6px 10px; font-size: 12px;")
        self.btn_run_single.clicked.connect(self.on_click_run_selected_backtest)

        self.chk_use_ai = QCheckBox("🧠 Bật AI Chặn Bẫy")
        self.chk_use_ai.setChecked(True)
        self.chk_use_ai.setToolTip(
            "<b>🧠 Bộ Lọc AI 18D Chặn Bẫy Chỉ Số & Cứu Vốn:</b><br>"
            "• Khi tích bật, AI kiểm tra xác suất thắng (AI Win %) trước mỗi tín hiệu kỹ thuật để chặn các cú false-breakout / quét SL giả."
        )
        self.chk_use_ai.setStyleSheet(
            "background-color: #2e1065; color: #fde047; border: 1.5px solid #c084fc; "
            "border-radius: 6px; padding: 5px 8px; font-size: 11.5px; font-weight: bold;"
        )
        self.chk_use_ai.stateChanged.connect(lambda _st: self._schedule_incremental_single_backtest())

        row2.addWidget(self.btn_multi_horizon, 2)
        row2.addWidget(self.btn_synthesize, 2)
        row2.addWidget(self.btn_run_single, 1)
        row2.addWidget(self.chk_use_ai)
        ctrl_vbox.addLayout(row2)

        # Thanh Tiến Trình Backtest & Tối Ưu Chỉ Số Thời Gian Thực (0% -> 100%)
        prog_row = QHBoxLayout()
        prog_row.setSpacing(8)
        self.pb_backtest = QProgressBar()
        self.pb_backtest.setRange(0, 100)
        self.pb_backtest.setValue(100)
        self.pb_backtest.setFixedWidth(180)
        self.pb_backtest.setFixedHeight(18)
        self.pb_backtest.setStyleSheet(
            "QProgressBar { background-color: #0f172a; border: 1px solid #334155; border-radius: 5px; text-align: center; color: #f8fafc; font-weight: bold; font-size: 11px; }"
            "QProgressBar::chunk { background-color: #0284c7; border-radius: 4px; }"
        )
        self.lbl_bt_progress = QLabel("✅ Sẵn sàng — Thay đổi bất kỳ 1 chỉ số nào bên trên sẽ tự động tính lại đúng chỉ số đó (1 lần duy nhất).")
        self.lbl_bt_progress.setStyleSheet("color: #93c5fd; font-size: 11.5px; font-weight: bold;")
        self._lock_dynamic_label(self.lbl_bt_progress, fixed_h=20)
        prog_row.addWidget(self.pb_backtest)
        prog_row.addWidget(self.lbl_bt_progress, 1)
        ctrl_vbox.addLayout(prog_row)

        layout.addWidget(ctrl_group)

        # 2. Bốn Thẻ KPI Đánh Giá Độ Chính Xác AI & Kỳ Vọng Thực Chiến Acc Real (Chia đều 4 cột cố định — Không nhảy ngang)
        kpi_row = QHBoxLayout()
        kpi_row.setSpacing(6)
        card1, self.kpi_compound = self._create_kpi_card(
            "🛡️ KỲ VỌNG VỐN THỰC CHIẾN ACC REAL", "$50.00 ➔ $0.00", "#4ade80"
        )
        card2, self.kpi_winrate = self._create_kpi_card(
            "📊 WINRATE & GIẢI PHẪU TP / TRAIL / BE / SL", "0.0% ➔ 0.0% (0W / 0L)", "#38bdf8"
        )
        card3, self.kpi_pf_dd = self._create_kpi_card(
            "📈 PROFIT FACTOR & KIỂM ĐỊNH DD QUỸ", "PF: 0.00 ➔ 0.00 | Max DD: 0.0%", "#fbbf24"
        )
        card4, self.kpi_ai_gen = self._create_kpi_card(
            "🧠✨ TÍNH NĂNG AI CHẶN BẪY & CỨU VỐN", "Gen #1 | Chặn 0 bẫy (0% chuẩn)", "#fde047"
        )
        self.kpi_ai_card = card4
        card4.setToolTip(
            "<b>🧠 Thống Kê Sức Mạnh AI Chặn Bẫy Cứu Vốn:</b><br>"
            "• Hiển thị Thế hệ trí tuệ AI (Gen), tổng số tín hiệu giả / bẫy quét SL mà AI 18D đã chặn thành công và số đơn vị R vốn cứu được!"
        )
        card4.setStyleSheet(
            "QFrame#KpiCard { background-color: #211042; border: 2px solid #c084fc; border-radius: 8px; padding: 4px 8px; }"
        )
        kpi_row.addWidget(card1, 1)
        kpi_row.addWidget(card2, 1)
        kpi_row.addWidget(card3, 1)
        kpi_row.addWidget(card4, 1)
        layout.addLayout(kpi_row)

        # 2.5. Khung CỐ VẤN AI GỢI Ý TỐI ƯU SAU BACKTEST (Cố định chiều cao — Không bao giờ đẩy lệch 2 bảng bên dưới)
        self.rec_frame = QFrame()
        self.rec_frame.setFixedHeight(68 if self._compact_screen else 76)
        self.rec_frame.setToolTip(
            "<b>🤖 Hộp Cố Vấn AI Phân Tích & Đề Xuất Tối Ưu:</b><br>"
            "• Tự động đánh giá mã chủ lực gánh lãi, khung giờ vàng hiệu quả nhất và phát hiện bộ thông số tốt hơn để bấm áp dụng 1 chạm!"
        )
        self.rec_frame.setStyleSheet(
            "QFrame { background-color: #172013; border: 2px solid #f59e0b; border-radius: 9px; padding: 4px 10px; }"
        )
        rec_row = QHBoxLayout(self.rec_frame)
        rec_row.setContentsMargins(6, 3, 6, 3)
        rec_row.setSpacing(10)

        self.lbl_rec_ai_badge = QLabel("🤖 GỢI Ý TỪ AI\n⚡ CỐ VẤN TỐI ƯU")
        self.lbl_rec_ai_badge.setAlignment(Qt.AlignCenter)
        self.lbl_rec_ai_badge.setFixedSize(124, 52 if self._compact_screen else 58)
        self.lbl_rec_ai_badge.setStyleSheet(
            "background-color: #78350f; color: #fde047; border: 1px solid #fbbf24; "
            "border-radius: 7px; padding: 4px 6px; font-size: 11.5px; font-weight: bold;"
        )

        self.lbl_bt_recommendation = QLabel(
            "💡 <b style='color:#fde047;'>GỢI Ý TỐI ƯU TỪ TRÍ TUỆ NHÂN TẠO:</b> Đang phân tích dữ liệu lịch sử để đề xuất bộ chỉ số, danh mục mã & khung giờ tối ưu nhất cho tài khoản..."
        )
        self.lbl_bt_recommendation.setWordWrap(True)
        self._lock_dynamic_label(self.lbl_bt_recommendation, fixed_h=56 if self._compact_screen else 64)
        self.lbl_bt_recommendation.setStyleSheet("color: #f8fafc; font-size: 12px; border: none;")

        self.btn_apply_rec = QPushButton("✨ ÁP DỤNG GỢI Ý AI SANG LIVE")
        self.btn_apply_rec.setFixedSize(212, 40 if self._compact_screen else 44)
        self.btn_apply_rec.setStyleSheet(
            "background-color: #059669; color: #ffffff; font-weight: bold; font-size: 12px; "
            "padding: 6px 12px; border-radius: 7px; border: 2px solid #34d399;"
        )
        self.btn_apply_rec.clicked.connect(self.on_apply_recommendation_clicked)
        self.btn_apply_rec.setEnabled(False)

        rec_row.addWidget(self.lbl_rec_ai_badge)
        rec_row.addWidget(self.lbl_bt_recommendation, 1)
        rec_row.addWidget(self.btn_apply_rec)
        layout.addWidget(self.rec_frame)

        # 3. Splitter 2 Bảng: Bảng Xếp Hạng Tổng Hợp ở trên + Nhật Ký Lệnh Thực Chiến ở dưới
        self.bt_splitter = QSplitter(Qt.Vertical)
        self.bt_splitter.setChildrenCollapsible(False)

        self.rank_group = QGroupBox(
            "🏆 BẢNG XẾP HẠNG AI & CÁC PHƯƠNG PHÁP (Click dòng bất kỳ để chọn Phương Pháp + Khung Nến)"
        )
        rank_layout = QVBoxLayout(self.rank_group)
        rank_layout.setContentsMargins(6, 6, 6, 4)
        self.tbl_strategy_ranking = QTableWidget(0, 9)
        self.tbl_strategy_ranking.setHorizontalHeaderLabels(
            [
                "Hạng",
                "Phương Pháp / Chu Kỳ Học AI",
                "Khung & Số Lệnh",
                "WR (Trước ➔ Sau AI)",
                "PF (Trước ➔ Sau AI)",
                "Chặn Bẫy (% Chuẩn)",
                "Max DD",
                "Số Dư Acc Real ($)",
                "Lãi Ròng & ROI",
            ]
        )
        self._configure_stable_table(
            self.tbl_strategy_ranking,
            {0: 108, 2: 148, 3: 132, 4: 124, 5: 146, 6: 82, 7: 142, 8: 156},
            stretch_col=1,
        )
        self.tbl_strategy_ranking.setAlternatingRowColors(True)
        self.tbl_strategy_ranking.setSelectionBehavior(QTableWidget.SelectRows)
        self.tbl_strategy_ranking.cellClicked.connect(self.on_ranking_table_row_clicked)
        rank_layout.addWidget(self.tbl_strategy_ranking)
        self.bt_splitter.addWidget(self.rank_group)

        self.trades_group = QGroupBox("📋 NHẬT KÝ CHI TIẾT TỪNG LỆNH LÃI KÉP")
        trades_layout = QVBoxLayout(self.trades_group)
        trades_layout.setContentsMargins(6, 6, 6, 4)
        trades_layout.setSpacing(3)

        self.lbl_trades_summary = QLabel("📊 Đang tổng hợp thống kê chi tiết lệnh theo từng cặp tiền...")
        self.lbl_trades_summary.setStyleSheet(
            "background-color: #0f172a; color: #7dd3fc; border: 1px solid #1e3a5f; "
            "border-radius: 4px; padding: 2px 8px; font-size: 11.5px; font-weight: bold;"
        )
        self._lock_dynamic_label(self.lbl_trades_summary, fixed_h=22)
        trades_layout.addWidget(self.lbl_trades_summary)

        self.tbl_bt = QTableWidget(0, 11)
        self.tbl_bt.setHorizontalHeaderLabels(
            [
                "Lệnh #",
                "Giờ Mở",
                "Giờ Đóng",
                "Cặp Tiền",
                "Loại",
                "Lot Lãi Kép",
                "Giá Vào ➔ Đóng",
                "SL (Pips)",
                "Kết Quả (R)",
                "Lãi/Lỗ ($)",
                "Số Dư Lãi Kép ($) & Lý Do Vào Lệnh / AI",
            ]
        )
        self._configure_stable_table(
            self.tbl_bt,
            {0: 66, 1: 100, 2: 100, 3: 80, 4: 56, 5: 84, 6: 158, 7: 72, 8: 138, 9: 94},
            stretch_col=10,
        )
        self.tbl_bt.setAlternatingRowColors(True)
        trades_layout.addWidget(self.tbl_bt)
        self.bt_splitter.addWidget(self.trades_group)

        self.bt_splitter.setSizes([185, 330] if self._compact_screen else [215, 360])
        layout.addWidget(self.bt_splitter, 1)

        self.tabs.addTab(tab, "📈 1. Backtest Lãi Kép & Siêu Phương Pháp AI")

    # -------------------------------------------------------------------------
    # TAB 2: GIAO DỊCH THỰC TẾ EXNESS MT5 (RADAR & LỆNH ĐANG MỞ)
    # -------------------------------------------------------------------------
    def _build_tab_live_mt5(self):
        tab = QWidget()
        layout = QVBoxLayout(tab)
        layout.setSpacing(6)

        live_bar = QHBoxLayout()
        live_bar.setSpacing(6)
        self.lbl_live_equity = QLabel("💰 Số dư MT5: Chưa kết nối — Đang hiển thị Radar theo dữ liệu gần nhất")
        self.lbl_live_equity.setStyleSheet("font-size: 12.5px; font-weight: bold; color: #4ade80;")
        self._lock_dynamic_label(self.lbl_live_equity, fixed_h=24)

        lbl_live_m = QLabel("🎯 PP:")
        lbl_live_m.setStyleSheet("font-weight: bold; color: #38bdf8;")
        self.cb_live_method = QComboBox()
        for m_key, m_name in STRATEGY_METHODS.items():
            short_m_name = m_name.split("(")[0].strip()
            self.cb_live_method.addItem(short_m_name, m_key)
        self._configure_flexible_combo(self.cb_live_method, min_chars=12, popup_min_w=440)
        self.cb_live_method.setMaximumWidth(260)
        self.cb_live_method.setToolTip("Chọn trực tiếp Phương Pháp Giao Dịch cho chế độ Chạy Live (đồng bộ tức thì với Tab Backtest)")
        self.cb_live_method.currentIndexChanged.connect(self.on_live_method_combo_changed)

        lbl_live_tf = QLabel("⏱️ Khung:")
        lbl_live_tf.setStyleSheet("font-weight: bold; color: #f472b6;")
        self.cb_live_tf = QComboBox()
        live_tf_items = [
            ("AUTO", "🤖 AI Tự Động"),
            ("M5", "⚡ Nến M5"),
            ("M15", "📊 Nến M15"),
            ("H1", "🏛️ Nến H1"),
            ("M1", "🔥 Nến M1"),
        ]
        for tf_k, tf_txt in live_tf_items:
            self.cb_live_tf.addItem(tf_txt, tf_k)
        self.cb_live_tf.setFixedWidth(122)
        self.cb_live_tf.setToolTip("Khung nến vào lệnh trực tiếp trên MT5 (đồng bộ tự động khi AI chọn Khung Nến Tối Ưu)")
        self.cb_live_tf.currentIndexChanged.connect(self.on_live_tf_combo_changed)

        lbl_sens = QLabel("⚡ Độ Nhạy:")
        lbl_sens.setStyleSheet("font-weight: bold; color: #fbbf24;")
        self.cb_sensitivity = QComboBox()
        for s_key, s_label in SENSITIVITY_MODES.items():
            self.cb_sensitivity.addItem(s_label, s_key)
        self._configure_flexible_combo(self.cb_sensitivity, min_chars=10, popup_min_w=360)
        self.cb_sensitivity.setMaximumWidth(210)
        self.cb_sensitivity.currentIndexChanged.connect(self.on_sensitivity_mode_changed)

        btn_inspect_now = QPushButton("🔍 Kiểm Tra")
        btn_inspect_now.setStyleSheet("background-color: #7c3aed; padding: 5px 9px;")
        btn_inspect_now.clicked.connect(self.on_manual_inspect_all)

        btn_sync_mt5 = QPushButton("🔄 Đồng Bộ")
        btn_sync_mt5.setStyleSheet("background-color: #0369a1; padding: 5px 9px;")
        btn_sync_mt5.clicked.connect(self.on_click_sync_live_candles_only)

        btn_test_order = QPushButton("🎯 Test 0.01")
        btn_test_order.setStyleSheet("background-color: #ea580c; padding: 5px 9px;")
        btn_test_order.clicked.connect(self.fire_test_order_mt5)

        live_bar.addWidget(self.lbl_live_equity, 3)
        live_bar.addWidget(lbl_live_m)
        live_bar.addWidget(self.cb_live_method, 2)
        live_bar.addWidget(lbl_live_tf)
        live_bar.addWidget(self.cb_live_tf)
        live_bar.addWidget(lbl_sens)
        live_bar.addWidget(self.cb_sensitivity, 1)
        live_bar.addWidget(btn_inspect_now)
        live_bar.addWidget(btn_sync_mt5)
        live_bar.addWidget(btn_test_order)
        layout.addLayout(live_bar)

        # Thanh Giám Sát Tự Nhận Diện Quỹ Prop Firm / Sàn MT5 (Cố định chiều cao — Không giật bảng Radar)
        self.lbl_live_prop_guard = QLabel("")
        self.lbl_live_prop_guard.setWordWrap(True)
        self._lock_dynamic_label(self.lbl_live_prop_guard, fixed_h=30 if self._compact_screen else 34)
        self.lbl_live_prop_guard.setStyleSheet(
            "background-color: #0b192c; color: #7dd3fc; border: 1px solid #0284c7; "
            "border-radius: 6px; padding: 3px 10px; font-size: 11.5px; font-weight: bold;"
        )
        layout.addWidget(self.lbl_live_prop_guard)

        # ==================== BẢNG CỐ VẤN AI TRỰC TIẾP & GỢI Ý HÀNH ĐỘNG (CỐ ĐỊNH CHIỀU CAO) ====================
        self.live_ai_advisor_frame = QFrame()
        self.live_ai_advisor_frame.setFixedHeight(62 if self._compact_screen else 68)
        self.live_ai_advisor_frame.setToolTip(
            "<b>🤖 Cố Vấn AI Thực Chiến Thời Gian Thực:</b><br>"
            "• Tổng hợp trực tiếp điểm hội tụ kỹ thuật + xác suất thắng <b>AI Win %</b> trên toàn bộ danh mục mã để chỉ ra kèo sáng nhất!"
        )
        self.live_ai_advisor_frame.setStyleSheet(
            "QFrame { background-color: #190f36; border: 2px solid #a855f7; border-radius: 9px; padding: 3px 8px; }"
        )
        live_ai_row = QHBoxLayout(self.live_ai_advisor_frame)
        live_ai_row.setContentsMargins(6, 3, 6, 3)
        live_ai_row.setSpacing(10)

        self.lbl_live_ai_badge = QLabel("🤖 CỐ VẤN AI LIVE\n⚡ GỢI Ý TRỰC TIẾP")
        self.lbl_live_ai_badge.setAlignment(Qt.AlignCenter)
        self.lbl_live_ai_badge.setFixedSize(134, 48 if self._compact_screen else 52)
        self.lbl_live_ai_badge.setStyleSheet(
            "background-color: #4c1d95; color: #fde047; border: 1px solid #c084fc; "
            "border-radius: 7px; padding: 4px 6px; font-size: 11.5px; font-weight: bold;"
        )

        self.lbl_live_ai_advice = QLabel(
            "🤖 <b style='color:#fde047;'>CỐ VẤN AI TRỰC TIẾP:</b> Đang quét toàn bộ chỉ báo 18 chiều (LightGBM + PyTorch Attention + VSA + ICT-B2) để tìm điểm vào lệnh an toàn nhất..."
        )
        self.lbl_live_ai_advice.setWordWrap(True)
        self._lock_dynamic_label(self.lbl_live_ai_advice, fixed_h=50 if self._compact_screen else 56)
        self.lbl_live_ai_advice.setStyleSheet("color: #f8fafc; font-size: 12px; border: none;")

        self.btn_live_ai_action = QPushButton("📌 Ghim Phân Tích AI Top #1")
        self.btn_live_ai_action.setFixedSize(204, 38 if self._compact_screen else 42)
        self.btn_live_ai_action.setStyleSheet(
            "background-color: #6d28d9; color: #fde047; font-weight: bold; font-size: 11.5px; "
            "padding: 6px 10px; border-radius: 7px; border: 1px solid #c084fc;"
        )
        self.btn_live_ai_action.clicked.connect(self.on_live_ai_action_clicked)

        live_ai_row.addWidget(self.lbl_live_ai_badge)
        live_ai_row.addWidget(self.lbl_live_ai_advice, 1)
        live_ai_row.addWidget(self.btn_live_ai_action)
        layout.addWidget(self.live_ai_advisor_frame)

        self.live_splitter = QSplitter(Qt.Vertical)
        self.live_splitter.setChildrenCollapsible(False)

        self.scanner_group = QGroupBox("📡 RADAR TÍN HIỆU AI TRỰC TIẾP")
        s_layout = QVBoxLayout(self.scanner_group)
        s_layout.setContentsMargins(6, 6, 6, 4)
        self.tbl_scanner = QTableWidget(0, 11)
        self.tbl_scanner.setHorizontalHeaderLabels(
            [
                "Cặp Tiền",
                "Giá Hiện Tại",
                "Spread",
                "Xu Hướng",
                "ADX",
                "RSI",
                "Điểm AI & KT",
                "🧠 AI Win %",
                "SL / TP Dự Kiến",
                "Lot AI",
                "🤖 Phán Quyết & Gợi Ý Của AI (Vì Sao Vào / Chờ / Chặn Bẫy)",
            ]
        )
        self._configure_stable_table(
            self.tbl_scanner,
            {0: 84, 1: 92, 2: 68, 3: 82, 4: 54, 5: 54, 6: 88, 7: 84, 8: 132, 9: 66},
            stretch_col=10,
        )
        self.tbl_scanner.setAlternatingRowColors(True)
        self.tbl_scanner.cellClicked.connect(self.on_scanner_row_clicked)
        s_layout.addWidget(self.tbl_scanner)
        self.live_splitter.addWidget(self.scanner_group)

        self.pos_group = QGroupBox("⚡ LỆNH ĐANG MỞ TRÊN MT5 & CHIẾN THUẬT SL / TRAILING TỰ ĐỘNG")
        p_layout = QVBoxLayout(self.pos_group)
        p_layout.setContentsMargins(6, 6, 6, 4)
        self.tbl_positions = QTableWidget(0, 11)
        self.tbl_positions.setHorizontalHeaderLabels(
            [
                "Ticket",
                "Cặp Tiền",
                "Loại",
                "Lot Lãi Kép",
                "Giá Mở",
                "Giá Hiện Tại",
                "Stop Loss",
                "Take Profit",
                "Lãi/Lỗ (R)",
                "Lợi Nhuận ($) & Bảo Vệ",
                "Phân Tích Chart & Chiến Thuật Live",
            ]
        )
        self._configure_stable_table(
            self.tbl_positions,
            {0: 84, 1: 80, 2: 56, 3: 78, 4: 86, 5: 86, 6: 86, 7: 86, 8: 78, 9: 146},
            stretch_col=10,
        )
        self.tbl_positions.setAlternatingRowColors(True)
        p_layout.addWidget(self.tbl_positions)
        self.live_splitter.addWidget(self.pos_group)

        self.bottom_splitter = QSplitter(Qt.Horizontal)
        self.bottom_splitter.setChildrenCollapsible(False)

        report_group = QGroupBox(
            "🧠 PHÂN TÍCH CHI TIẾT LỆNH & RADAR (Click 1 dòng Radar để ghim)"
        )
        r_layout = QVBoxLayout(report_group)
        self.txt_scan_report = QTextEdit()
        self.txt_scan_report.setReadOnly(True)
        self.txt_scan_report.setStyleSheet("font-family: Consolas, 'Courier New', monospace; font-size: 12px;")
        self.txt_scan_report.setPlainText(
            "⏳ Đang chờ chu kỳ quét hoặc bấm [🔍 Kiểm Tra] để xem chi tiết từng chỉ số, "
            "trend, lý do vì sao vào được / không vào được và tỉ lệ Win % dự kiến..."
        )
        r_layout.addWidget(self.txt_scan_report)
        self.bottom_splitter.addWidget(report_group)

        log_group = QGroupBox("📝 NHẬT KÝ HOẠT ĐỘNG HỆ THỐNG")
        l_layout = QVBoxLayout(log_group)
        self.txt_log = QTextEdit()
        self.txt_log.setReadOnly(True)
        # Giới hạn tối đa 400 khối dòng nhật ký để chống rò rỉ RAM khi treo máy/VPS 24/7 nhiều tuần liên tục
        self.txt_log.document().setMaximumBlockCount(400)
        l_layout.addWidget(self.txt_log)
        self.bottom_splitter.addWidget(log_group)

        self.bottom_splitter.setSizes([640, 420])
        self.live_splitter.addWidget(self.bottom_splitter)

        self.live_splitter.setSizes([190, 115, 220] if self._compact_screen else [205, 130, 235])
        layout.addWidget(self.live_splitter, 1)

        self.tabs.addTab(tab, "🚀 2. Giao Dịch Thực Tế MT5 (Cá Nhân & Trade Quỹ)")

    # -------------------------------------------------------------------------
    # TAB 3: TRUNG TÂM TÍNH NĂNG TRÍ TUỆ NHÂN TẠO (AI) & CẤU HÌNH GỌN
    # -------------------------------------------------------------------------
    def _create_ai_feature_showcase_card(self, border_color: str, bg_color: str) -> QLabel:
        lbl = QLabel("")
        lbl.setWordWrap(True)
        self._lock_dynamic_label(lbl)
        lbl.setStyleSheet(
            f"background-color: {bg_color}; color: #f8fafc; border: 1.5px solid {border_color}; "
            "border-radius: 8px; padding: 6px 9px; font-size: 11.5px;"
        )
        return lbl

    def _build_tab_ai_and_settings(self):
        tab = QWidget()
        layout = QHBoxLayout(tab)
        layout.setSpacing(10)

        # Cột Trái: Trung Tâm Tính Năng AI, Trọng Số 18D, Gợi Ý Tự Sửa Sai & Ký Ức Đã Học
        ai_box = QGroupBox("👑✨ TRUNG TÂM TRÍ TUỆ NHÂN TẠO AI QUANT 18D & KÝ ỨC TỰ HỌC SỬA SAI")
        self.tab3_ai_box = ai_box
        ai_box.setStyleSheet(
            "QGroupBox { border: 2px solid #a855f7; border-radius: 8px; margin-top: 8px; padding-top: 12px; "
            "font-weight: bold; color: #fde047; background-color: #140e29; }"
            "QGroupBox::title { subcontrol-origin: margin; left: 12px; padding: 0 6px; }"
        )
        ai_layout = QVBoxLayout(ai_box)
        ai_layout.setSpacing(6)

        ai_top_bar = QHBoxLayout()
        self.lbl_ai_stats = QLabel("Đang tải trạng thái Bộ Não AI...")
        self._lock_dynamic_label(self.lbl_ai_stats)
        self.lbl_ai_stats.setStyleSheet(
            "background-color: #1e1b4b; color: #fde047; border: 1px solid #8b5cf6; "
            "border-radius: 6px; padding: 5px 8px; font-size: 12px; font-weight: bold;"
        )

        btn_tab3_evolve = QPushButton("🤖 AI Tự Chọn Khung & PP")
        btn_tab3_evolve.setStyleSheet(
            "background-color: #059669; color: #ffffff; border: 1px solid #fde047; "
            "padding: 5px 9px; font-size: 11px; font-weight: bold; border-radius: 6px;"
        )
        btn_tab3_evolve.clicked.connect(
            lambda: (self.tabs.setCurrentIndex(0), self.run_strategy_tournament_view(days=self.current_backtest_days, auto_apply_best=True))
        )

        btn_tab3_train18 = QPushButton("🧠 Huấn Luyện 18D")
        btn_tab3_train18.setStyleSheet(
            "background-color: #6d28d9; color: #fde047; border: 1px solid #c084fc; "
            "padding: 5px 9px; font-size: 11px; font-weight: bold; border-radius: 6px;"
        )
        btn_tab3_train18.clicked.connect(
            lambda: (self.tabs.setCurrentIndex(0), self.run_multi_horizon_training_view())
        )

        ai_top_bar.addWidget(self.lbl_ai_stats, 1)
        ai_top_bar.addWidget(btn_tab3_evolve)
        ai_top_bar.addWidget(btn_tab3_train18)
        ai_layout.addLayout(ai_top_bar)

        # Lưới 4 Thẻ Nổi Bật Các Công Nghệ Cốt Lõi Của AI
        feat_grid = QGridLayout()
        feat_grid.setSpacing(6)
        self.lbl_ai_feat_lgbm = self._create_ai_feature_showcase_card("#8b5cf6", "#1a1230")
        self.lbl_ai_feat_torch = self._create_ai_feature_showcase_card("#38bdf8", "#0d1f33")
        self.lbl_ai_feat_shield = self._create_ai_feature_showcase_card("#f59e0b", "#271a07")
        self.lbl_ai_feat_memory = self._create_ai_feature_showcase_card("#10b981", "#07261b")
        feat_grid.addWidget(self.lbl_ai_feat_lgbm, 0, 0)
        feat_grid.addWidget(self.lbl_ai_feat_torch, 0, 1)
        feat_grid.addWidget(self.lbl_ai_feat_shield, 1, 0)
        feat_grid.addWidget(self.lbl_ai_feat_memory, 1, 1)
        ai_layout.addLayout(feat_grid)

        # Thanh Trọng Số Chỉ Báo 18 Chiều AI Đang Ưu Tiên Nhất
        self.lbl_ai_feature_bars = QLabel("")
        self.lbl_ai_feature_bars.setWordWrap(True)
        self._lock_dynamic_label(self.lbl_ai_feature_bars)
        self.lbl_ai_feature_bars.setStyleSheet(
            "background-color: #0f172a; color: #e2e8f0; border: 1px solid #475569; "
            "border-radius: 7px; padding: 5px 8px; font-size: 11.5px;"
        )
        ai_layout.addWidget(self.lbl_ai_feature_bars)

        # Hộp GỢI Ý CHIẾN LƯỢC TỪ KÝ ỨC AI & BÀI HỌC TỰ SỬA SAI
        self.ai_tab3_advice_frame = QFrame()
        self.ai_tab3_advice_frame.setStyleSheet(
            "QFrame { background-color: #271a05; border: 2px solid #fbbf24; border-radius: 8px; padding: 5px 8px; }"
        )
        adv_vbox = QVBoxLayout(self.ai_tab3_advice_frame)
        adv_vbox.setContentsMargins(6, 4, 6, 4)
        self.lbl_ai_tab3_suggestions = QLabel("")
        self.lbl_ai_tab3_suggestions.setWordWrap(True)
        self._lock_dynamic_label(self.lbl_ai_tab3_suggestions)
        self.lbl_ai_tab3_suggestions.setStyleSheet("color: #f8fafc; font-size: 12px; border: none;")
        adv_vbox.addWidget(self.lbl_ai_tab3_suggestions)
        ai_layout.addWidget(self.ai_tab3_advice_frame)

        self.txt_ai_rules = QTextEdit()
        self.txt_ai_rules.setReadOnly(True)
        ai_layout.addWidget(self.txt_ai_rules, 1)

        layout.addWidget(ai_box, 6)

        # Cột Phải: Bảng Tự Động Nhận Diện Quỹ Prop Firm / Sàn MT5 & Cấu Hình Quản Lý Vốn (Có Cuộn Mượt)
        right_scroll = QScrollArea()
        right_scroll.setWidgetResizable(True)
        right_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        right_scroll.setFrameShape(QFrame.NoFrame)
        right_container = QWidget()
        right_vbox = QVBoxLayout(right_container)
        right_vbox.setContentsMargins(0, 0, 4, 0)
        right_vbox.setSpacing(8)

        # 1. Hộp CHẾ ĐỘ TRADE QUỸ (PROP FIRM) & TỰ ĐỘNG NHẬN DIỆN QUỸ / SÀN MT5
        self.prop_box = QGroupBox("🏛️ TRADE QUỸ (PROP FIRM) & TỰ NHẬN DIỆN QUỸ / SÀN MT5")
        prop_box = self.prop_box
        prop_box.setStyleSheet(
            "QGroupBox { border: 2px solid #0284c7; border-radius: 8px; margin-top: 8px; padding-top: 12px; "
            "font-weight: bold; color: #7dd3fc; background-color: #0c192c; }"
            "QGroupBox::title { subcontrol-origin: margin; left: 12px; padding: 0 6px; }"
        )
        p_vbox = QVBoxLayout(prop_box)
        p_vbox.setSpacing(6)

        det_row = QHBoxLayout()
        self.lbl_detected_broker = QLabel("🔍 Nhận diện MT5: Đang chờ kết nối MT5...")
        self.lbl_detected_broker.setWordWrap(True)
        self._lock_dynamic_label(self.lbl_detected_broker)
        self.lbl_detected_broker.setStyleSheet(
            "background-color: #0f172a; color: #fde047; border: 1px solid #38bdf8; "
            "border-radius: 5px; padding: 4px 8px; font-size: 11.5px; font-weight: bold;"
        )
        btn_redetect_prop = QPushButton("🔍 Nhận Diện MT5")
        btn_redetect_prop.setToolTip("Đọc lại Server / Company từ MT5 đang mở để tự động nhận diện Quỹ hoặc Sàn và áp dụng luật!")
        btn_redetect_prop.setStyleSheet("background-color: #0284c7; padding: 5px 10px; font-size: 11.5px;")
        btn_redetect_prop.clicked.connect(self.on_redetect_mt5_prop_clicked)
        det_row.addWidget(self.lbl_detected_broker, 1)
        det_row.addWidget(btn_redetect_prop)
        p_vbox.addLayout(det_row)

        self.cb_prop_profile = QComboBox()
        for pk, pinfo in PROP_FIRM_PROFILES.items():
            self.cb_prop_profile.addItem(pinfo["label"], pk)
        self._configure_flexible_combo(self.cb_prop_profile, min_chars=12, popup_min_w=540)
        self.cb_prop_profile.currentIndexChanged.connect(self.on_prop_profile_combo_changed)
        p_vbox.addWidget(self.cb_prop_profile)

        self.chk_is_prop_firm = QCheckBox("🛡️ Bật Cầu Chì Luật Quỹ (Daily/Max DD, Tin Đỏ, Min-Hold)")
        self.chk_is_prop_firm.setMinimumWidth(0)
        self.chk_is_prop_firm.setStyleSheet("font-weight: bold; color: #4ade80; font-size: 11.5px;")
        self.chk_is_prop_firm.stateChanged.connect(self._on_manual_prop_field_tweaked)
        p_vbox.addWidget(self.chk_is_prop_firm)

        p_grid = QGridLayout()
        p_grid.setHorizontalSpacing(8)
        p_grid.setVerticalSpacing(6)

        self.inp_prop_base_cap = QDoubleSpinBox()
        self.inp_prop_base_cap.setRange(100.0, 2000000.0)
        self.inp_prop_base_cap.setDecimals(0)
        self.inp_prop_base_cap.setSingleStep(1000.0)
        self.inp_prop_base_cap.setPrefix("$ ")
        self.inp_prop_base_cap.valueChanged.connect(self._on_manual_prop_field_tweaked)

        self.cb_prop_dd_type = QComboBox()
        self.cb_prop_dd_type.addItem("📌 Static DD (Từ vốn gốc Quỹ)", "STATIC")
        self.cb_prop_dd_type.addItem("📈 Trailing DD (Trượt theo đỉnh Equity)", "TRAILING")
        self.cb_prop_dd_type.currentIndexChanged.connect(self._on_manual_prop_field_tweaked)

        self.inp_prop_firm_daily = QDoubleSpinBox()
        self.inp_prop_firm_daily.setRange(1.0, 100.0)
        self.inp_prop_firm_daily.setDecimals(1)
        self.inp_prop_firm_daily.setSingleStep(0.5)
        self.inp_prop_firm_daily.setSuffix(" %")
        self.inp_prop_firm_daily.valueChanged.connect(self._on_manual_prop_field_tweaked)

        self.inp_daily_dd = QDoubleSpinBox()
        self.inp_daily_dd.setRange(0.5, 50.0)
        self.inp_daily_dd.setDecimals(1)
        self.inp_daily_dd.setSingleStep(0.2)
        self.inp_daily_dd.setSuffix(" %")
        self.inp_daily_dd.valueChanged.connect(self._on_manual_prop_field_tweaked)

        self.inp_prop_firm_total = QDoubleSpinBox()
        self.inp_prop_firm_total.setRange(2.0, 100.0)
        self.inp_prop_firm_total.setDecimals(1)
        self.inp_prop_firm_total.setSingleStep(0.5)
        self.inp_prop_firm_total.setSuffix(" %")
        self.inp_prop_firm_total.valueChanged.connect(self._on_manual_prop_field_tweaked)

        self.inp_total_dd = QDoubleSpinBox()
        self.inp_total_dd.setRange(1.0, 60.0)
        self.inp_total_dd.setDecimals(1)
        self.inp_total_dd.setSingleStep(0.5)
        self.inp_total_dd.setSuffix(" %")
        self.inp_total_dd.valueChanged.connect(self._on_manual_prop_field_tweaked)

        self.inp_prop_target = QDoubleSpinBox()
        self.inp_prop_target.setRange(0.0, 100.0)
        self.inp_prop_target.setDecimals(1)
        self.inp_prop_target.setSingleStep(0.5)
        self.inp_prop_target.setSuffix(" %")
        self.inp_prop_target.setToolTip("Đặt = 0% nếu là tài khoản Live Funded không còn giới hạn Target")
        self.inp_prop_target.valueChanged.connect(self._on_manual_prop_field_tweaked)

        self.inp_prop_max_open_risk = QDoubleSpinBox()
        self.inp_prop_max_open_risk.setRange(0.3, 15.0)
        self.inp_prop_max_open_risk.setDecimals(1)
        self.inp_prop_max_open_risk.setSingleStep(0.2)
        self.inp_prop_max_open_risk.setSuffix(" %")
        self.inp_prop_max_open_risk.valueChanged.connect(self._on_manual_prop_field_tweaked)

        self.inp_prop_consistency = QDoubleSpinBox()
        self.inp_prop_consistency.setRange(0.0, 50.0)
        self.inp_prop_consistency.setDecimals(1)
        self.inp_prop_consistency.setSingleStep(0.5)
        self.inp_prop_consistency.setSuffix(" %")
        self.inp_prop_consistency.setToolTip("Trần lợi nhuận tối đa 1 ngày theo luật Consistency (Đặt = 0% nếu Quỹ không yêu cầu)")
        self.inp_prop_consistency.valueChanged.connect(self._on_manual_prop_field_tweaked)

        self.inp_news_mins = QSpinBox()
        self.inp_news_mins.setRange(1, 120)
        self.inp_news_mins.setSuffix(" phút")
        self.inp_news_mins.valueChanged.connect(self._on_manual_prop_field_tweaked)

        self.inp_prop_min_hold = QSpinBox()
        self.inp_prop_min_hold.setRange(0, 600)
        self.inp_prop_min_hold.setSingleStep(15)
        self.inp_prop_min_hold.setSuffix(" giây")
        self.inp_prop_min_hold.setToolTip("Chống vi phạm luật cấm đóng lệnh lướt sóng dưới 60s–140s của một số Quỹ")
        self.inp_prop_min_hold.valueChanged.connect(self._on_manual_prop_field_tweaked)

        p_grid.addWidget(QLabel("Vốn Gói Quỹ:"), 0, 0)
        p_grid.addWidget(self.inp_prop_base_cap, 0, 1)
        p_grid.addWidget(QLabel("Kiểu Max DD:"), 0, 2)
        p_grid.addWidget(self.cb_prop_dd_type, 0, 3)

        p_grid.addWidget(QLabel("Trần Ngày Quỹ:"), 1, 0)
        p_grid.addWidget(self.inp_prop_firm_daily, 1, 1)
        p_grid.addWidget(QLabel("Phanh Ngày Bot:"), 1, 2)
        p_grid.addWidget(self.inp_daily_dd, 1, 3)

        p_grid.addWidget(QLabel("Trần Tổng Quỹ:"), 2, 0)
        p_grid.addWidget(self.inp_prop_firm_total, 2, 1)
        p_grid.addWidget(QLabel("Phanh Tổng Bot:"), 2, 2)
        p_grid.addWidget(self.inp_total_dd, 2, 3)

        p_grid.addWidget(QLabel("Target Pass:"), 3, 0)
        p_grid.addWidget(self.inp_prop_target, 3, 1)
        p_grid.addWidget(QLabel("Tổng Risk Mở:"), 3, 2)
        p_grid.addWidget(self.inp_prop_max_open_risk, 3, 3)

        p_grid.addWidget(QLabel("Trần Lãi Ngày:"), 4, 0)
        p_grid.addWidget(self.inp_prop_consistency, 4, 1)
        p_grid.addWidget(QLabel("Khóa Tin Đỏ ±:"), 4, 2)
        p_grid.addWidget(self.inp_news_mins, 4, 3)

        p_grid.addWidget(QLabel("Giữ Tối Thiểu:"), 5, 0)
        p_grid.addWidget(self.inp_prop_min_hold, 5, 1)

        self.chk_prop_lock_target = QCheckBox("🏆 Tự đóng & khóa khi đạt Target")
        self.chk_prop_lock_target.stateChanged.connect(self._on_manual_prop_field_tweaked)
        p_grid.addWidget(self.chk_prop_lock_target, 5, 2, 1, 2)
        p_vbox.addLayout(p_grid)

        self.chk_prop_no_weekend = QCheckBox("🕒 Đóng lệnh tối Thứ 6 (Không giữ qua Cuối Tuần)")
        self.chk_prop_no_weekend.setMinimumWidth(0)
        self.chk_prop_no_weekend.stateChanged.connect(self._on_manual_prop_field_tweaked)
        p_vbox.addWidget(self.chk_prop_no_weekend)

        right_vbox.addWidget(prop_box)

        # 2. Hộp CẤU HÌNH QUẢN LÝ VỐN, MỨC KHÓA BE / TRAILING GỒNG TP & TÀI KHOẢN MT5
        cfg_box = QGroupBox("⚙️ QUẢN LÝ VỐN, BE / TRAILING & TÀI KHOẢN MT5")
        c_vbox = QVBoxLayout(cfg_box)
        form = QFormLayout()
        form.setSpacing(7)

        self.inp_symbols = QLineEdit()
        self.inp_init_cap = QDoubleSpinBox()
        self.inp_init_cap.setRange(10.0, 1000000.0)
        self.inp_init_cap.setDecimals(2)

        self.inp_risk_pct = QDoubleSpinBox()
        self.inp_risk_pct.setRange(0.1, 15.0)
        self.inp_risk_pct.setDecimals(2)
        self.inp_risk_pct.setSingleStep(0.1)
        self.inp_risk_pct.setSuffix(" %")

        self.inp_rr_ratio = QDoubleSpinBox()
        self.inp_rr_ratio.setRange(1.0, 10.0)
        self.inp_rr_ratio.setSingleStep(0.1)

        self.inp_max_trades = QSpinBox()
        self.inp_max_trades.setRange(1, 10)

        self.inp_min_score = QSpinBox()
        self.inp_min_score.setRange(45, 95)
        self.inp_min_score.setSuffix(" / 100")

        self.inp_max_spread = QDoubleSpinBox()
        self.inp_max_spread.setRange(0.5, 10.0)
        self.inp_max_spread.setSingleStep(0.2)
        self.inp_max_spread.setSuffix(" pips")

        be_tr_row = QHBoxLayout()
        self.chk_breakeven = QCheckBox("Khóa BE tại:")
        self.inp_be_trig_r = QDoubleSpinBox()
        self.inp_be_trig_r.setRange(0.35, 5.0)
        self.inp_be_trig_r.setDecimals(2)
        self.inp_be_trig_r.setSingleStep(0.05)
        self.inp_be_trig_r.setSuffix(" R")
        self.inp_be_trig_r.setToolTip("Ngưỡng kéo SL về Hòa Vốn (+0.90R chuẩn Quỹ giữ DD thấp | +1.05R chuẩn Cá Nhân gồng trọn TP)")
        self.chk_trailing = QCheckBox("Trailing tại:")
        self.inp_trail_trig_r = QDoubleSpinBox()
        self.inp_trail_trig_r.setRange(0.60, 8.0)
        self.inp_trail_trig_r.setDecimals(2)
        self.inp_trail_trig_r.setSingleStep(0.05)
        self.inp_trail_trig_r.setSuffix(" R")
        self.inp_trail_trig_r.setToolTip("Ngưỡng bắt đầu trượt SL gồng lời (+1.35R chuẩn Quỹ | +1.50R–1.60R ưu tiên cán trọn Full TP)")
        be_tr_row.addWidget(self.chk_breakeven)
        be_tr_row.addWidget(self.inp_be_trig_r)
        be_tr_row.addSpacing(6)
        be_tr_row.addWidget(self.chk_trailing)
        be_tr_row.addWidget(self.inp_trail_trig_r)

        self.chk_session = QCheckBox("Bộ lọc phiên thanh khoản Á - Âu - Mỹ (08h - 05h VN)")
        self.chk_session.setMinimumWidth(0)
        self.chk_news_filter = QCheckBox("📰 Bật Lá chắn Tin Đỏ 3 Tầng (Khóa lệnh & kéo BE trước tin)")
        self.chk_news_filter.setMinimumWidth(0)
        self.chk_news_filter.setStyleSheet("font-weight: bold; color: #fbbf24;")

        self.inp_mt5_login = QLineEdit()
        self.inp_mt5_login.setPlaceholderText("Để trống nếu tự nhận MT5 đang mở")
        self.inp_mt5_pass = QLineEdit()
        self.inp_mt5_pass.setEchoMode(QLineEdit.Password)
        self.inp_mt5_pass.setPlaceholderText("Để trống nếu đã đăng nhập trên MT5")
        self.inp_mt5_server = QLineEdit()
        self.inp_mt5_server.setPlaceholderText("VD: FTMO-Server / FivePercentOnline-Real / Exness-MT5Real")

        form.addRow("Danh mục cặp tiền:", self.inp_symbols)
        form.addRow("Vốn hiện tại ($):", self.inp_init_cap)
        form.addRow("Rủi ro / lệnh (%):", self.inp_risk_pct)
        form.addRow("Tỷ lệ Risk:Reward (1:R):", self.inp_rr_ratio)
        form.addRow("Số lệnh mở tối đa:", self.inp_max_trades)
        form.addRow("Điểm Hội Tụ tối thiểu:", self.inp_min_score)
        form.addRow("Giới hạn Spread tối đa:", self.inp_max_spread)
        form.addRow("Quản lý BE & Trailing:", be_tr_row)
        form.addRow(self.chk_session)
        form.addRow(self.chk_news_filter)
        form.addRow("MT5 Login (Tùy chọn):", self.inp_mt5_login)
        form.addRow("MT5 Password (Tùy chọn):", self.inp_mt5_pass)
        form.addRow("MT5 Server (Tùy chọn):", self.inp_mt5_server)

        c_vbox.addLayout(form)

        btn_save = QPushButton("💾 LƯU CẤU HÌNH, ÁP DỤNG LUẬT QUỸ & CẬP NHẬT BACKTEST / LIVE")
        btn_save.setStyleSheet("background-color: #2563eb; padding: 10px; font-size: 12.5px; font-weight: bold;")
        btn_save.clicked.connect(self.save_ui_to_config)
        c_vbox.addWidget(btn_save)

        right_vbox.addWidget(cfg_box)
        right_vbox.addStretch()
        right_scroll.setWidget(right_container)
        layout.addWidget(right_scroll, 5)

        self.tabs.addTab(tab, "🧠 3. Trung Tâm AI 18D & Cấu Hình Quỹ / Sàn")

    def _build_tab_account_and_plans(self):
        self.account_plans_panel = InAppAccountAndPlansPanel(self.auth_manager, parent=self)
        self.account_plans_panel.auth_changed_signal.connect(self._on_in_app_auth_changed)
        self.account_plans_panel.request_ping_signal.connect(self._trigger_server_ping)
        self.account_plans_panel.schedule_changed_signal.connect(self._on_ping_schedule_seconds_updated)
        self.tabs.addTab(
            self.account_plans_panel,
            "🔐 4. Đăng Nhập • 7 Ngày Dùng Thử • Gia Hạn Gói",
        )

    def _maybe_launch_first_time_onboarding_tour(self):
        """Tự động hiển thị Spotlight & Tooltip giới thiệu các phần quan trọng + tính năng AI ở lần đầu mở App sau khi cài đặt."""
        if not self.isVisible():
            return
        if should_auto_show_onboarding():
            self.start_interactive_onboarding_tour(force=False)

    def start_interactive_onboarding_tour(self, force: bool = True):
        """Khởi chạy Tour Spotlight khoanh sáng 7 khu vực cốt lõi & làm nổi bật hệ thống Trí Tuệ Nhân Tạo AI 18D."""
        if getattr(self, "_onboarding_overlay", None) is not None:
            try:
                self._onboarding_overlay.close()
            except Exception:
                pass
            self._onboarding_overlay = None

        origin_tab = self.tabs.currentIndex() if hasattr(self, "tabs") else 0

        tour_steps = [
            {
                "tab_index": 3,
                "is_ai": False,
                "badge": "🔐 BƯỚC KHỞI ĐẦU QUAN TRỌNG",
                "title": "1. Đăng Nhập 1-Click • Nhận 7 Ngày Dùng Thử & Link Affiliate 15%",
                "body_html": (
                    "• <b>Kích hoạt siêu tốc:</b> Chỉ cần nhập <b>Email + Mật khẩu</b> tại khung này — nếu chưa có tài khoản, Web Server tự động tạo mới & tặng ngay <b>7 Ngày Dùng Thử miễn phí</b>!<br>"
                    "• <b>Đồng bộ trực tuyến:</b> Phần mềm tự Ping chữ ký số <b>Ed25519</b> kiểm tra hạn dùng hàng giờ/hàng ngày.<br>"
                    "• <b>Hoa hồng 15% gia hạn Tool:</b> Sau khi đăng nhập, bạn có sẵn <b>Link mời Affiliate riêng</b> — ai đăng ký qua link & mua gói sẽ tự động cộng ngay <b>+15% hoa hồng</b> để bạn bấm đổi thêm ngày sử dụng Tool miễn phí!"
                ),
                "target_getter": lambda: [getattr(self.account_plans_panel, "left_box", self.account_plans_panel)],
            },
            {
                "tab_index": None,
                "is_ai": True,
                "badge": "🧠 DẢI ĐIỀU HÀNH AI TOÀN CỤC",
                "title": "2. Thanh Trí Tuệ Nhân Tạo AI Quant 18D Luôn Túc Trực 24/7",
                "body_html": (
                    "• Đây là <b>Trung tâm chỉ huy AI xuyên suốt mọi màn hình</b> (kết hợp <b>LightGBM 280 Cây Quyết Định</b> + <b>Mạng Nơ-ron PyTorch Self-Attention</b>).<br>"
                    "• Ô <b style='color:#fde047;'>💡 GỢI Ý AI</b> liên tục theo dõi hiệu suất và phát sáng báo hiệu ngay khi phát hiện cấu hình tốt hơn.<br>"
                    "• Bấm <b style='color:#4ade80;'>[🤖 AI Tự Chọn Khung & PP]</b> bất cứ lúc nào để AI tự tìm chiến thuật tối ưu nhất cho bạn!"
                ),
                "target_getter": lambda: [self.ai_global_strip],
            },
            {
                "tab_index": 0,
                "is_ai": True,
                "badge": "🤖 TÍNH NĂNG AI ĐỘT PHÁ #1",
                "title": "3. AI Tự Đua Top 7 Chiến Thuật × Đa Khung Nến & Chặn Bẫy Chỉ Số",
                "body_html": (
                    "• <b>Chưa biết chọn Khung nến hay Phương pháp nào?</b> Hãy bấm nút viền vàng <b style='color:#fde047;'>[🤖 AI Tự Chọn Phương Pháp & Khung Nến Tối Ưu]</b>: AI sẽ tự động đua Top chéo <b>7 Chiến thuật × Đa khung (M5/M15/H1)</b> và loại bỏ mọi phương án âm tiền.<br>"
                    "• Nút tím <b style='color:#e879f9;'>[🧠 Huấn Luyện Sâu AI 18D]</b> dạy AI học sâu dữ liệu tới 10 năm.<br>"
                    "• Luôn tích bật <b style='color:#fde047;'>[🧠 Bật AI Chặn Bẫy]</b> để AI lọc bỏ tín hiệu giả trước khi vào lệnh!"
                ),
                "target_getter": lambda: [
                    self.btn_multi_horizon,
                    self.btn_synthesize,
                    self.btn_run_single,
                    self.chk_use_ai,
                ],
            },
            {
                "tab_index": 0,
                "is_ai": True,
                "badge": "💡 CỐ VẤN AI & CỨU VỐN",
                "title": "4. Hộp Cố Vấn AI Gợi Ý Tối Ưu & Thống Kê AI Chặn Bẫy Cứu Vốn",
                "body_html": (
                    "• Thẻ viền tím <b style='color:#e879f9;'>🧠✨ TÍNH NĂNG AI CHẶN BẪY & CỨU VỐN</b> đo lường chính xác bao nhiêu cú quét Stop-Loss giả đã bị AI chặn lại (+R vốn cứu được).<br>"
                    "• Khung <b style='color:#fde047;'>🤖 GỢI Ý TỪ AI • CỐ VẤN TỐI ƯU</b> tự động giải phẫu mã gánh lãi, khung giờ vàng và cho phép bấm <b>1 chạm [✨ ÁP DỤNG GỢI Ý AI SANG LIVE]</b>!"
                ),
                "target_getter": lambda: [self.kpi_ai_card, self.rec_frame],
            },
            {
                "tab_index": 1,
                "is_ai": True,
                "badge": "📡 AI THỰC CHIẾN LIVE MT5",
                "title": "5. Cố Vấn AI Trực Tiếp & Bảng Radar Chấm Điểm AI Win %",
                "body_html": (
                    "• Khi chạy thực chiến trên MT5, <b style='color:#fde047;'>🤖 CỐ VẤN AI LIVE</b> và bảng <b>Radar 11 cột</b> chấm điểm xác suất thắng <b style='color:#4ade80;'>🧠 AI Win %</b> cho từng cặp tiền mỗi 5 giây.<br>"
                    "• Cột cuối cùng giải thích minh bạch bằng tiếng Việt <b>lý do vì sao AI quyết định Vào lệnh, Đứng chờ hay Chặn bẫy</b>, đồng thời tự động dời SL Hòa vốn (BE) + Trailing Stop gồng lãi!"
                ),
                "target_getter": lambda: [self.live_ai_advisor_frame, self.scanner_group],
            },
            {
                "tab_index": 2,
                "is_ai": True,
                "badge": "👑 BỘ NÃO AI 18D & TRADE QUỸ",
                "title": "6. Trung Tâm Ký Ức Tự Học AI 18D & Tự Động Nhận Diện Quỹ Prop Firm",
                "body_html": (
                    "• <b>Cột Trái (Viền tím vàng):</b> Hiển thị 4 công nghệ cốt lõi của AI, bảng <b>Trọng số 18 chiều chỉ báo</b> và <b>Ký ức tự sửa sai</b> sau mỗi lệnh.<br>"
                    "• <b>Cột Phải (Trade Quỹ Prop Firm):</b> Tự động nhận diện <b>FTMO, The5ers, FundedNext, Exness...</b> ngay khi kết nối MT5 để áp cầu chì chống vi phạm Daily/Max Drawdown & tránh Tin Đỏ 3 tầng!"
                ),
                "target_getter": lambda: [self.tab3_ai_box],
            },
            {
                "tab_index": -1,
                "is_ai": False,
                "badge": "🚀 SẴN SÀNG VẬN HÀNH AN TOÀN",
                "title": "7. Thanh Điều Khiển 3 Chạm: Kết Nối MT5 ➔ Bật Auto ➔ Đóng Khẩn",
                "body_html": (
                    "• <b>Bước 1:</b> Bấm <b style='color:#38bdf8;'>[🔌 Kết Nối MT5]</b> để liên kết tài khoản MetaTrader 5 đang mở.<br>"
                    "• <b>Bước 2:</b> Bấm <b style='color:#4ade80;'>[▶️ BẬT AUTO TRADE]</b> để AI tự động săn lệnh & quản lý vốn lãi kép.<br>"
                    "• <b>Bước 3:</b> Nút đỏ <b style='color:#f87171;'>[🛑 Đóng Khẩn]</b> giúp đóng sạch mọi lệnh trong 1 tích tắc khi cần.<br>"
                    "💡 <i>Mẹo: Bấm nút <b style='color:#fde047;'>[✨ Hướng Dẫn AI]</b> trên thanh AI bất cứ lúc nào nếu bạn muốn xem lại hướng dẫn này!</i>"
                ),
                "target_getter": lambda: [self.btn_connect, self.btn_auto, self.btn_panic],
            },
        ]

        self._onboarding_overlay = OnboardingTourOverlay(
            main_window=self,
            steps=tour_steps,
            initial_tab_index=origin_tab,
        )

    # -------------------------------------------------------------------------
    # CÁC HÀM TIỆN ÍCH & ĐỒNG BỘ ZERO-JUMP UI (KHÔNG NHẢY VIEW)
    # -------------------------------------------------------------------------
    def _sync_auto_trade_button_ui(self):
        mat = self.auth_manager.get_feature_access_matrix()
        if not mat.get("active_valid"):
            lbl = "🔒 BẬT AUTO (Đăng Nhập)" if mat["state"] == "GUEST" else "⛔ ĐÃ HẾT HẠN (Gia Hạn)"
            self.btn_auto.setText(lbl)
            self.btn_auto.setStyleSheet("background-color: #475569; color: #fde047; border: 1px solid #f59e0b; padding: 5px 8px;")
            return
        if self.auto_trading_enabled:
            self.btn_auto.setText("⏸️ AUTO ĐANG CHẠY (Dừng)")
            self.btn_auto.setStyleSheet("background-color: #d97706; padding: 5px 10px;")
        else:
            tag_trial = " (Demo 0.01L)" if mat["state"] == "TRIAL_7D" else ""
            self.btn_auto.setText(f"▶️ BẬT AUTO TRADE{tag_trial}")
            self.btn_auto.setStyleSheet("background-color: #0d9488; padding: 5px 10px;")

    def _get_effective_min_score(self) -> int:
        sens = str(getattr(self.config, "sensitivity_mode", "BALANCED_SNIPER")).upper()
        if sens == "ACTIVE_WAVE":
            return max(70, int(self.config.min_confluence_score) - 3)
        if sens == "BALANCED_SNIPER":
            return max(72, int(self.config.min_confluence_score) - 2)
        return int(self.config.min_confluence_score)

    def _apply_timeframe_sync(self, tf_code: str, save_cfg: bool = True):
        """Đồng bộ Khung Nến đã chọn (bởi AI hoặc người dùng) sang cả Tab Backtest lẫn Tab Chạy Live MT5."""
        tf_u = str(tf_code or "AUTO").upper().strip()
        if tf_u not in BACKTEST_TIMEFRAMES:
            tf_u = "AUTO"
        self.current_backtest_tf = tf_u
        self.config.backtest_tf_mode = tf_u
        if tf_u in ("M1", "M5", "M15", "H1"):
            self.config.entry_timeframe = tf_u
            self.config.trend_timeframe = "M15" if tf_u == "M1" else ("H4" if tf_u == "H1" else "H1")
        if hasattr(self, "cb_bt_tf"):
            self._set_combo_by_data(self.cb_bt_tf, tf_u)
        if hasattr(self, "cb_live_tf"):
            self._set_combo_by_data(self.cb_live_tf, tf_u)
        if save_cfg:
            self.config.save()

    def on_live_method_combo_changed(self):
        if not hasattr(self, "cb_live_method"):
            return
        m_key = self.cb_live_method.currentData()
        if not m_key or m_key == self.config.strategy_method:
            return
        self.config.strategy_method = str(m_key)
        self.config.save()
        if hasattr(self, "cb_bt_method"):
            self._set_combo_by_data(self.cb_bt_method, m_key)
        self._update_strategy_badge()
        m_label = STRATEGY_METHODS.get(m_key, m_key)
        self.append_log(f"🎯 [CHẠY LIVE] Đã chuyển Phương Pháp Giao Dịch Trực Tiếp sang: {m_label}")
        self.on_timer_tick()

    def on_live_tf_combo_changed(self):
        if not hasattr(self, "cb_live_tf"):
            return
        tf_code = str(self.cb_live_tf.currentData() or "AUTO").upper()
        if tf_code == self.current_backtest_tf:
            return
        self._apply_timeframe_sync(tf_code, save_cfg=True)
        self._update_strategy_badge()
        self.append_log(f"⏱️ [CHẠY LIVE] Đã đồng bộ Khung Nến vào lệnh sang: {tf_code}")
        self.on_timer_tick()
        self._schedule_incremental_single_backtest()

    def on_click_sync_live_candles_only(self):
        if self.engine.connected:
            self.engine._resolve_symbols()
        self.engine.ai_engine.reload_if_disk_changed()
        self.on_timer_tick(force_full_report=True)
        self.append_log("🔄 Đã đồng bộ dữ liệu nến Live & quét lại Radar trực tiếp!")

    def on_sensitivity_mode_changed(self):
        s_key = self.cb_sensitivity.currentData()
        if not s_key:
            return
        self.config.sensitivity_mode = str(s_key)
        self.config.save()
        s_label = SENSITIVITY_MODES.get(s_key, s_key)
        self.append_log(f"🎯 Đã chuyển Độ Nhạy Tín Hiệu Live sang: {s_label}")
        self.on_timer_tick()

    def _try_auto_connect_on_startup(self):
        ok, _ = self.engine.connect(silent_fail=True, allow_launch_terminal=False)
        if ok:
            self._auto_sync_capital_if_needed()
            self.lbl_conn_status.setText("🟢 ĐÃ KẾT NỐI EXNESS MT5")
            self.lbl_conn_status.setStyleSheet("font-size: 13px; font-weight: bold; color: #4ade80; border: none;")
            self.btn_connect.setText("🔌 Ngắt Kết Nối")
            self.auto_trading_enabled = bool(getattr(self.config, "auto_trade_enabled", False))
            self._sync_auto_trade_button_ui()
            if self.auto_trading_enabled:
                self.append_log("🚀 Khôi phục trạng thái: ĐANG BẬT AUTO TRADE LÃI KÉP TRÊN EXNESS MT5!")
            else:
                self.append_log(
                    "⏸️ Đã kết nối MT5 thành công — Đang ở chế độ QUÉT RADAR. "
                    "Hãy bấm nút [▶️ BẬT AUTO TRADE (LÃI KÉP)] ở góc trên phải khi bạn sẵn sàng cho phép tool tự vào lệnh!"
                )
            self.on_timer_tick()
            self.scan_timer.start(max(2, self.config.scan_interval_sec) * 1000)
            self.update_live_heartbeat_banner()
            self._schedule_incremental_single_backtest(force_run=True, custom_reason="Khởi tạo chỉ số chuẩn ban đầu")
        else:
            self.tabs.setCurrentIndex(0)
            self.append_log(
                "ℹ️ Chưa thấy MetaTrader 5 mở sẵn ➔ Đang tự động chờ MT5 mở để tự kết nối & khôi phục Auto Trade..."
            )
            self.on_timer_tick()
            offline_sec = max(8, self.config.scan_interval_sec) if self._low_spec_mode else max(3, self.config.scan_interval_sec)
            self.scan_timer.start(offline_sec * 1000)
            self.update_live_heartbeat_banner()
            self._schedule_incremental_single_backtest(force_run=True, custom_reason="Khởi tạo chỉ số chuẩn ban đầu")

    def _auto_sync_capital_if_needed(self, force: bool = False):
        summary = self.engine.get_account_summary()
        if not summary:
            return
        self._last_summary_cache = dict(summary)
        bal = float(summary["balance"])
        if bal <= 0:
            return
        cur_u = str(summary.get("currency", "USD") or "USD").upper()
        if force:
            self.config.adapt_strategy_to_capital(bal, account_currency=cur_u)
            self.config.save()
            self.engine.account_or_capital_changed_flag = False
            self._load_config_to_ui()
            if hasattr(self, "_update_strategy_badge"):
                self._update_strategy_badge()
            return
        if getattr(self.engine, "account_or_capital_changed_flag", False):
            self.engine.account_or_capital_changed_flag = False
            self._load_config_to_ui()
            if hasattr(self, "_update_strategy_badge"):
                self._update_strategy_badge()

    @staticmethod
    def _set_stylesheet_if_changed(widget: QWidget, css: str):
        if widget is None:
            return
        if getattr(widget, "_cached_qss_str", None) == css:
            return
        widget._cached_qss_str = css
        widget.setStyleSheet(css)

    @staticmethod
    def _set_text_if_changed(widget: QLabel, text: str):
        if widget is None:
            return
        if getattr(widget, "_cached_txt_str", None) == text:
            return
        widget._cached_txt_str = text
        widget.setText(text)

    def append_log(self, text: str):
        if QThread.currentThread() != self.thread():
            self.engine_log_signal.emit(str(text))
            return
        self._append_log_ui_slot(str(text))

    def _append_log_ui_slot(self, text: str):
        if not hasattr(self, "txt_log"):
            return
        sb = self.txt_log.verticalScrollBar()
        was_at_bottom = sb.value() >= max(0, sb.maximum() - 18)
        prev_val = sb.value()

        cursor = self.txt_log.textCursor()
        cursor.movePosition(QTextCursor.End)
        if self.txt_log.document().characterCount() > 1:
            cursor.insertText("\n" + text)
        else:
            cursor.insertText(text)

        if was_at_bottom:
            sb.setValue(sb.maximum())
        else:
            sb.setValue(prev_val)

    def _set_text_preserve_scroll(self, widget: QTextEdit, text: str):
        if getattr(widget, "_cached_plain_text", None) == text:
            return
        widget._cached_plain_text = text
        sb = widget.verticalScrollBar()
        prev_val = sb.value()
        widget.setPlainText(text)
        sb.setValue(prev_val)

    def _set_combo_by_data(self, combo: QComboBox, value):
        combo.blockSignals(True)
        for i in range(combo.count()):
            if combo.itemData(i) == value:
                combo.setCurrentIndex(i)
                break
        combo.blockSignals(False)

    def _sync_symbol_checkboxes_from_config(self):
        if not hasattr(self, "symbol_checkboxes"):
            return
        canon_set = {normalize_canonical_symbol(s) for s in self.config.symbols}
        for s_code, chk in self.symbol_checkboxes.items():
            chk.blockSignals(True)
            chk.setChecked(s_code in canon_set)
            chk.blockSignals(False)

        if hasattr(self, "cb_market_preset"):
            self.cb_market_preset.blockSignals(True)
            matched_idx = self.cb_market_preset.count() - 1  # Mặc định: Tùy chỉnh thủ công
            for i in range(self.cb_market_preset.count() - 1):
                preset_list = self.cb_market_preset.itemData(i)
                if preset_list and set(preset_list) == canon_set:
                    matched_idx = i
                    break
            self.cb_market_preset.setCurrentIndex(matched_idx)
            self.cb_market_preset.blockSignals(False)

    def on_market_preset_selected(self):
        preset_list = self.cb_market_preset.currentData()
        if not preset_list:
            return
        for s_code, chk in self.symbol_checkboxes.items():
            chk.blockSignals(True)
            chk.setChecked(s_code in preset_list)
            chk.blockSignals(False)
        self._apply_symbols_list(list(preset_list))

    def on_apply_quick_symbols_clicked(self):
        chosen = [s_code for s_code, chk in self.symbol_checkboxes.items() if chk.isChecked()]
        # Giữ lại các mã mở rộng nhập tay ở Tab 3 (VD: EURJPY, USOIL) nếu không nằm trong thanh quick bar
        for raw_s in self.inp_symbols.text().split(","):
            c_s = normalize_canonical_symbol(raw_s.strip())
            if c_s and c_s not in self.symbol_checkboxes and c_s in INSTRUMENT_CATALOG and c_s not in chosen:
                chosen.append(c_s)
        if not chosen:
            QMessageBox.warning(self, "Danh mục trống", "Hãy tích chọn ít nhất 1 cặp tiền hoặc chỉ số để giao dịch!")
            self._sync_symbol_checkboxes_from_config()
            return
        self._apply_symbols_list(chosen)

    def _apply_symbols_list(self, new_symbols: list):
        cleaned = []
        for s in new_symbols:
            c = normalize_canonical_symbol(s)
            if c and c not in cleaned:
                cleaned.append(c)
        if not cleaned:
            return
        if cleaned == list(self.config.symbols):
            return
        self.config.symbols = cleaned
        self.config.save()
        self._load_config_to_ui()
        if self.engine.connected:
            self.engine._resolve_symbols()
        self.append_log(f"🌐 Đã cập nhật Danh mục giao dịch ({len(cleaned)} mã): {', '.join(cleaned)}")
        self.on_timer_tick()
        self._schedule_incremental_single_backtest()

    def _load_config_to_ui(self):
        self._loading_ui_guard = True
        try:
            self.inp_symbols.setText(", ".join(self.config.symbols))
            self._sync_symbol_checkboxes_from_config()

            for spin, val in (
                (self.inp_init_cap, self.config.initial_capital),
                (self.inp_bt_cap, self.config.initial_capital),
                (self.inp_risk_pct, self.config.risk_per_trade_pct),
                (self.inp_bt_risk, self.config.risk_per_trade_pct),
                (self.inp_rr_ratio, self.config.rr_ratio),
                (self.inp_bt_rr, self.config.rr_ratio),
                (self.inp_min_score, self.config.min_confluence_score),
                (self.inp_bt_min_score, self.config.min_confluence_score),
                (self.inp_daily_dd, self.config.max_daily_dd_pct),
                (self.inp_total_dd, self.config.max_total_dd_pct),
                (self.inp_prop_base_cap, getattr(self.config, "prop_base_capital", self.config.initial_capital) or self.config.initial_capital),
                (self.inp_prop_firm_daily, getattr(self.config, "prop_firm_daily_limit_pct", 5.0)),
                (self.inp_prop_firm_total, getattr(self.config, "prop_firm_total_limit_pct", 10.0)),
                (self.inp_prop_target, getattr(self.config, "prop_profit_target_pct", 8.0)),
                (self.inp_prop_max_open_risk, getattr(self.config, "prop_max_open_risk_pct", 1.5)),
                (self.inp_prop_consistency, getattr(self.config, "prop_consistency_max_day_pct", 0.0)),
                (self.inp_news_mins, int(getattr(self.config, "news_pause_before_mins", 25))),
                (self.inp_prop_min_hold, int(getattr(self.config, "prop_min_hold_sec", 0))),
                (self.inp_be_trig_r, float(getattr(self.config, "breakeven_trigger_r", 1.00))),
                (self.inp_trail_trig_r, float(getattr(self.config, "trailing_trigger_r", 1.45))),
            ):
                spin.blockSignals(True)
                spin.setValue(val)
                spin.blockSignals(False)

            self.inp_max_trades.setValue(self.config.max_open_trades)
            self.inp_max_spread.setValue(self.config.max_spread_pips)

            for chk_w, chk_v in (
                (self.chk_breakeven, self.config.use_breakeven),
                (self.chk_trailing, self.config.use_trailing_stop),
                (self.chk_session, self.config.use_session_filter),
                (self.chk_news_filter, getattr(self.config, "use_news_filter", True)),
                (self.chk_is_prop_firm, getattr(self.config, "is_prop_firm_account", False)),
                (self.chk_prop_lock_target, getattr(self.config, "prop_lock_on_target", True)),
                (self.chk_prop_no_weekend, getattr(self.config, "prop_no_weekend_hold", False)),
            ):
                chk_w.blockSignals(True)
                chk_w.setChecked(bool(chk_v))
                chk_w.blockSignals(False)

            self.inp_mt5_login.setText(str(self.config.mt5_login) if self.config.mt5_login > 0 else "")
            self.inp_mt5_pass.setText(self.config.mt5_password)
            self.inp_mt5_server.setText(self.config.mt5_server)

            self._set_combo_by_data(self.cb_prop_profile, getattr(self.config, "prop_firm_profile", "AUTO_DETECT"))
            self._set_combo_by_data(self.cb_prop_dd_type, getattr(self.config, "prop_dd_type", "STATIC"))
            self._set_combo_by_data(self.cb_bt_method, self.config.strategy_method)
            if hasattr(self, "cb_live_method"):
                self._set_combo_by_data(self.cb_live_method, self.config.strategy_method)
            self._set_combo_by_data(self.cb_bt_tf, self.current_backtest_tf)
            if hasattr(self, "cb_live_tf"):
                self._set_combo_by_data(self.cb_live_tf, self.current_backtest_tf)
            self._set_combo_by_data(self.cb_bt_horizon, self.current_backtest_days)
            if hasattr(self, "cb_sensitivity"):
                self._set_combo_by_data(
                    self.cb_sensitivity, getattr(self.config, "sensitivity_mode", "BALANCED_SNIPER")
                )
        finally:
            self._loading_ui_guard = False
        self._update_strategy_badge()
        self._refresh_live_prop_guard_banner()

    def _on_manual_prop_field_tweaked(self, *_args):
        """Khi người dùng chủ động sửa tay 1 thông số Luật Quỹ, tự chuyển chế độ sang PROP_CUSTOM để giữ nguyên cấu hình riêng."""
        if getattr(self, "_loading_ui_guard", False):
            return
        if hasattr(self, "cb_prop_profile") and self.cb_prop_profile.currentData() != "PROP_CUSTOM":
            self._set_combo_by_data(self.cb_prop_profile, "PROP_CUSTOM")

    def on_prop_profile_combo_changed(self):
        if getattr(self, "_loading_ui_guard", False):
            return
        p_key = str(self.cb_prop_profile.currentData() or "AUTO_DETECT")
        self.config.prop_firm_profile = p_key
        if p_key == "PROP_CUSTOM":
            return
        if p_key == "AUTO_DETECT" and hasattr(self, "engine") and self.engine.connected:
            det = self.engine.detect_and_apply_mt5_institution(force_reapply=True)
            self.current_backtest_tf = str(self.config.backtest_tf_mode)
            self._load_config_to_ui()
            self.append_log(f"🤖 Đã tự động nhận diện từ MT5 & áp dụng bộ luật: {det.get('display_title', '')}")
        else:
            res_p = self.config.apply_prop_firm_profile(p_key, live_balance=self.config.initial_capital)
            self.config.prop_firm_profile = p_key
            self.current_backtest_tf = str(self.config.backtest_tf_mode)
            self.config.save()
            self._load_config_to_ui()
            self.append_log(
                f"🏛️ Đã áp dụng hồ sơ [{PROP_FIRM_PROFILES.get(p_key, {}).get('short_name', p_key)}]: "
                f"Phanh Lỗ Ngày {self.config.max_daily_dd_pct}% | Phanh Tổng {self.config.max_total_dd_pct}% | "
                f"Risk {self.config.risk_per_trade_pct}% | BE +{self.config.breakeven_trigger_r}R | Trail +{self.config.trailing_trigger_r}R"
            )
        self.on_timer_tick()
        self._schedule_incremental_single_backtest(force_run=True, custom_reason=f"Áp dụng hồ sơ {p_key}")

    def on_redetect_mt5_prop_clicked(self):
        self.config.prop_firm_profile = "AUTO_DETECT"
        self._set_combo_by_data(self.cb_prop_profile, "AUTO_DETECT")
        if self.engine.connected:
            det = self.engine.detect_and_apply_mt5_institution(force_reapply=True)
            self.current_backtest_tf = str(self.config.backtest_tf_mode)
            self._load_config_to_ui()
            self.on_timer_tick()
            self._schedule_incremental_single_backtest(force_run=True, custom_reason=f"Nhận diện MT5: {det['short_name']}")
            QMessageBox.information(
                self,
                "Đã Tự Động Nhận Diện MT5",
                f"✅ Đã nhận diện thành công: {det['display_title']}\n"
                f"• Phân loại: {'🏛️ TÀI KHOẢN TRADE QUỸ (PROP FIRM)' if det['is_prop_firm'] else '🟢 SÀN CÁ NHÂN (LÃI KÉP TỰ DO)'}\n"
                f"• Phanh Lỗ Ngày Bot: {self.config.max_daily_dd_pct:.1f}% | Phanh Tổng Bot: {self.config.max_total_dd_pct:.1f}%\n"
                f"• Rủi ro/lệnh: {self.config.risk_per_trade_pct:.2f}% | Khóa Tin Đỏ: ±{self.config.news_pause_before_mins} phút",
            )
        else:
            ok, _ = self.engine.connect(silent_fail=True)
            if ok:
                self.on_redetect_mt5_prop_clicked()
                return
            srv_hint = self.inp_mt5_server.text().strip() or self.config.mt5_server
            det = detect_broker_or_prop_firm(server=srv_hint)
            self.config.apply_prop_firm_profile(det["profile_key"], live_balance=self.config.initial_capital, detected_title=det["display_title"])
            self.config.prop_firm_profile = "AUTO_DETECT"
            self.config.save()
            self._load_config_to_ui()
            QMessageBox.information(
                self,
                "Chưa Mở MT5 — Nhận Diện Theo Server Cấu Hình",
                f"Hiện chưa thấy MT5 mở trên máy.\nĐã nhận diện tạm theo tên Server ({srv_hint or 'Mặc định'}): {det['display_title']}.\n"
                "Ngay khi bạn mở MT5 (FTMO, The5ers, FundedNext, Exness, IC Markets...), tool sẽ tự động bắt sóng & áp luật chuẩn 100%!",
            )

    def _refresh_live_prop_guard_banner(self, summary: dict = None):
        det_name = str(getattr(self.config, "detected_broker_name", "Chưa kết nối MT5") or "Chưa kết nối MT5")
        is_prop = bool(getattr(self.config, "is_prop_firm_account", False))
        mode_tag = "🏛️ TRADE QUỸ PROP FIRM" if is_prop else "🟢 TÀI KHOẢN SÀN CÁ NHÂN"
        if hasattr(self, "lbl_detected_broker"):
            self.lbl_detected_broker.setText(f"🔍 MT5: {det_name}  •  [{mode_tag}]")

        if not hasattr(self, "lbl_live_prop_guard"):
            return

        if is_prop:
            pkg = float(getattr(self.config, "prop_base_capital", 0.0) or self.config.initial_capital)
            d_cur = float(summary.get("daily_dd_pct", 0.0)) if summary else 0.0
            t_cur = float(summary.get("overall_dd_pct", 0.0)) if summary else 0.0
            p_cur = float(summary.get("target_progress_pct", 0.0)) if summary else 0.0
            tgt_txt = (
                f"  |  🎯 Tiến Độ Pass Quỹ: {p_cur:+.2f}% / +{self.config.prop_profit_target_pct:.1f}%"
                if self.config.prop_profit_target_pct > 0
                else "  |  🏆 Tài khoản Live Funded (Không trần Target)"
            )
            wk_txt = " • Đóng T6" if self.config.prop_no_weekend_hold else ""
            hold_txt = f" • Giữ ≥{self.config.prop_min_hold_sec}s" if self.config.prop_min_hold_sec > 0 else ""
            self.lbl_live_prop_guard.setStyleSheet(
                "background-color: #082032; color: #fde047; border: 1.5px solid #0ea5e9; "
                "border-radius: 6px; padding: 5px 10px; font-size: 12px; font-weight: bold;"
            )
            self.lbl_live_prop_guard.setText(
                f"🏛️🛡️ BẢO VỆ TRADE QUỸ [{det_name} • Gói ${pkg:,.0f} • {self.config.prop_dd_type} DD]:  "
                f"Lỗ Ngày: {d_cur:.2f}% / Phanh {self.config.max_daily_dd_pct:.1f}% (Quỹ {self.config.prop_firm_daily_limit_pct:.1f}%)  |  "
                f"Lỗ Tổng: {t_cur:.2f}% / Phanh {self.config.max_total_dd_pct:.1f}% (Quỹ {self.config.prop_firm_total_limit_pct:.1f}%)"
                f"{tgt_txt}  |  📰 Tin Đỏ ±{self.config.news_pause_before_mins}p{wk_txt}{hold_txt}"
            )
        else:
            d_cur = float(summary.get("daily_dd_pct", 0.0)) if summary else 0.0
            self.lbl_live_prop_guard.setStyleSheet(
                "background-color: #071f18; color: #86efac; border: 1px solid #10b981; "
                "border-radius: 6px; padding: 4px 10px; font-size: 12px; font-weight: bold;"
            )
            self.lbl_live_prop_guard.setText(
                f"🟢 CHẾ ĐỘ SÀN CÁ NHÂN [{det_name}]: Lãi Kép Tự Do & Ưu Tiên Gồng Trọn TP "
                f"(BE +{self.config.breakeven_trigger_r:.2f}R • Trailing +{self.config.trailing_trigger_r:.2f}R)  |  "
                f"Cầu chì lỗ ngày: {d_cur:.2f}% / {self.config.max_daily_dd_pct:.1f}%  |  Bấm [🏛️ Trade Quỹ / Luật Sàn] trên cùng nếu muốn chuyển sang Luật Quỹ"
            )

    def _update_strategy_badge(self):
        method_short = STRATEGY_METHODS.get(self.config.strategy_method, self.config.strategy_method).split("(")[0].strip()
        gen = self.engine.ai_engine.state.get("generation", 1) if hasattr(self, "engine") else 1
        pres = self.config.get_real_account_prescription()
        news_summary = (
            self.engine.news_guard.get_upcoming_news_summary_text()
            if hasattr(self, "engine") and hasattr(self.engine, "news_guard")
            else "📰 Lịch Tin Tức: Đã bật bảo vệ 3 tầng"
        )
        tf_badge = (
            f"AUTO (Live {self.config.entry_timeframe})"
            if str(self.current_backtest_tf).upper() == "AUTO"
            else f"{self.current_backtest_tf} (Live)"
        )
        inst_badge = (
            f"🏛️ Quỹ: {self.config.detected_broker_name}"
            if getattr(self.config, "is_prop_firm_account", False)
            else f"💰 Vốn Real: ${self.config.initial_capital:,.0f} ({self.config.detected_broker_name})"
        )
        self.lbl_strategy_badge.setText(
            f"{inst_badge}  |  🎯 {method_short}  |  ⏱️ Khung: {tf_badge}  |  🧠 AI Gen #{gen}"
        )
        if hasattr(self, "lbl_real_prescription"):
            self.lbl_real_prescription.setText(
                f"{pres['tier_title']}  •  ⏱️ {pres['timeframe_rule']}  •  🛡️ {pres['lot_rule']}\n"
                f"🎯 {pres['sl_tp_rule']}  •  {news_summary}"
            )

    def _capture_bt_params(self) -> dict:
        use_ai = self.chk_use_ai.isChecked() if hasattr(self, "chk_use_ai") else True
        return {
            "symbols": tuple(self.config.symbols),
            "days": int(self.current_backtest_days),
            "tf_mode": str(self.current_backtest_tf),
            "strategy_method": str(self.config.strategy_method),
            "initial_capital": round(float(self.config.initial_capital), 2),
            "risk_pct": round(float(self.config.risk_per_trade_pct), 2),
            "rr_ratio": round(float(self.config.rr_ratio), 2),
            "min_confluence_score": int(self.config.min_confluence_score),
            "atr_sl_multiplier": round(float(self.config.atr_sl_multiplier), 2),
            "use_breakeven": bool(self.config.use_breakeven),
            "breakeven_trigger_r": round(float(self.config.breakeven_trigger_r), 2),
            "use_trailing_stop": bool(self.config.use_trailing_stop),
            "trailing_trigger_r": round(float(self.config.trailing_trigger_r), 2),
            "max_open_trades": int(self.config.max_open_trades),
            "use_ai": bool(use_ai),
        }

    def _describe_param_diff(self, old_p: dict, new_p: dict) -> list:
        if not old_p:
            return ["Khởi chạy lần đầu"]
        labels = {
            "symbols": ("Danh mục mã", lambda v: ",".join(v)),
            "days": ("Chu kỳ", lambda v: f"{v} ngày"),
            "tf_mode": ("Khung nến", lambda v: str(v)),
            "strategy_method": ("Phương pháp", lambda v: STRATEGY_METHODS.get(v, v).split("(")[0].strip()),
            "initial_capital": ("Vốn", lambda v: f"${v:,.0f}"),
            "risk_pct": ("Rủi ro/lệnh", lambda v: f"{v:.2f}%"),
            "rr_ratio": ("Tỷ lệ R:R", lambda v: f"1:{v:.1f}"),
            "min_confluence_score": ("Điểm lọc", lambda v: f"{v}đ"),
            "atr_sl_multiplier": ("Hệ số SL ATR", lambda v: f"{v:.2f}x"),
            "use_breakeven": ("Khóa BE", lambda v: "Bật" if v else "Tắt"),
            "breakeven_trigger_r": ("Mốc BE", lambda v: f"+{v:.2f}R"),
            "use_trailing_stop": ("Trailing", lambda v: "Bật" if v else "Tắt"),
            "trailing_trigger_r": ("Mốc Trailing", lambda v: f"+{v:.2f}R"),
            "max_open_trades": ("Số lệnh tối đa", lambda v: str(v)),
            "use_ai": ("Lọc AI", lambda v: "Bật" if v else "Tắt"),
        }
        diffs = []
        for k, (title, fmt) in labels.items():
            if old_p.get(k) != new_p.get(k):
                diffs.append(f"{title}: {fmt(old_p.get(k))} ➔ {fmt(new_p.get(k))}")
        return diffs

    def _schedule_incremental_single_backtest(self, force_run: bool = False, custom_reason: str = ""):
        """Gom chống lặp (Debounce 200ms): Thay đổi 1 chỉ số chỉ chạy lại ĐÚNG chỉ số đó và chạy ĐÚNG 1 LẦN duy nhất."""
        self._pending_force_bt = bool(getattr(self, "_pending_force_bt", False) or force_run)
        if custom_reason:
            self._pending_custom_bt_reason = custom_reason
        self._bt_debounce_timer.start(200)

    def _execute_debounced_single_backtest(self):
        force_run = bool(getattr(self, "_pending_force_bt", False))
        custom_reason = str(getattr(self, "_pending_custom_bt_reason", "") or "")
        self._pending_force_bt = False
        self._pending_custom_bt_reason = ""

        new_sig = self._capture_bt_params()
        diffs = self._describe_param_diff(self._last_bt_params, new_sig)
        if not force_run and not diffs:
            return  # Không có chỉ số nào thực sự đổi -> Tuyệt đối không chạy lặp lần 2!

        change_desc = custom_reason or (" | ".join(diffs) if diffs else "Backtest kiểm tra chỉ số")
        self._start_backtest_worker(
            mode="SINGLE",
            days=new_sig["days"],
            method_key=new_sig["strategy_method"],
            change_desc=change_desc,
            sig_snapshot=new_sig,
        )

    def _set_bt_buttons_enabled(self, enabled: bool):
        for btn_attr in ("btn_multi_horizon", "btn_synthesize", "btn_run_single"):
            b = getattr(self, btn_attr, None)
            if b is not None:
                b.setEnabled(enabled)

    def _start_backtest_worker(
        self,
        mode: str,
        days: int,
        method_key: str,
        change_desc: str = "",
        sig_snapshot: dict = None,
        auto_apply_best: bool = True,
        user_initiated: bool = False,
    ):
        mat = self.auth_manager.get_feature_access_matrix()
        if not mat["active_valid"]:
            if hasattr(self, "lbl_bt_progress"):
                self.lbl_bt_progress.setText(f"🔒 {mat['summary_vn']}")
            if user_initiated:
                self.tabs.setCurrentIndex(3)
                QMessageBox.information(
                    self,
                    "Yêu Cầu Đăng Nhập / Gia Hạn Gói Bản Quyền",
                    f"{mat['badge_text']}\n\n{mat['summary_vn']}",
                )
            return

        if mode in ("TOURNAMENT", "MULTI_HORIZON") and not mat["can_tournament_ai"]:
            self.tabs.setCurrentIndex(3)
            QMessageBox.information(
                self,
                "Tính Năng Độc Quyền Gói PRO VIP",
                f"👑 Tính năng [{'Đua Top 7 Chiến Thuật Đa Khung Tự Động' if mode == 'TOURNAMENT' else 'Huấn Luyện Sâu AI 18D (10 Năm)'}] "
                f"chỉ mở khóa khi gia hạn Gói PRO VIP!\n\n"
                f"• Gói hiện tại của bạn: {mat['badge_text']}\n"
                "• Bạn có thể dùng [⚡ Backtest] cơ bản ở gói hiện tại, hoặc gia hạn Gói PRO VIP trên Web để mở khóa 100%!",
            )
            return

        eff_days = min(int(days), int(mat["max_backtest_days"] or 30))
        eff_syms = list(self.config.symbols)
        if not mat["allow_indices_crypto"]:
            eff_syms = [
                s for s in eff_syms
                if get_instrument_spec(s).get("category") not in ("INDEX", "CRYPTO")
            ]
        max_s = int(mat["max_symbols"] or 2)
        if len(eff_syms) > max_s:
            eff_syms = eff_syms[:max_s]
        if not eff_syms:
            eff_syms = ["EURUSD", "XAUUSD"][:max_s]

        eff_method = str(method_key)
        if not mat["allow_ai_super_method"] and eff_method == "AI_SUPER_SYNTHESIS":
            eff_method = "TREND_PULLBACK_EMA"

        if self._bt_worker is not None and self._bt_worker.isRunning():
            # Đang có 1 luồng chạy -> Ghi đè yêu cầu mới nhất để chạy đúng 1 lần ngay khi luồng hiện tại xong
            self._pending_bt_request = (mode, eff_days, eff_method, change_desc, sig_snapshot, auto_apply_best)
            return

        use_ai = (self.chk_use_ai.isChecked() if hasattr(self, "chk_use_ai") else True) and bool(mat["allow_ai_super_method"] or mat["state"] in ("BASIC", "PRO"))
        self._last_bt_params = dict(sig_snapshot) if sig_snapshot else self._capture_bt_params()
        self._bt_auto_apply_best = auto_apply_best
        self._set_bt_buttons_enabled(False)
        self.pb_backtest.setValue(4)
        self.lbl_bt_progress.setText(f"⏳ Đang xử lý ({change_desc})...")

        if mode == "SINGLE":
            kwargs = {
                "symbols": list(eff_syms),
                "days": int(eff_days),
                "initial_capital": float(self.config.initial_capital),
                "risk_pct": float(self.config.risk_per_trade_pct),
                "rr_ratio": float(self.config.rr_ratio),
                "use_ai_learning": bool(use_ai),
                "force_refresh": False,
                "min_confluence_score": int(self.config.min_confluence_score),
                "atr_sl_multiplier": float(self.config.atr_sl_multiplier),
                "use_breakeven": bool(self.config.use_breakeven),
                "breakeven_trigger_r": float(self.config.breakeven_trigger_r),
                "use_trailing_stop": bool(self.config.use_trailing_stop),
                "trailing_trigger_r": float(self.config.trailing_trigger_r),
                "max_open_trades": int(self.config.max_open_trades),
                "random_window": False,
                "strategy_method": str(eff_method),
                "save_ai_state": False,
                "tf_mode": str(self.current_backtest_tf),
                "compute_recommendation": True,
            }
        elif mode == "TOURNAMENT":
            kwargs = {
                "symbols": list(self.config.symbols),
                "days": int(days),
                "initial_capital": float(self.config.initial_capital),
                "risk_pct": float(self.config.risk_per_trade_pct),
                "rr_ratio": float(self.config.rr_ratio),
                "use_ai_learning": bool(use_ai),
                "min_confluence_score": int(self.config.min_confluence_score),
                "atr_sl_multiplier": float(self.config.atr_sl_multiplier),
                "use_breakeven": bool(self.config.use_breakeven),
                "breakeven_trigger_r": float(self.config.breakeven_trigger_r),
                "use_trailing_stop": bool(self.config.use_trailing_stop),
                "trailing_trigger_r": float(self.config.trailing_trigger_r),
                "max_open_trades": int(self.config.max_open_trades),
                "evolve_ai_on_best": False,
                "tf_mode": str(self.current_backtest_tf),
                "auto_optimize_timeframes": True,
            }
        else:
            kwargs = {
                "symbols": list(self.config.symbols),
                "initial_capital": float(self.config.initial_capital),
                "risk_pct": float(self.config.risk_per_trade_pct),
                "rr_ratio": float(self.config.rr_ratio),
                "min_confluence_score": int(self.config.min_confluence_score),
                "atr_sl_multiplier": float(self.config.atr_sl_multiplier),
                "use_breakeven": bool(self.config.use_breakeven),
                "breakeven_trigger_r": float(self.config.breakeven_trigger_r),
                "use_trailing_stop": bool(self.config.use_trailing_stop),
                "trailing_trigger_r": float(self.config.trailing_trigger_r),
                "max_open_trades": int(self.config.max_open_trades),
                "strategy_method": str(eff_method),
            }

        self._bt_worker = BacktestWorker(mode=mode, kwargs=kwargs, days=eff_days, method_key=eff_method, change_desc=change_desc)
        self._bt_worker.progress_signal.connect(self._on_bt_worker_progress)
        self._bt_worker.finished_signal.connect(self._on_bt_worker_finished)
        self._bt_worker.error_signal.connect(self._on_bt_worker_error)
        self._bt_worker.start()

    def _on_bt_worker_progress(self, pct: int, msg: str):
        self.pb_backtest.setValue(max(0, min(100, int(pct))))
        self.lbl_bt_progress.setText(msg)

    def _on_bt_worker_error(self, err_msg: str):
        self._set_bt_buttons_enabled(True)
        self.pb_backtest.setValue(0)
        self.lbl_bt_progress.setText(f"⚠️ Lỗi Backtest: {err_msg}")
        self.append_log(f"⚠️ Lỗi trong quá trình Backtest: {err_msg}")

    def _on_bt_worker_finished(self, mode: str, payload: object, days: int, method_key: str, change_desc: str):
        saved_split = self.bt_splitter.sizes() if hasattr(self, "bt_splitter") else None
        rk_v_scroll = self.tbl_strategy_ranking.verticalScrollBar().value()
        rk_h_scroll = self.tbl_strategy_ranking.horizontalScrollBar().value()

        self._set_bt_buttons_enabled(True)
        self.pb_backtest.setValue(100)

        if isinstance(payload, dict) and "error" not in payload:
            if mode == "SINGLE":
                res = payload
                eff_res_tf = str(res.get("tf_mode", "M15")).upper()
                combo_key = f"{method_key}@{eff_res_tf}"
                self.tournament_cache[combo_key] = res
                self.tournament_cache[method_key] = res
                self.tbl_strategy_ranking.setUpdatesEnabled(False)
                if self.tbl_strategy_ranking.rowCount() == 0:
                    self.tbl_strategy_ranking.setRowCount(1)
                    self._fill_ranking_row(
                        0,
                        {
                            "rank": 1,
                            "combo_key": combo_key,
                            "method_key": method_key,
                            "method_name": STRATEGY_METHODS.get(method_key, method_key),
                            "tf_mode": eff_res_tf,
                            "total_trades": res.get("total_trades", 0),
                            "wins": res.get("wins", 0),
                            "losses": res.get("losses", 0),
                            "win_rate": res.get("win_rate", 0.0),
                            "raw_win_rate": res.get("raw_win_rate", res.get("win_rate", 0.0)),
                            "final_balance": res.get("final_balance", self.config.initial_capital),
                            "net_profit": res.get("net_profit", 0.0),
                            "roi_pct": res.get("roi_pct", 0.0),
                            "profit_factor": res.get("profit_factor", 0.0),
                            "raw_profit_factor": res.get("raw_profit_factor", res.get("profit_factor", 0.0)),
                            "ai_veto_count": res.get("ai_veto_count", 0),
                            "ai_veto_accuracy": res.get("ai_veto_accuracy", 0.0),
                            "max_dd_pct": res.get("max_dd_pct", 0.0),
                        },
                    )
                else:
                    found = False
                    for r_i in range(self.tbl_strategy_ranking.rowCount()):
                        it0 = self.tbl_strategy_ranking.item(r_i, 0)
                        if it0 and it0.data(Qt.UserRole) in (combo_key, method_key):
                            found = True
                            break
                    if found:
                        self._update_single_method_in_ranking_table(method_key, res)
                    else:
                        row_new = self.tbl_strategy_ranking.rowCount()
                        self.tbl_strategy_ranking.insertRow(row_new)
                        self._fill_ranking_row(
                            row_new,
                            {
                                "rank": row_new + 1,
                                "combo_key": combo_key,
                                "method_key": method_key,
                                "method_name": STRATEGY_METHODS.get(method_key, method_key),
                                "tf_mode": eff_res_tf,
                                "total_trades": res.get("total_trades", 0),
                                "wins": res.get("wins", 0),
                                "losses": res.get("losses", 0),
                                "win_rate": res.get("win_rate", 0.0),
                                "raw_win_rate": res.get("raw_win_rate", res.get("win_rate", 0.0)),
                                "final_balance": res.get("final_balance", self.config.initial_capital),
                                "net_profit": res.get("net_profit", 0.0),
                                "roi_pct": res.get("roi_pct", 0.0),
                                "profit_factor": res.get("profit_factor", 0.0),
                                "raw_profit_factor": res.get("raw_profit_factor", res.get("profit_factor", 0.0)),
                                "ai_veto_count": res.get("ai_veto_count", 0),
                                "ai_veto_accuracy": res.get("ai_veto_accuracy", 0.0),
                                "max_dd_pct": res.get("max_dd_pct", 0.0),
                            },
                        )
                self.tbl_strategy_ranking.setUpdatesEnabled(True)
                self.tbl_strategy_ranking.verticalScrollBar().setValue(rk_v_scroll)
                self.tbl_strategy_ranking.horizontalScrollBar().setValue(rk_h_scroll)

                self._render_backtest_result_dict(res, days=days, random_window=False)
                self._update_strategy_badge()
                if not self.engine.connected and not self.last_scan_rows_cache:
                    self.on_timer_tick()
                self.lbl_bt_progress.setText(
                    f"✅ Đã tính xong 1 lần ({change_desc}) ➔ [{eff_res_tf}] {res['total_trades']} lệnh | WR {res['win_rate']:.1f}% | PF {res['profit_factor']:.2f} | Lãi ${res['net_profit']:+.2f}"
                )

            elif mode == "TOURNAMENT":
                comp = payload
                rankings = comp.get("rankings", [])
                tested_tfs = comp.get("tested_timeframes", ["M5", "M15", "H1"])
                self.tournament_cache = comp.get("all_results", {})
                horizon_txt = self._format_horizon_label(days)
                self.tbl_strategy_ranking.setUpdatesEnabled(False)
                self.rank_group.setTitle(
                    f"🏆 BẢNG XẾP HẠNG AI QUÉT ĐA KHUNG ({'/'.join(tested_tfs)} • {horizon_txt} • {len(rankings)} tổ hợp)"
                )
                self.tbl_strategy_ranking.setRowCount(len(rankings))
                for r_idx, r in enumerate(rankings):
                    self._fill_ranking_row(r_idx, r)
                self.tbl_strategy_ranking.setUpdatesEnabled(True)
                self.tbl_strategy_ranking.verticalScrollBar().setValue(rk_v_scroll)
                self.tbl_strategy_ranking.horizontalScrollBar().setValue(rk_h_scroll)

                if getattr(self, "_bt_auto_apply_best", True) and rankings:
                    best_key = comp["best_method"]
                    best_name = comp["best_method_name"]
                    best_res = comp["best_result"]
                    best_tf = str(comp.get("best_tf") or best_res.get("tf_mode", "M15")).upper()
                    self.config.strategy_method = best_key
                    self.config.backtest_days = days
                    self._apply_timeframe_sync(best_tf, save_cfg=True)
                    self._set_combo_by_data(self.cb_bt_method, best_key)
                    if hasattr(self, "cb_live_method"):
                        self._set_combo_by_data(self.cb_live_method, best_key)
                    self._last_bt_params = self._capture_bt_params()
                    self.tbl_strategy_ranking.selectRow(0)
                    self.tbl_strategy_ranking.verticalScrollBar().setValue(0)
                    self.tbl_strategy_ranking.horizontalScrollBar().setValue(rk_h_scroll)
                    self._render_backtest_result_dict(best_res, days=days, random_window=False)
                    self._update_strategy_badge()
                    self.on_timer_tick()
                    self.append_log(
                        f"🤖 [AI ĐÃ TỰ CHỌN PHƯƠNG PHÁP & KHUNG NẾN TỐI ƯU • {horizon_txt}] "
                        f"Quán Quân #1/{len(rankings)}: Khung {best_tf} • {best_name.split('(')[0].strip()} | "
                        f"{best_res.get('total_trades', 0)} lệnh | WR {best_res.get('win_rate', 0):.1f}% | "
                        f"PF {best_res.get('profit_factor', 0):.2f} | MaxDD {best_res.get('max_dd_pct', 0):.1f}% | "
                        f"Số dư Lãi Kép: ${best_res.get('final_balance', 0):,.2f} ({best_res.get('roi_pct', 0):+.1f}%) — Đã đồng bộ sang Live MT5!"
                    )
                elif rankings:
                    cur_combo = f"{self.config.strategy_method}@{self.current_backtest_tf}"
                    cur_res = (
                        self.tournament_cache.get(cur_combo)
                        or self.tournament_cache.get(self.config.strategy_method)
                        or comp.get("best_result", {})
                    )
                    if cur_res:
                        self._render_backtest_result_dict(cur_res, days=days, random_window=False)
                        self._update_strategy_badge()
                win_tf_lbl = comp.get("best_tf", "M15")
                win_m_lbl = str(comp.get("best_method_name", "")).split("(")[0].strip()
                self.lbl_bt_progress.setText(
                    f"✅ AI đã quét xong {len(rankings)} tổ hợp ({'/'.join(tested_tfs)}) ➔ Đã tự động chọn & đồng bộ Live: Khung {win_tf_lbl} • {win_m_lbl}!"
                )

            elif mode == "MULTI_HORIZON":
                comp = payload
                rankings = comp.get("rankings", [])
                self.tournament_cache = comp.get("all_results", {})
                strat_label = STRATEGY_METHODS.get(method_key, method_key).split("(")[0].strip()
                self.tbl_strategy_ranking.setUpdatesEnabled(False)
                self.rank_group.setTitle(
                    f"📚 BẢNG HỌC SÂU ĐA CHU KỲ (1 TUẦN ➔ 10 NĂM • {strat_label})"
                )
                self.tbl_strategy_ranking.setRowCount(len(rankings))
                for r_idx, r in enumerate(rankings):
                    self._fill_ranking_row(r_idx, r)
                self.tbl_strategy_ranking.setUpdatesEnabled(True)
                self.tbl_strategy_ranking.verticalScrollBar().setValue(rk_v_scroll)
                self.tbl_strategy_ranking.horizontalScrollBar().setValue(rk_h_scroll)
                best_res = comp.get("best_result")
                if best_res:
                    self.tbl_strategy_ranking.selectRow(7 if len(rankings) > 7 else 0)
                    self.tbl_strategy_ranking.horizontalScrollBar().setValue(rk_h_scroll)
                    self._render_backtest_result_dict(best_res, days=best_res.get("days", 365), random_window=False)
                    self._update_strategy_badge()
                    self.append_log(
                        f"📚 [HOÀN TẤT HỌC SÂU 12 CHU KỲ TỪ 1 TUẦN ➔ 10 NĂM | Gen#{best_res.get('ai_generation', 1)}] "
                        f"Đã huấn luyện & nâng cấp {strat_label}!"
                    )
                self.lbl_bt_progress.setText("✅ Hoàn tất Huấn Luyện AI Đa Chu Kỳ (1 Tuần ➔ 10 Năm)!")

        if saved_split and sum(saved_split) > 0:
            self.bt_splitter.setSizes(saved_split)

        # Nếu có 1 thay đổi mới được người dùng chỉnh trong lúc luồng trước đang chạy -> Chạy đúng 1 lần bản mới nhất
        if self._pending_bt_request is not None:
            req = self._pending_bt_request
            self._pending_bt_request = None
            self._start_backtest_worker(*req)

    def on_quick_capital_or_risk_changed(self):
        """Đổi Vốn gốc hoặc % Rủi ro ngay trên Tab 1 ➔ Chỉ cập nhật đúng thông số đó và chạy lại 1 lần duy nhất"""
        new_cap = float(self.inp_bt_cap.value())
        new_risk = float(self.inp_bt_risk.value())
        cap_changed = abs(new_cap - self.config.initial_capital) >= 0.5
        risk_changed = abs(new_risk - self.config.risk_per_trade_pct) >= 0.05
        if not cap_changed and not risk_changed:
            return

        if cap_changed:
            self.config.initial_capital = new_cap
        if risk_changed:
            self.config.risk_per_trade_pct = new_risk

        self.config.save()
        self._load_config_to_ui()
        self._schedule_incremental_single_backtest()

    def on_quick_indicator_param_changed(self):
        """Đổi Điểm lọc hoặc R:R ngay trên Tab 1 ➔ Chỉ backtest lại đúng chỉ số đó 1 lần duy nhất"""
        new_sc = int(self.inp_bt_min_score.value())
        new_rr = round(float(self.inp_bt_rr.value()), 2)
        sc_changed = new_sc != int(self.config.min_confluence_score)
        rr_changed = abs(new_rr - float(self.config.rr_ratio)) >= 0.05
        if not sc_changed and not rr_changed:
            return
        self.config.min_confluence_score = new_sc
        self.config.rr_ratio = new_rr
        self.config.save()
        self._load_config_to_ui()
        self._schedule_incremental_single_backtest()

    def on_bt_method_combo_changed(self):
        m_key = self.cb_bt_method.currentData()
        if not m_key or m_key == self.config.strategy_method:
            return
        self.config.strategy_method = m_key
        self.config.save()
        if hasattr(self, "cb_live_method"):
            self._set_combo_by_data(self.cb_live_method, m_key)
        self._update_strategy_badge()
        self._schedule_incremental_single_backtest()

    def on_bt_tf_combo_changed(self):
        tf_code = str(self.cb_bt_tf.currentData() or "AUTO").upper()
        if tf_code == self.current_backtest_tf:
            return
        self._apply_timeframe_sync(tf_code, save_cfg=True)
        self._update_strategy_badge()
        self.on_timer_tick()
        self._schedule_incremental_single_backtest()

    def on_bt_horizon_combo_changed(self):
        days = int(self.cb_bt_horizon.currentData() or 30)
        if days == self.current_backtest_days:
            return
        self.current_backtest_days = days
        self.config.backtest_days = days
        self.config.save()
        self._schedule_incremental_single_backtest()

    def on_click_run_selected_backtest(self):
        mat = self.auth_manager.get_feature_access_matrix()
        if not mat["active_valid"]:
            self.tabs.setCurrentIndex(3)
            QMessageBox.information(
                self,
                "Yêu Cầu Đăng Nhập / Gia Hạn Gói",
                f"{mat['badge_text']}\n\n{mat['summary_vn']}",
            )
            return
        m_key = self.cb_bt_method.currentData() or self.config.strategy_method
        days = int(self.cb_bt_horizon.currentData() or self.current_backtest_days)
        tf_code = str(self.cb_bt_tf.currentData() or self.current_backtest_tf)
        self.current_backtest_days = days
        self.config.strategy_method = m_key
        self.config.backtest_days = days
        self._apply_timeframe_sync(tf_code, save_cfg=True)
        if hasattr(self, "cb_live_method"):
            self._set_combo_by_data(self.cb_live_method, m_key)
        self._start_backtest_worker(
            mode="SINGLE",
            days=days,
            method_key=m_key,
            change_desc="Chạy lại kiểm định phương pháp đang chọn",
            user_initiated=True,
        )

    def save_ui_to_config(self):
        raw_syms = [normalize_canonical_symbol(s.strip()) for s in self.inp_symbols.text().split(",") if s.strip()]
        syms = list(dict.fromkeys(raw_syms))
        if syms:
            self.config.symbols = syms
        self.config.initial_capital = float(self.inp_init_cap.value())
        self.config.risk_per_trade_pct = float(self.inp_risk_pct.value())
        self.config.rr_ratio = float(self.inp_rr_ratio.value())
        self.config.max_daily_dd_pct = float(self.inp_daily_dd.value())
        self.config.max_total_dd_pct = float(self.inp_total_dd.value())
        self.config.max_overall_dd_pct = self.config.max_total_dd_pct
        self.config.max_open_trades = int(self.inp_max_trades.value())
        self.config.min_confluence_score = int(self.inp_min_score.value())
        self.config.max_spread_pips = float(self.inp_max_spread.value())
        self.config.use_breakeven = self.chk_breakeven.isChecked()
        self.config.breakeven_trigger_r = round(float(self.inp_be_trig_r.value()), 2)
        self.config.use_trailing_stop = self.chk_trailing.isChecked()
        self.config.trailing_trigger_r = round(float(self.inp_trail_trig_r.value()), 2)
        self.config.use_session_filter = self.chk_session.isChecked()
        self.config.use_news_filter = self.chk_news_filter.isChecked()
        news_m = int(self.inp_news_mins.value())
        self.config.news_pause_before_mins = news_m
        self.config.news_pause_after_mins = news_m

        # Lưu toàn bộ cấu hình Trade Quỹ (Prop Firm) do người dùng chọn hoặc tự cấu hình
        self.config.prop_firm_profile = str(self.cb_prop_profile.currentData() or "PROP_CUSTOM")
        self.config.is_prop_firm_account = bool(self.chk_is_prop_firm.isChecked())
        self.config.prop_base_capital = float(self.inp_prop_base_cap.value())
        self.config.prop_dd_type = str(self.cb_prop_dd_type.currentData() or "STATIC")
        self.config.prop_firm_daily_limit_pct = float(self.inp_prop_firm_daily.value())
        self.config.prop_firm_total_limit_pct = float(self.inp_prop_firm_total.value())
        self.config.prop_profit_target_pct = float(self.inp_prop_target.value())
        self.config.prop_lock_on_target = bool(self.chk_prop_lock_target.isChecked())
        self.config.prop_max_open_risk_pct = float(self.inp_prop_max_open_risk.value())
        self.config.prop_consistency_max_day_pct = float(self.inp_prop_consistency.value())
        self.config.prop_min_hold_sec = int(self.inp_prop_min_hold.value())
        self.config.prop_no_weekend_hold = bool(self.chk_prop_no_weekend.isChecked())

        login_txt = self.inp_mt5_login.text().strip()
        self.config.mt5_login = int(login_txt) if login_txt.isdigit() else 0
        self.config.mt5_password = self.inp_mt5_pass.text().strip()
        self.config.mt5_server = self.inp_mt5_server.text().strip()

        self.engine.news_guard.pre_news_minutes = news_m
        self.engine.news_guard.post_news_minutes = news_m
        self.config.save()
        self._load_config_to_ui()
        if self.engine.connected:
            self.engine._resolve_symbols()
        self.on_timer_tick()
        self._schedule_incremental_single_backtest()
        self.append_log("💾 Đã lưu cấu hình, áp dụng Luật Quỹ / Sàn và đồng bộ tức thì sang Backtest & Live MT5!")

    def on_mt5_new_data_event(self):
        if QThread.currentThread() != self.thread():
            self.engine_new_data_signal.emit()
            return
        self._on_mt5_new_data_ui_slot()

    def _on_mt5_new_data_ui_slot(self):
        self.refresh_ai_brain_ui(reload_from_disk=True)
        self._update_strategy_badge()

    def _update_ai_command_center_widgets(self, veto_cnt: int = 0, saved_r: float = 0.0, override_rules: list = None):
        ai_eng = self.engine.ai_engine
        st = ai_eng.state
        gen = int(st.get("generation", 1))
        samples = int(st.get("total_samples_learned", 0))
        lgb_ok = bool(st.get("lgbm_ready", False))
        pt_ok = bool(st.get("pytorch_ready", False))
        oos_wr = float(st.get("ensemble_oos_wr", 0.0))
        live_tickets = len(st.get("learned_mt5_tickets", []) or [])
        autopsies = ai_eng.get_recent_loss_autopsies(limit=6)
        total_autopsies = len(st.get("loss_autopsy_journal", []) or [])
        num_trees = ai_eng.lgb_booster.num_trees() if getattr(ai_eng, "lgb_booster", None) is not None else 0

        if hasattr(self, "lbl_ai_feat_lgbm"):
            lgb_badge = f"<span style='color:#4ade80;'>🟢 ĐANG BẬT ({num_trees} Cây)</span>" if lgb_ok else "<span style='color:#fbbf24;'>🟡 Chờ huấn luyện</span>"
            self.lbl_ai_feat_lgbm.setText(
                f"🌲 <b style='color:#c4b5fd;'>1. LIGHTGBM GBDT ENSEMBLE:</b> {lgb_badge}<br>"
                "Phân tích phi tuyến 18 đặc trưng nến, chấm xác suất thắng & phát hiện bẫy giả."
            )
        if hasattr(self, "lbl_ai_feat_torch"):
            pt_badge = "<span style='color:#38bdf8;'>🟢 ĐANG BẬT (64 Kênh)</span>" if pt_ok else "<span style='color:#fbbf24;'>🟡 Chờ huấn luyện</span>"
            oos_txt = f" • Winrate kiểm định độc lập: <b style='color:#fde047;'>{oos_wr:.1f}%</b>" if oos_wr > 0 else ""
            self.lbl_ai_feat_torch.setText(
                f"🧬 <b style='color:#7dd3fc;'>2. PYTORCH SELF-ATTENTION 18D:</b> {pt_badge}<br>"
                f"Mạng Nơ-ron tự chú ý Dual-Head dự báo đồng thời Win% & Kỳ vọng lợi nhuận R{oos_txt}."
            )
        if hasattr(self, "lbl_ai_feat_shield"):
            veto_note = (
                f"Backtest hiện tại: <b style='color:#fde047;'>Chặn {veto_cnt} bẫy (Cứu +{saved_r}R)</b>"
                if veto_cnt > 0
                else "Tự động điều tiết khối lượng an toàn <b style='color:#fde047;'>0.75x ➔ 1.15x</b>"
            )
            self.lbl_ai_feat_shield.setText(
                "🛡️ <b style='color:#fbbf24;'>3. LÁ CHẮN CHẶN BẪY VSA + PA + ICT-B2:</b> <span style='color:#4ade80;'>🟢 BẢO VỆ 3 TẦNG</span><br>"
                f"Chặn phân kỳ dòng tiền 8 nến, bẫy FOMO RSI/EMA, HRLR & Tin Đỏ • {veto_note}."
            )
        if hasattr(self, "lbl_ai_feat_memory"):
            self.lbl_ai_feat_memory.setText(
                f"🩺 <b style='color:#6ee7b7;'>4. TỰ HỌC THỰC CHIẾN & GIẢI PHẪU LỆNH THUA:</b> <span style='color:#fde047;'>Gen #{gen}</span><br>"
                f"Đã học <b>{samples:,}</b> mẫu • Hấp thụ <b>{live_tickets}</b> lệnh MT5 Live • <b>{total_autopsies}</b> ca giải phẫu tự sửa sai."
            )

        if hasattr(self, "lbl_ai_feature_bars"):
            feat_vn_map = {
                "Pattern_Archetype": "Họ Mô Hình Nến",
                "VSA_Bar_MoneyFlow": "Dòng Tiền VSA Nến",
                "VSA_8Bar_MoneyFlow": "Dòng Tiền VSA 8 Nến",
                "Candle_Body_Ratio": "Lực Thân Nến",
                "Opp_Wick_Ratio": "Râu Nến Ngược",
                "DirRSI_Quality": "Vùng RSI Thuận Chiều",
                "DirRSI_Raw": "Xung Lực RSI",
                "DI_Spread": "Độ Mở Xu Hướng DI",
                "ADX_Raw": "Cường Độ ADX",
                "ADX_Quality": "Chất Lượng Trend ADX",
                "EMA21_Stretch_ATR": "Độ Giãn EMA21/ATR",
                "MACD_Accel": "Gia Tốc MACD",
                "Tick_Vol_Ratio": "Đột Biến Volume",
                "Strategy_Consensus": "Đồng Thuận Chiến Thuật",
                "PriceAction_Score": "Điểm Price Action",
                "Swing_Structure_Align": "Cấu Trúc Cản Swing",
                "Session_Liquidity": "Thanh Khoản Phiên",
                "Asset_Category": "Nhóm Tài Sản",
            }
            imps = dict(st.get("top_feature_importances") or {})
            if imps:
                chips = []
                for k, pct in list(imps.items())[:6]:
                    vn_name = feat_vn_map.get(k, k)
                    bars = "█" * max(2, min(8, int(round(float(pct) / 1.8))))
                    chips.append(
                        f"<span style='background-color:#1e293b; border:1px solid #38bdf8; border-radius:4px; padding:2px 6px;'>"
                        f"<b style='color:#fde047;'>{vn_name}</b> <span style='color:#38bdf8;'>{bars}</span> <b>{pct}%</b></span>"
                    )
                self.lbl_ai_feature_bars.setText(
                    "📊 <b style='color:#38bdf8;'>TRỌNG SỐ ĐẶC TRƯNG AI ƯU TIÊN NHẤT:</b> &nbsp;" + " &nbsp; ".join(chips)
                )
            else:
                self.lbl_ai_feature_bars.setText(
                    "📊 <b style='color:#38bdf8;'>TRỌNG SỐ ĐẶC TRƯNG 18D:</b> Bấm <b>[🧠 Huấn Luyện Sâu 18D]</b> để cập nhật bảng xếp hạng trọng số chỉ báo."
                )

        if hasattr(self, "lbl_ai_tab3_suggestions"):
            sug_bullets = []
            if self._latest_recommendation and self._latest_recommendation.get("bullets_vn"):
                for b_txt in self._latest_recommendation["bullets_vn"][:2]:
                    sug_bullets.append(f"• <b>Gợi ý tối ưu cấu hình từ AI:</b> {b_txt}")
            if autopsies:
                au0 = autopsies[0]
                sug_bullets.append(
                    f"• <b style='color:#f472b6;'>Bài học tự sửa sai mới nhất ({au0.get('symbol')} {au0.get('direction')}):</b> "
                    f"{au0.get('next_strategy_vn', '')}"
                )
            if not sug_bullets:
                sug_bullets.append(
                    "• <b>Khuyến nghị từ AI:</b> Ưu tiên sử dụng <b>👑 0. SIÊU PHƯƠNG PHÁP TỔNG HỢP AI</b> kết hợp bật lọc AI để chặn các vùng FOMO RSI nóng & phân kỳ dòng tiền VSA."
                )
            self.lbl_ai_tab3_suggestions.setText(
                "💡 <b style='color:#fde047; font-size:13px;'>GỢI Ý CHIẾN LƯỢC NỔI BẬT TỪ BỘ NÃO AI (CẦN LƯU Ý):</b><br>"
                + "<br>".join(sug_bullets[:3])
            )

        rules_lines = override_rules if override_rules is not None else st.get("learned_rules", [])
        if not rules_lines:
            rules_lines = ai_eng.synthesize_learned_rules()
        autopsy_sec = ""
        if autopsies:
            a_blocks = []
            for au in autopsies:
                causes_txt = " ; ".join(au.get("root_causes", [])[:3])
                a_blocks.append(
                    f"• [{au.get('time_str', '')}] #{au.get('ticket')} {au.get('symbol')} {au.get('direction')} "
                    f"(${float(au.get('pnl', 0.0)):+.2f} | {float(au.get('r_mult', 0.0)):+.2f}R | Đỉnh MFE +{float(au.get('mfe_r', 0.0)):.2f}R | Giữ {au.get('hold_mins', 0)}p)\n"
                    f"  - Bối cảnh vào: {au.get('entry_summary', '')}\n"
                    f"  - Nguyên nhân thua: {causes_txt}\n"
                    f"  - 👉 GỢI Ý AI KHẮC PHỤC LẦN SAU: {au.get('next_strategy_vn', '')}"
                )
            autopsy_sec = (
                "\n\n=== 🩺 SỔ GIẢI PHẪU LỆNH THUA & GỢI Ý KHẮC PHỤC LẦN SAU CỦA AI ===\n\n"
                + "\n\n".join(a_blocks)
            )
        if hasattr(self, "txt_ai_rules"):
            self._set_text_preserve_scroll(
                self.txt_ai_rules,
                "=== CÔNG THỨC SIÊU PHƯƠNG PHÁP TỔNG HỢP AI & CÁC QUY TẮC ĐÃ HỌC ===\n\n"
                + "\n\n".join(rules_lines)
                + autopsy_sec,
            )
        self._refresh_live_ai_advisor_banner()

    def refresh_ai_brain_ui(self, reload_from_disk: bool = True):
        if not getattr(self.engine, "ai_engine", None):
            self.engine.ai_engine = AISelfLearningEngine()
        elif reload_from_disk:
            self.engine.ai_engine.reload_if_disk_changed()
        samples = self.engine.ai_engine.state.get("total_samples_learned", 0)
        gen = self.engine.ai_engine.state.get("generation", 1)
        if hasattr(self, "lbl_ai_stats"):
            self._set_text_if_changed(
                self.lbl_ai_stats,
                f"🧠 Thế hệ AI: Gen #{gen}  |  Đã học tích lũy: {samples:,} mẫu thực tế  |  "
                f"Nguồn: {self.last_data_source} ({datetime.datetime.now().strftime('%H:%M:%S')})",
            )
        self._update_ai_command_center_widgets()

    def sync_all_data_and_ui(self, force_refresh: bool = True):
        if self.engine.connected:
            self.engine._resolve_symbols()
        self.engine.ai_engine.reload_if_disk_changed()
        self.on_timer_tick()
        self._schedule_incremental_single_backtest(force_run=bool(force_refresh))

    def _format_horizon_label(self, days: int, random_window: bool = False) -> str:
        if random_window:
            return f"{days} NGÀY NGẪU NHIÊN"
        mapping = {
            1: "1 NGÀY (24H)",
            3: "3 NGÀY (72H)",
            7: "1 TUẦN (7 NGÀY)",
            14: "2 TUẦN (14 NGÀY)",
            21: "3 TUẦN (21 NGÀY)",
            30: "1 THÁNG (30 NGÀY)",
            60: "2 THÁNG (60 NGÀY)",
            90: "3 THÁNG (90 NGÀY)",
            120: "4 THÁNG (120 NGÀY)",
            180: "6 THÁNG (180 NGÀY)",
            270: "9 THÁNG (270 NGÀY)",
            365: "1 NĂM (365 NGÀY)",
            545: "1.5 NĂM (545 NGÀY)",
            730: "2 NĂM (730 NGÀY)",
            1080: "3 NĂM (1080 NGÀY)",
            1095: "3 NĂM (1095 NGÀY)",
            1460: "4 NĂM (1460 NGÀY)",
            1825: "5 NĂM (1825 NGÀY)",
            2555: "7 NĂM (2555 NGÀY)",
            3650: "10 NĂM (3650 NGÀY)",
        }
        return mapping.get(days, f"{days} NGÀY")

    # -------------------------------------------------------------------------
    # CHẠY BACKTEST & HỌC SÂU ĐA CHU KỲ (1 TUẦN -> NHIỀU THÁNG -> 10 NĂM)
    # -------------------------------------------------------------------------
    def run_multi_horizon_training_view(self):
        m_key = self.cb_bt_method.currentData() or self.config.strategy_method
        self.config.strategy_method = m_key
        self.config.save()
        if hasattr(self, "cb_live_method"):
            self._set_combo_by_data(self.cb_live_method, m_key)
        self._start_backtest_worker(
            mode="MULTI_HORIZON",
            days=self.current_backtest_days,
            method_key=m_key,
            change_desc="Huấn luyện AI Đa Chu Kỳ 1 Tuần ➔ 10 Năm",
            user_initiated=True,
        )

    # -------------------------------------------------------------------------
    # CHẠY AI HỌC TẬP ĐA CHIẾN THUẬT & TỔNG HỢP SIÊU PHƯƠNG PHÁP
    # -------------------------------------------------------------------------
    def run_strategy_tournament_view(self, days: int = 30, auto_apply_best: bool = True):
        self.current_backtest_days = days
        self._set_combo_by_data(self.cb_bt_horizon, days)
        self._set_combo_by_data(self.cb_bt_tf, self.current_backtest_tf)
        self._start_backtest_worker(
            mode="TOURNAMENT",
            days=days,
            method_key=self.config.strategy_method,
            change_desc=f"AI Tự Chọn Phương Pháp & Khung Nến Tối Ưu ({self._format_horizon_label(days)})",
            auto_apply_best=auto_apply_best,
            user_initiated=True,
        )

    def _fill_ranking_row(self, r_idx: int, r: dict):
        rank_no = r.get("rank", r_idx + 1)
        m_key = r["method_key"]
        m_name = r["method_name"]
        tf_tag = str(r.get("tf_mode", "M15")).upper()
        is_horizon_row = str(m_key).startswith("HORIZON_")
        role_key = m_key if is_horizon_row else str(r.get("combo_key") or f"{m_key}@{tf_tag}")
        display_name = m_name if is_horizon_row else f"[Khung {tf_tag}]  {m_name}"
        badge = (
            "👑 #1 TỐI ƯU NHẤT"
            if rank_no == 1
            else ("🥈 #2 Hiệu Quả Cao" if rank_no == 2 else (f"🥉 #{rank_no} Tốt" if rank_no == 3 else f"#{rank_no}"))
        )
        sign = "+" if r["net_profit"] >= 0 else ""
        mult = r["final_balance"] / max(self.config.initial_capital, 1.0)
        raw_wr = r.get("raw_win_rate", r.get("win_rate", 0.0))
        ai_wr = r.get("win_rate", 0.0)
        raw_pf = r.get("raw_profit_factor", r.get("profit_factor", 0.0))
        ai_pf = r.get("profit_factor", 0.0)
        veto_cnt = r.get("ai_veto_count", 0)
        veto_acc = r.get("ai_veto_accuracy", 0.0)
        veto_str = f"Chặn {veto_cnt} ({veto_acc:.0f}% chuẩn)" if veto_cnt > 0 else "Chưa chặn"
        row_vals = [
            badge,
            display_name,
            f"[{tf_tag}] {r['total_trades']} lệnh ({r['wins']}W/{r['losses']}L)",
            f"{raw_wr:.1f}% ➔ {ai_wr:.1f}%",
            f"PF {raw_pf:.2f} ➔ {ai_pf:.2f}",
            veto_str,
            f"DD {r['max_dd_pct']:.1f}%",
            f"${r['final_balance']:,.2f} ({mult:.2f}x)",
            f"{sign}${r['net_profit']:,.2f} ({sign}{r['roi_pct']:.1f}%)",
        ]
        for c_idx, val in enumerate(row_vals):
            cell = QTableWidgetItem(val)
            cell.setData(Qt.UserRole, role_key)
            cell.setTextAlignment(Qt.AlignCenter if c_idx != 1 else Qt.AlignLeft | Qt.AlignVCenter)
            if rank_no == 1:
                cell.setForeground(QColor("#4ade80"))
            elif r["net_profit"] > 0:
                cell.setForeground(QColor("#38bdf8"))
            else:
                cell.setForeground(QColor("#f87171"))
            self.tbl_strategy_ranking.setItem(r_idx, c_idx, cell)

    def _update_single_method_in_ranking_table(self, m_key: str, res: dict):
        eff_tf = str(res.get("tf_mode", "M15")).upper()
        combo_key = f"{m_key}@{eff_tf}"
        for r_idx in range(self.tbl_strategy_ranking.rowCount()):
            first_item = self.tbl_strategy_ranking.item(r_idx, 0)
            if first_item and first_item.data(Qt.UserRole) in (combo_key, m_key):
                rank_txt = first_item.text()
                rank_no = 1 if "#1" in rank_txt else (2 if "#2" in rank_txt else r_idx + 1)
                updated_row = {
                    "rank": rank_no,
                    "combo_key": combo_key,
                    "method_key": m_key,
                    "method_name": STRATEGY_METHODS.get(m_key, m_key),
                    "tf_mode": eff_tf,
                    "total_trades": res.get("total_trades", 0),
                    "wins": res.get("wins", 0),
                    "losses": res.get("losses", 0),
                    "win_rate": res.get("win_rate", 0.0),
                    "raw_win_rate": res.get("raw_win_rate", res.get("win_rate", 0.0)),
                    "final_balance": res.get("final_balance", self.config.initial_capital),
                    "net_profit": res.get("net_profit", 0.0),
                    "roi_pct": res.get("roi_pct", 0.0),
                    "profit_factor": res.get("profit_factor", 0.0),
                    "raw_profit_factor": res.get("raw_profit_factor", res.get("profit_factor", 0.0)),
                    "ai_veto_count": res.get("ai_veto_count", 0),
                    "ai_veto_accuracy": res.get("ai_veto_accuracy", 0.0),
                    "max_dd_pct": res.get("max_dd_pct", 0.0),
                }
                self._fill_ranking_row(r_idx, updated_row)
                break

    def on_ranking_table_row_clicked(self, row: int, col: int):
        item = self.tbl_strategy_ranking.item(row, 0)
        if not item:
            return
        role_key = str(item.data(Qt.UserRole) or "")
        if not role_key:
            return
        if role_key.startswith("HORIZON_"):
            cached_res = self.tournament_cache.get(role_key)
            if cached_res:
                h_days = int(cached_res.get("days", 30))
                self.current_backtest_days = h_days
                self.config.backtest_days = h_days
                self.config.save()
                self._set_combo_by_data(self.cb_bt_horizon, h_days)
                self._last_bt_params = self._capture_bt_params()
                self._render_backtest_result_dict(cached_res, days=h_days, random_window=False)
                self._update_strategy_badge()
            return

        if "@" in role_key:
            m_key, row_tf = role_key.split("@", 1)
        else:
            m_key, row_tf = role_key, ""

        self.config.strategy_method = m_key
        if row_tf:
            self._apply_timeframe_sync(row_tf, save_cfg=False)
        self.config.save()
        self._set_combo_by_data(self.cb_bt_method, m_key)
        if hasattr(self, "cb_live_method"):
            self._set_combo_by_data(self.cb_live_method, m_key)
        cached_m = self.tournament_cache.get(role_key) or self.tournament_cache.get(m_key)
        if cached_m:
            self._last_bt_params = self._capture_bt_params()
            self._render_backtest_result_dict(cached_m, days=self.current_backtest_days, random_window=False)
            self._update_strategy_badge()
            self.on_timer_tick()
            if not cached_m.get("recommendation"):
                self._schedule_incremental_single_backtest(
                    force_run=True,
                    custom_reason=f"Phân tích Cố Vấn AI cho {STRATEGY_METHODS.get(m_key, m_key).split('(')[0].strip()} [{row_tf or self.current_backtest_tf}]",
                )
        else:
            self._schedule_incremental_single_backtest()

    def run_real_backtest_view(
        self,
        days: int = 30,
        force_refresh: bool = False,
        random_window: bool = False,
        strategy_method: str = "",
    ):
        self.current_backtest_days = days
        if strategy_method:
            self.config.strategy_method = strategy_method
        self._schedule_incremental_single_backtest(force_run=bool(force_refresh))

    def _build_ai_upgrade_diff_chips_html(self, sug: dict) -> str:
        if not isinstance(sug, dict):
            return ""
        chips = []
        sug_m = str(sug.get("strategy_method", self.config.strategy_method))
        if sug_m != self.config.strategy_method:
            m_short = STRATEGY_METHODS.get(sug_m, sug_m).split("(")[0].strip()
            chips.append(f"🎯 Đổi Phương Pháp ➔ {m_short}")
        sug_tf = str(sug.get("tf_mode", self.current_backtest_tf))
        if sug_tf != self.current_backtest_tf:
            chips.append(f"⏱️ Khung Nến: {self.current_backtest_tf} ➔ {sug_tf}")
        sug_sc = int(sug.get("min_confluence_score", self.config.min_confluence_score))
        if sug_sc != int(self.config.min_confluence_score):
            chips.append(f"🎚️ Điểm Lọc: {self.config.min_confluence_score} ➔ {sug_sc}đ")
        sug_rr = round(float(sug.get("rr_ratio", self.config.rr_ratio)), 2)
        if abs(sug_rr - float(self.config.rr_ratio)) >= 0.05:
            chips.append(f"⚖️ Tỷ Lệ R:R: 1:{self.config.rr_ratio:.1f} ➔ 1:{sug_rr:.1f}")
        sug_rk = round(float(sug.get("risk_pct", self.config.risk_per_trade_pct)), 2)
        if abs(sug_rk - float(self.config.risk_per_trade_pct)) >= 0.05:
            chips.append(f"🛡️ Rủi Ro: {self.config.risk_per_trade_pct:.1f}% ➔ {sug_rk:.1f}%")
        sug_syms = list(sug.get("symbols") or [])
        if sug_syms and sug_syms != list(self.config.symbols):
            chips.append(f"🌐 Lọc Mã Tối Ưu: {', '.join(sug_syms)}")
        if not chips:
            return ""
        styled = " &nbsp; ".join(
            f"<span style='background-color:#422006; color:#fde047; padding:2px 7px; border-radius:4px; font-weight:bold;'>{c}</span>"
            for c in chips
        )
        return f"<br>👉 <b style='color:#fbbf24;'>THÔNG SỐ AI KHUYẾN NGHỊ ĐỔI NGAY:</b> {styled}"

    def _render_recommendation_box(self, rec: dict):
        self._latest_recommendation = rec if isinstance(rec, dict) else None
        if not hasattr(self, "lbl_bt_recommendation"):
            return
        if not self._latest_recommendation:
            self.lbl_bt_recommendation.setText(
                "💡 <b style='color:#fde047;'>GỢI Ý TỐI ƯU TỪ AI:</b> Bấm <b>⚡ Backtest Nhanh</b> hoặc chỉnh 1 thông số bất kỳ để AI phân tích & đề xuất cấu hình tối ưu."
            )
            self.btn_apply_rec.setEnabled(False)
            if hasattr(self, "btn_global_ai_apply"):
                self.btn_global_ai_apply.setEnabled(False)
                self.btn_global_ai_apply.setText("✅ Cấu Hình Chuẩn")
                self.btn_global_ai_apply.setStyleSheet(
                    "background-color: #1e293b; color: #86efac; border: 1px solid #16a34a; "
                    "border-radius: 5px; padding: 3px 8px; font-size: 11px; font-weight: bold;"
                )
            return

        grade = str(rec.get("grade", "GOOD")).upper()
        has_up = bool(rec.get("has_upgrade", False))
        if has_up:
            bg = "#2b1c04" if grade != "CAUTION" else "#3b0a0a"
            bd = "#fbbf24" if grade != "CAUTION" else "#f87171"
            badge_bg, badge_fg, badge_bd = ("#92400e", "#fde047", "#fbbf24") if grade != "CAUTION" else ("#991b1b", "#fef08a", "#f87171")
            badge_txt = "🤖 GỢI Ý AI MỚI\n⚡ CHÚ Ý ÁP DỤNG!"
        elif grade == "EXCELLENT":
            bg, bd = "#052e16", "#10b981"
            badge_bg, badge_fg, badge_bd = "#065f46", "#a7f3d0", "#34d399"
            badge_txt = "🤖 ĐÁNH GIÁ AI\n✅ CHUẨN TỐI ƯU"
        else:
            bg, bd = "#1e1b4b", "#8b5cf6"
            badge_bg, badge_fg, badge_bd = "#4c1d95", "#e9d5ff", "#c084fc"
            badge_txt = "🤖 CỐ VẤN AI\n📊 ĐÃ PHÂN TÍCH"

        self.rec_frame.setStyleSheet(
            f"QFrame {{ background-color: {bg}; border: 2px solid {bd}; border-radius: 9px; padding: 4px 10px; }}"
        )
        if hasattr(self, "lbl_rec_ai_badge"):
            self.lbl_rec_ai_badge.setText(badge_txt)
            self.lbl_rec_ai_badge.setStyleSheet(
                f"background-color: {badge_bg}; color: {badge_fg}; border: 1px solid {badge_bd}; "
                "border-radius: 7px; padding: 4px 6px; font-size: 11.5px; font-weight: bold;"
            )

        diff_html = self._build_ai_upgrade_diff_chips_html(rec.get("suggested_config", {})) if has_up else ""
        base_html = str(rec.get("compact_html", ""))
        header_tag = (
            "<span style='background-color:#d97706; color:#ffffff; padding:1px 7px; border-radius:4px; font-weight:bold;'>🔔 AI PHÁT HIỆN CẤU HÌNH TỐT HƠN</span> &nbsp;"
            if has_up
            else "<span style='background-color:#059669; color:#ffffff; padding:1px 7px; border-radius:4px; font-weight:bold;'>✅ AI XÁC NHẬN CẤU HÌNH TỐT</span> &nbsp;"
        )
        self.lbl_bt_recommendation.setText(header_tag + base_html + diff_html)
        self.btn_apply_rec.setEnabled(has_up)
        if has_up:
            self.btn_apply_rec.setText("✨ ÁP DỤNG GỢI Ý AI SANG LIVE")
            self.btn_apply_rec.setStyleSheet(
                "background-color: #d97706; color: #ffffff; font-weight: bold; font-size: 12px; "
                "padding: 6px 12px; border-radius: 7px; border: 2px solid #fde047;"
            )
        else:
            self.btn_apply_rec.setText("✅ Chỉ Số Hiện Tại Đã Tối Ưu")
            self.btn_apply_rec.setStyleSheet(
                "background-color: #1e293b; color: #4ade80; font-weight: bold; font-size: 12px; "
                "padding: 6px 12px; border-radius: 7px; border: 2px solid #16a34a;"
            )
        if hasattr(self, "btn_global_ai_apply"):
            self.btn_global_ai_apply.setEnabled(has_up)
            if has_up:
                self.btn_global_ai_apply.setText("✨ Áp Dụng Gợi Ý AI")
                self.btn_global_ai_apply.setStyleSheet(
                    "background-color: #d97706; color: #ffffff; border: 1px solid #fde047; "
                    "border-radius: 5px; padding: 3px 8px; font-size: 11px; font-weight: bold;"
                )
            else:
                self.btn_global_ai_apply.setText("✅ Cấu Hình Chuẩn")
                self.btn_global_ai_apply.setStyleSheet(
                    "background-color: #1e293b; color: #86efac; border: 1px solid #16a34a; "
                    "border-radius: 5px; padding: 3px 8px; font-size: 11px; font-weight: bold;"
                )
        self._refresh_live_ai_advisor_banner()

    def on_apply_recommendation_clicked(self):
        rec = self._latest_recommendation
        if not rec or not rec.get("suggested_config"):
            return
        sug = rec["suggested_config"]
        self.config.strategy_method = str(sug.get("strategy_method", self.config.strategy_method))
        sug_tf = str(sug.get("tf_mode", self.current_backtest_tf)).upper()
        self._apply_timeframe_sync(sug_tf, save_cfg=False)
        self.config.min_confluence_score = int(sug.get("min_confluence_score", self.config.min_confluence_score))
        self.config.rr_ratio = float(sug.get("rr_ratio", self.config.rr_ratio))
        self.config.risk_per_trade_pct = float(sug.get("risk_pct", self.config.risk_per_trade_pct))
        if sug.get("symbols"):
            self.config.symbols = list(sug["symbols"])
        self.config.save()
        self._load_config_to_ui()
        if self.engine.connected:
            self.engine._resolve_symbols()
        self.on_timer_tick()
        self.append_log(
            f"✨ ĐÃ ÁP DỤNG PHƯƠNG ÁN GỢI Ý AI SANG LIVE & BACKTEST: "
            f"{STRATEGY_METHODS.get(self.config.strategy_method, self.config.strategy_method).split('(')[0].strip()} | "
            f"Khung {self.current_backtest_tf} | Điểm lọc >= {self.config.min_confluence_score} | "
            f"R:R 1:{self.config.rr_ratio} | Risk {self.config.risk_per_trade_pct}% | Mã: {', '.join(self.config.symbols)}"
        )
        self._schedule_incremental_single_backtest(force_run=True, custom_reason="Xác nhận cấu hình Gợi Ý Tối Ưu vừa áp dụng")

    def _render_backtest_result_dict(self, res: dict, days: int, random_window: bool = False):
        if not res or "error" in res:
            return
        self.last_data_source = res.get("data_source", "Exness MT5 Live")
        self.last_updated_at = res.get("updated_at", datetime.datetime.now().strftime("%H:%M:%S"))
        self.engine.ai_engine.reload_if_disk_changed()
        gen = res.get("ai_generation", 1)

        label_period = self._format_horizon_label(days, random_window=random_window)
        method_name = res.get("strategy_method_name", STRATEGY_METHODS.get(self.config.strategy_method, ""))
        sign = "+" if res["net_profit"] >= 0 else ""
        mult = res["final_balance"] / max(res["initial_capital"], 1.0)

        # Cập nhật 4 Thẻ KPI Đánh giá độ chính xác AI, Tỷ lệ cán TP/Trail/BE/SL & Kiểm định Luật Quỹ
        raw_wr = res.get("raw_win_rate", res.get("win_rate", 0.0))
        raw_pf = res.get("raw_profit_factor", res.get("profit_factor", 0.0))
        veto_acc = res.get("ai_veto_accuracy", 0.0)
        v_hard = int(res.get("ai_veto_hard_losses", res.get("ai_veto_losses", 0)))
        v_fake = int(res.get("ai_veto_fakeouts", 0))
        cap_skips = int(res.get("capital_skip_count", 0))

        tp_c = int(res.get("tp_count", 0))
        tr_c = int(res.get("trail_count", 0))
        be_c = int(res.get("be_count", 0))
        sl_c = int(res.get("sl_count", 0))
        tc_c = int(res.get("time_close_count", 0))
        tp_pnl = float(res.get("tp_pnl", 0.0))
        tr_pnl = float(res.get("trail_pnl", 0.0))
        be_pnl = float(res.get("be_pnl", 0.0))
        sl_pnl = float(res.get("sl_pnl", 0.0))
        max_d_dd = float(res.get("max_daily_dd_pct", 0.0))
        firm_d_lim = float(self.config.prop_firm_daily_limit_pct) if self.config.is_prop_firm_account else 5.0
        firm_t_lim = float(self.config.prop_firm_total_limit_pct) if self.config.is_prop_firm_account else 10.0
        prop_pass = (max_d_dd < firm_d_lim) and (float(res["max_dd_pct"]) < firm_t_lim)
        prop_tag = "✅Đạt Quỹ" if prop_pass else "⚠️Vượt DD Quỹ"

        self.kpi_compound.setText(
            f"${res['initial_capital']:,.0f} ➔ ${res['final_balance']:,.2f} ({sign}${res['net_profit']:,.2f} | {mult:.2f}x | {sign}{res['roi_pct']:.1f}%)"
        )
        self.kpi_winrate.setText(
            f"WR: {raw_wr:.1f}%➔{res['win_rate']:.1f}% | 🎯TP:{tp_c} • 📈Trail:{tr_c} • 🛡️BE:{be_c} • ❌SL:{sl_c} [{res.get('tf_mode', 'M15')}]"
        )
        self.kpi_winrate.setToolTip(
            f"Giải phẫu minh bạch {res['total_trades']} lệnh Backtest (BE +{self.config.breakeven_trigger_r:.2f}R | Trailing +{self.config.trailing_trigger_r:.2f}R):\n"
            f"• 🎯 Cán trọn Full TP (+{self.config.rr_ratio:.1f}R): {tp_c} lệnh ({res.get('tp_pct', 0):.1f}%) ➔ Lãi +${tp_pnl:,.2f}\n"
            f"• 📈 Chốt lãi Trailing Stop: {tr_c} lệnh ({res.get('trail_pct', 0):.1f}%) ➔ Lãi +${tr_pnl:,.2f}\n"
            f"• 🛡️ Khóa Hòa Vốn BE (+0.22R cứu lỗ): {be_c} lệnh ({res.get('be_pct', 0):.1f}%) ➔ +${be_pnl:,.2f}\n"
            f"• ⏱️ Đóng hết phiên: {tc_c} lệnh ➔ ${float(res.get('time_close_pnl', 0)):+,.2f}\n"
            f"• ❌ Chạm Stop Loss (-1.0R): {sl_c} lệnh ({res.get('sl_pct', 0):.1f}%) ➔ -${abs(sl_pnl):,.2f}\n"
            f"👉 Tổng tiền thắng chủ lực đến từ Full TP + Trailing (+${tp_pnl + tr_pnl:,.2f})!"
        )
        self.kpi_pf_dd.setText(
            f"PF: {raw_pf:.2f}➔{res['profit_factor']:.2f} | DD:{res['max_dd_pct']}% (Ngày:{max_d_dd:.1f}%) {prop_tag}"
        )
        self.kpi_pf_dd.setToolTip(
            f"Kiểm định độ an toàn Tài Khoản Quỹ (Prop Firm):\n"
            f"• Sụt giảm Ngày lớn nhất (Max Daily DD): {max_d_dd:.2f}% (Trần Quỹ: {firm_d_lim:.1f}%)\n"
            f"• Sụt giảm Tổng lớn nhất (Max Overall DD): {res['max_dd_pct']:.2f}% (Trần Quỹ: {firm_t_lim:.1f}%)\n"
            f"• Kết luận: {'✅ ĐẠT CHUẨN AN TOÀN TRADE QUỸ' if prop_pass else '⚠️ CẦN GIẢM RISK%/LỆNH KHI ĐÁNH QUỸ'}"
        )
        self.kpi_ai_gen.setText(
            f"Gen #{gen} | Chặn {res['ai_veto_count']} bẫy chỉ số ({veto_acc:.0f}% chuẩn | Cứu +{res['ai_saved_r']}R)"
        )
        self.kpi_ai_gen.setToolTip(
            f"Chi tiết AI Chặn Bẫy Chỉ Số ({veto_acc:.1f}% chuẩn):\n"
            f"• Chặn đúng lệnh Lỗ chạm SL (-1R): {v_hard} lệnh\n"
            f"• Chặn đúng Bẫy Giật Giả sập về Hòa Vốn BE: {v_fake} lệnh\n"
            f"• Bỏ qua riêng do Bảo Vệ Vốn Min-Lot (không tính vào bẫy chỉ số): {cap_skips} lệnh"
        )
        self._render_recommendation_box(res.get("recommendation"))

        p_parts = []
        for sym, st in res.get("pair_stats", {}).items():
            p_sign = "+" if st["pnl"] >= 0 else ""
            p_parts.append(f"{sym}: {st['w']}W/{st['l']}L ({p_sign}${st['pnl']:,.1f})")

        self.trades_group.setTitle(
            f"📋 NHẬT KÝ CHI TIẾT {res['total_trades']} LỆNH ({method_name.split('(')[0].strip()})"
        )
        summary_line = (
            f"🎯 Full TP: {tp_c} (+${tp_pnl:,.0f})  |  📈 Trailing: {tr_c} (+${tr_pnl:,.0f})  |  "
            f"🛡️ Hòa vốn BE: {be_c}  |  ❌ SL: {sl_c}  •  " + "   ".join(p_parts)
        )
        if hasattr(self, "lbl_trades_summary"):
            self.lbl_trades_summary.setText(summary_line)
            self.lbl_trades_summary.setToolTip(summary_line)

        if hasattr(self, "lbl_ai_stats"):
            self.lbl_ai_stats.setText(
                f"🧠 Siêu Tổ Hợp LightGBM + PyTorch Attention 18D (Gen #{gen})  |  Đã học: {res.get('ai_samples', 0):,} mẫu ({self.last_data_source})  |  "
                f"Chặn {res.get('ai_veto_count', 0)} bẫy (+{res.get('ai_saved_r', 0)}R)"
            )
            self._update_ai_command_center_widgets(
                veto_cnt=int(res.get("ai_veto_count", 0)),
                saved_r=float(res.get("ai_saved_r", 0.0)),
                override_rules=res.get("learned_rules") or None,
            )

        if not self.engine.connected:
            self.lbl_account.setText(
                f"Chế độ Backtest Lãi Kép ({label_period}): ${res['initial_capital']:,.0f} ➔ ${res['final_balance']:,.2f} ({mult:.2f}x)"
            )

        # Cập nhật bảng chi tiết lệnh tại chỗ và giữ nguyên thanh cuộn (Zero-Jump UI)
        trades = res["trades"]
        v_scroll = self.tbl_bt.verticalScrollBar().value()
        h_scroll = self.tbl_bt.horizontalScrollBar().value()
        cur_row = self.tbl_bt.currentRow()
        self.tbl_bt.setUpdatesEnabled(False)
        self.tbl_bt.setRowCount(len(trades))
        for idx, t in enumerate(trades):
            row_vals = [
                f"#{t['no']}",
                t["open_time"],
                t["close_time"],
                t["symbol"],
                t["type"],
                f"{t['lot']:.2f} lot",
                f"{t['entry']} ➔ {t['exit']}",
                f"{t['sl_pips']} p",
                t["outcome"],
                f"${t['pnl_usd']:+.2f}",
                f"${t['balance']:,.2f}  —  [{t['reasons']}]",
            ]
            color = QColor("#4ade80") if t["pnl_usd"] > 0 else QColor("#f87171")
            for c_idx, val in enumerate(row_vals):
                cell = self.tbl_bt.item(idx, c_idx)
                if cell is None:
                    cell = QTableWidgetItem(val)
                    cell.setTextAlignment(Qt.AlignCenter if c_idx < 10 else Qt.AlignLeft | Qt.AlignVCenter)
                    self.tbl_bt.setItem(idx, c_idx, cell)
                else:
                    cell.setText(val)
                cell.setForeground(color)

        if 0 <= cur_row < len(trades):
            self.tbl_bt.setCurrentCell(cur_row, 0)
        self.tbl_bt.setUpdatesEnabled(True)
        self.tbl_bt.verticalScrollBar().setValue(v_scroll)
        self.tbl_bt.horizontalScrollBar().setValue(h_scroll)

    # -------------------------------------------------------------------------
    # KẾT NỐI EXNESS MT5 & AUTO TRADE LÃI KÉP
    # -------------------------------------------------------------------------
    def toggle_connection(self):
        if not self.engine.connected:
            self.user_manually_disconnected = False
            self.save_ui_to_config()
            ok, _ = self.engine.connect()
            if ok:
                self._auto_sync_capital_if_needed()
                det_lbl = self.config.detected_broker_name or "MT5"
                self.lbl_conn_status.setText(f"🟢 ĐÃ KẾT NỐI: {det_lbl.upper()}")
                self.lbl_conn_status.setStyleSheet("font-size: 13px; font-weight: bold; color: #4ade80; border: none;")
                self.btn_connect.setText("🔌 Ngắt Kết Nối")
                self.auto_trading_enabled = bool(getattr(self.config, "auto_trade_enabled", False))
                self._sync_auto_trade_button_ui()
                self._load_config_to_ui()
                self.sync_all_data_and_ui(force_refresh=True)
                self.scan_timer.start(max(2, self.config.scan_interval_sec) * 1000)
                self._trigger_server_ping()
            else:
                QMessageBox.warning(
                    self,
                    "Chưa Kết Nối Được MetaTrader 5",
                    "Hãy mở phần mềm MetaTrader 5 (Quỹ FTMO / The5ers / FundedNext hoặc Sàn Exness / IC Markets...) và đăng nhập tài khoản trước khi kết nối!",
                )
        else:
            self.user_manually_disconnected = True
            self.auto_trading_enabled = False
            self._sync_auto_trade_button_ui()
            self.engine.disconnect()
            self.lbl_conn_status.setText("🟡 ĐÃ NGẮT KẾT NỐI MT5")
            self.btn_connect.setText("🔌 Kết Nối MT5")

    def fire_test_order_mt5(self):
        mat = self.auth_manager.get_feature_access_matrix()
        if not mat["active_valid"]:
            self.tabs.setCurrentIndex(3)
            QMessageBox.warning(
                self,
                "Tính Năng Đang Khóa Theo Gói Bản Quyền",
                f"{mat['badge_text']}\n\n{mat['summary_vn']}",
            )
            return
        if not self.engine.connected:
            ok, _ = self.engine.connect()
            if not ok:
                self.toggle_connection()
                return
        ok, msg = self.engine.send_test_order_mt5()
        self.on_timer_tick()
        if ok:
            QMessageBox.information(self, "Đã bắn lệnh trực tiếp lên Exness MT5", msg)
        else:
            QMessageBox.warning(self, "Thông báo từ Exness MT5", msg)

    def toggle_auto_trade(self):
        mat = self.auth_manager.get_feature_access_matrix()
        if not mat["active_valid"] or not self.engine.server_access_approved:
            self.tabs.setCurrentIndex(3)
            QMessageBox.warning(
                self,
                "Yêu Cầu Đăng Nhập / Gia Hạn Gói Bản Quyền",
                f"{mat['badge_text']}\n\n{mat['summary_vn']}",
            )
            return
        if not self.engine.connected:
            ok, _ = self.engine.connect()
            if not ok:
                self.toggle_connection()
                return
            self._auto_sync_capital_if_needed()
            self.lbl_conn_status.setText("🟢 ĐÃ KẾT NỐI EXNESS MT5")
            self.btn_connect.setText("🔌 Ngắt Kết Nối")
            self.scan_timer.start(max(2, self.config.scan_interval_sec) * 1000)

        # Kiểm tra giới hạn Gói Dùng Thử 7 Ngày (Chỉ cho phép chạy MT5 Demo, khóa MT5 Real cho tới khi gia hạn BASIC / PRO!)
        if not self.auto_trading_enabled and not mat["allow_auto_trade_real"]:
            sum_chk = self._last_summary_cache or self.engine.get_account_summary()
            if sum_chk:
                srv_u = str(sum_chk.get("server", "") or "").upper()
                is_demo_mt5 = (int(sum_chk.get("trade_mode", 2)) == 0) or any(k in srv_u for k in ("DEMO", "TRIAL", "PRACTICE"))
                if not is_demo_mt5:
                    self.tabs.setCurrentIndex(3)
                    QMessageBox.warning(
                        self,
                        "Gói Dùng Thử 7 Ngày Chỉ Mở Cho MT5 Demo",
                        "🎁 Gói Dùng Thử 7 Ngày (FREE) chỉ hỗ trợ Auto-Trade trên tài khoản MT5 Demo (Max 0.01 Lot).\n\n"
                        "👉 Vui lòng chuyển sang tài khoản MT5 Demo, hoặc bấm [🌐 Gia Hạn Gói BASIC / PRO Trên Web] để mở khóa giao dịch tài khoản MT5 Real (Tiền Thật)!",
                    )
                    return

        self.auto_trading_enabled = not self.auto_trading_enabled
        self.config.auto_trade_enabled = self.auto_trading_enabled
        self.config.save()
        self._sync_auto_trade_button_ui()
        if self.auto_trading_enabled:
            method_label = STRATEGY_METHODS.get(self.config.strategy_method, self.config.strategy_method)
            self.append_log(f"🚀 ĐÃ BẬT AUTO TRADE LÃI KÉP TRÊN EXNESS MT5 | Phương pháp: {method_label}")
            self._trigger_server_ping()
            self.on_timer_tick()
        else:
            self.append_log("⏸️ Đã tạm dừng tự động vào lệnh mới (Vẫn tiếp tục quét Radar và quản lý SL/TP lệnh đang mở).")
            self.on_timer_tick()
        self.update_live_heartbeat_banner()

    def panic_close_all(self):
        if not self.engine.connected:
            return
        ans = QMessageBox.question(
            self,
            "Xác nhận đóng toàn bộ lệnh",
            "Bạn có chắc chắn muốn đóng TẤT CẢ các lệnh đang mở trên MT5 ngay lập tức không?",
            QMessageBox.Yes | QMessageBox.No,
        )
        if ans == QMessageBox.Yes:
            self.engine.close_all_positions("Người dùng bấm nút Đóng Khẩn Cấp")
            self.on_timer_tick()

    def on_live_ai_action_clicked(self):
        if self._latest_recommendation and self._latest_recommendation.get("has_upgrade"):
            self.on_apply_recommendation_clicked()
            return
        if self.last_scan_rows_cache:
            best_row = max(
                self.last_scan_rows_cache,
                key=lambda r: (
                    1 if (r.get("direction") in ("BUY", "SELL") and r.get("approved")) else 0,
                    int(r.get("score", 0)),
                    float(r.get("est_winrate", 0.0)),
                ),
            )
            self.selected_scanner_symbol = best_row.get("symbol")
            self._render_scan_decision_report(self.last_scan_rows_cache)
            for r_i in range(self.tbl_scanner.rowCount()):
                it = self.tbl_scanner.item(r_i, 0)
                if it and it.text().strip() == self.selected_scanner_symbol:
                    self.tbl_scanner.selectRow(r_i)
                    break

    def _refresh_live_ai_advisor_banner(self):
        ai_st = self.engine.ai_engine.state if hasattr(self, "engine") and hasattr(self.engine, "ai_engine") else {}
        gen = int(ai_st.get("generation", 1))
        samples = int(ai_st.get("total_samples_learned", 0))
        lgb_on = bool(ai_st.get("lgbm_ready", False))
        pt_on = bool(ai_st.get("pytorch_ready", False))
        live_cnt = len(ai_st.get("learned_mt5_tickets", []) or [])

        if hasattr(self, "lbl_ai_core_badges"):
            lgb_tag = "<span style='color:#4ade80; font-weight:bold;'>🌲 LightGBM 280 Cây: BẬT</span>" if lgb_on else "<span style='color:#94a3b8;'>🌲 LightGBM: Chờ</span>"
            pt_tag = "<span style='color:#38bdf8; font-weight:bold;'>🧬 PyTorch 18D: BẬT</span>" if pt_on else "<span style='color:#94a3b8;'>🧬 PyTorch: Chờ</span>"
            self.lbl_ai_core_badges.setText(
                f"{lgb_tag} &nbsp;•&nbsp; {pt_tag} &nbsp;•&nbsp; "
                f"<span style='color:#fde047; font-weight:bold;'>Gen #{gen} ({samples:,} mẫu • {live_cnt} lệnh MT5)</span>"
            )

        rows = list(self.last_scan_rows_cache or [])
        has_cfg_up = bool(self._latest_recommendation and self._latest_recommendation.get("has_upgrade"))
        eff_thr = self._get_effective_min_score()

        ready_rows = [r for r in rows if r.get("direction") in ("BUY", "SELL") and r.get("approved", False)]
        vetoed_rows = [r for r in rows if r.get("technical_ready", r.get("direction") in ("BUY", "SELL")) and not r.get("approved", True)]

        mode = "SCAN"
        global_hint_html = "💡 <b>GỢI Ý AI:</b> Đang giám sát cấu trúc nến & dòng tiền VSA 18 chiều..."
        line1 = "🤖 <b style='color:#fde047;'>CỐ VẤN AI TRỰC TIẾP:</b> Chưa có dữ liệu quét cho danh mục hiện tại."

        if ready_rows:
            mode = "READY"
            b = max(ready_rows, key=lambda x: (int(x.get("score", 0)), float(x.get("est_winrate", 0.0))))
            cta = (
                "Auto Trade đang BẬT — AI tự động kiểm tra khớp lệnh an toàn!"
                if self.auto_trading_enabled and self.engine.connected
                else (
                    "Hãy bấm [▶️ BẬT AUTO TRADE] góc trên phải để AI tự vào lệnh!"
                    if self.engine.connected
                    else "Hãy bấm [🔌 Kết Nối MT5] góc trên để AI giao dịch trực tiếp!"
                )
            )
            rm = float(b.get("ai_risk_mult", 1.0))
            line1 = (
                f"🔥 <b style='color:#4ade80;'>GỢI Ý AI — CƠ HỘI ĐẠT CHUẨN VÀO LỆNH:</b> "
                f"<span style='background-color:#065f46; color:#fef08a; padding:2px 8px; border-radius:4px; font-weight:bold;'>"
                f"{b['symbol']} {b['direction']} #{b.get('entry_tf', 'M15')}</span> &nbsp;•&nbsp; "
                f"Điểm AI: <b style='color:#4ade80;'>{b['score']}/100</b> &nbsp;•&nbsp; "
                f"Xác suất thắng AI: <b style='color:#4ade80;'>{b.get('est_winrate', 50.0):.1f}%</b> "
                f"(Hệ số vốn AI: {rm:.2f}x ➔ {b['lot']} lot | SL {b['sl_pips']}p / TP {b['tp_pips']}p)<br>"
                f"👉 <b style='color:#fde047;'>KHUYẾN NGHỊ HÀNH ĐỘNG:</b> {cta}"
            )
            global_hint_html = (
                f"🔥 <b>TÍN HIỆU AI ĐẠT CHUẨN:</b> <b style='color:#4ade80;'>{b['symbol']} {b['direction']}</b> "
                f"({b['score']}/100 • AI Win ~{b.get('est_winrate', 50.0):.1f}%) — {cta}"
            )
        elif vetoed_rows:
            mode = "VETO"
            v = max(vetoed_rows, key=lambda x: int(x.get("score", 0)))
            ai_why = v.get("ai_note") or (v.get("ai_failed_factors") or ["Phát hiện bẫy chỉ số / dòng tiền ngược"])[0]
            ai_why_short = str(ai_why).replace("🛑", "").replace("🛡️", "").strip()[:105]
            cand_d = v.get("direction") or v.get("candidate_direction", "")
            line1 = (
                f"🛡️ <b style='color:#fb923c;'>CẢNH BÁO AI — VỪA CHẶN BẪY THỊ TRƯỜNG:</b> "
                f"<span style='background-color:#7c2d12; color:#fde047; padding:2px 8px; border-radius:4px; font-weight:bold;'>"
                f"{v['symbol']} {cand_d}</span> đạt tín hiệu kỹ thuật thô nhưng bị AI từ chối: "
                f"<b style='color:#fed7aa;'>{ai_why_short}</b><br>"
                f"👉 <b style='color:#fde047;'>GỢI Ý TỪ AI:</b> Tuyệt đối không FOMO vào lệnh tay ngược cảnh báo AI — Đứng ngoài bảo vệ vốn!"
            )
            global_hint_html = (
                f"🛡️ <b>AI VỪA CHẶN BẪY:</b> <b style='color:#fb923c;'>{v['symbol']} {cand_d}</b> "
                f"({ai_why_short[:68]}) ➔ Đứng ngoài giữ vốn!"
            )
        elif rows:
            b = max(rows, key=lambda x: (int(x.get("score", 0)), float(x.get("est_winrate", 0.0))))
            cand_d = b.get("candidate_direction", "BUY")
            miss_list = list(b.get("failed_factors") or [])
            miss_txt = str(miss_list[0])[:88] if miss_list else "Đang chờ nến đóng xác nhận xung lực"
            line1 = (
                f"🔭 <b style='color:#c084fc;'>GỢI Ý QUAN SÁT TỪ CỐ VẤN AI:</b> "
                f"Cặp tiềm năng số #1 hiện tại là <span style='background-color:#3b0764; color:#fde047; padding:2px 8px; border-radius:4px; font-weight:bold;'>"
                f"{b['symbol']} (Nghiêng {cand_d})</span> &nbsp;•&nbsp; "
                f"Điểm AI & KT: <b>{b['score']}/{eff_thr}</b> &nbsp;•&nbsp; "
                f"Dự báo Win AI: <b style='color:#38bdf8;'>{b.get('est_winrate', 50.0):.1f}%</b><br>"
                f"👉 <b style='color:#fde047;'>GỢI Ý HÀNH ĐỘNG:</b> Kiên nhẫn chờ đủ ngưỡng &ge; {eff_thr}đ (Còn thiếu: <i>{miss_txt}</i>)"
            )
            global_hint_html = (
                f"🤖 <b>GỢI Ý CỐ VẤN AI:</b> Theo dõi <b style='color:#fde047;'>{b['symbol']} ({cand_d})</b> "
                f"({b['score']}/{eff_thr}đ • AI Win ~{b.get('est_winrate', 50.0):.1f}%) — Chờ nến xác nhận!"
            )

        extra_lines = []
        live_tactics = list(getattr(self.engine, "live_position_tactics", []) or [])
        if live_tactics:
            lt0 = live_tactics[0]
            extra_lines.append(
                f"⚡ <b style='color:#38bdf8;'>Gợi ý AI cho lệnh đang mở:</b> {lt0.get('tactic_short', '')}"
            )
        else:
            now_ts = datetime.datetime.now().timestamp()
            if hasattr(self.engine, "ai_engine"):
                for sym_k in (self.engine.ai_engine.state.get("symbol_next_tactics", {}) or {}).keys():
                    act = self.engine.ai_engine.get_active_symbol_tactic(sym_k, now_ts)
                    if act:
                        extra_lines.append(
                            f"🩺 <b style='color:#f472b6;'>Chiến thuật AI tự sửa sai trên {sym_k}:</b> {str(act.get('next_plan_vn', ''))[:110]}"
                        )
                        break

        if has_cfg_up:
            sug = self._latest_recommendation.get("suggested_config", {})
            diff_short = self._build_ai_upgrade_diff_chips_html(sug).replace("<br>👉 ", "")
            if diff_short:
                extra_lines.append(f"🔔 {diff_short}")
            else:
                extra_lines.append(
                    "🔔 <b style='color:#fde047;'>GỢI Ý NÂNG CẤP TỪ BACKTEST AI:</b> Đã tìm thấy bộ cấu hình tối ưu hơn — Bấm nút bên phải để áp dụng ngay!"
                )
            global_hint_html = (
                "🔔 <b style='color:#fde047;'>AI CÓ GỢI Ý TỐI ƯU CẤU HÌNH MỚI!</b> "
                "Đã tìm thấy bộ thông số hiệu quả hơn cho tài khoản ➔ Bấm <b>[✨ Áp Dụng Gợi Ý AI]</b> ngay!"
            )

        if hasattr(self, "lbl_global_ai_hint"):
            if has_cfg_up:
                self._set_stylesheet_if_changed(
                    self.lbl_global_ai_hint,
                    "background-color: #451a03; color: #fde047; border: 1px solid #fbbf24; "
                    "border-radius: 5px; padding: 3px 10px; font-size: 12px;",
                )
            elif mode == "READY":
                self._set_stylesheet_if_changed(
                    self.lbl_global_ai_hint,
                    "background-color: #052e16; color: #a7f3d0; border: 1px solid #22c55e; "
                    "border-radius: 5px; padding: 3px 10px; font-size: 12px;",
                )
            else:
                self._set_stylesheet_if_changed(
                    self.lbl_global_ai_hint,
                    "background-color: #261c4a; color: #fde047; border: 1px solid #a855f7; "
                    "border-radius: 5px; padding: 3px 10px; font-size: 12px;",
                )
            self._set_text_if_changed(self.lbl_global_ai_hint, global_hint_html)

        if not hasattr(self, "live_ai_advisor_frame"):
            return

        self._live_ai_banner_mode = mode
        full_html = line1 + ("<br>" + " &nbsp;|&nbsp; ".join(extra_lines) if extra_lines else "")
        self._set_text_if_changed(self.lbl_live_ai_advice, full_html)

        if mode == "READY":
            self._set_stylesheet_if_changed(
                self.live_ai_advisor_frame,
                "QFrame { background-color: #052e16; border: 2px solid #22c55e; border-radius: 9px; padding: 5px 10px; }",
            )
            self._set_text_if_changed(self.lbl_live_ai_badge, "🔥 AI KHUYẾN NGHỊ\nĐỦ CHUẨN VÀO!")
            self._set_stylesheet_if_changed(
                self.lbl_live_ai_badge,
                "background-color: #065f46; color: #fde047; border: 1px solid #4ade80; "
                "border-radius: 7px; padding: 6px 8px; font-size: 12px; font-weight: bold;",
            )
        elif mode == "VETO":
            self._set_stylesheet_if_changed(
                self.live_ai_advisor_frame,
                "QFrame { background-color: #2c1206; border: 2px solid #f97316; border-radius: 9px; padding: 5px 10px; }",
            )
            self._set_text_if_changed(self.lbl_live_ai_badge, "🛡️ AI CHẶN BẪY\nBẢO VỆ VỐN!")
            self._set_stylesheet_if_changed(
                self.lbl_live_ai_badge,
                "background-color: #9a3412; color: #fef08a; border: 1px solid #fb923c; "
                "border-radius: 7px; padding: 6px 8px; font-size: 12px; font-weight: bold;",
            )
        else:
            bd_col = "#fbbf24" if has_cfg_up else "#8b5cf6"
            bg_col = "#241a06" if has_cfg_up else "#171130"
            self._set_stylesheet_if_changed(
                self.live_ai_advisor_frame,
                f"QFrame {{ background-color: {bg_col}; border: 2px solid {bd_col}; border-radius: 9px; padding: 5px 10px; }}",
            )
            self._set_text_if_changed(
                self.lbl_live_ai_badge,
                "🔔 CÓ GỢI Ý AI\nCẤU HÌNH MỚI!" if has_cfg_up else "🤖 CỐ VẤN AI LIVE\n⚡ GỢI Ý TRỰC TIẾP",
            )
            self._set_stylesheet_if_changed(
                self.lbl_live_ai_badge,
                "background-color: #78350f; color: #fde047; border: 1px solid #fbbf24; border-radius: 7px; padding: 6px 8px; font-size: 12px; font-weight: bold;"
                if has_cfg_up
                else "background-color: #4c1d95; color: #fde047; border: 1px solid #c084fc; border-radius: 7px; padding: 6px 8px; font-size: 12px; font-weight: bold;",
            )

        if has_cfg_up:
            self.btn_live_ai_action.setText("✨ Áp Dụng Gợi Ý Cấu Hình AI")
            self._set_stylesheet_if_changed(
                self.btn_live_ai_action,
                "background-color: #d97706; color: #ffffff; font-weight: bold; font-size: 12px; "
                "padding: 9px 14px; border-radius: 7px; border: 2px solid #fde047;",
            )
        else:
            self.btn_live_ai_action.setText("📌 Ghim Phân Tích AI Top #1")
            self._set_stylesheet_if_changed(
                self.btn_live_ai_action,
                "background-color: #6d28d9; color: #fde047; font-weight: bold; font-size: 12px; "
                "padding: 9px 14px; border-radius: 7px; border: 1px solid #c084fc;",
            )

    def _pulse_ai_suggestion_highlights(self):
        """
        Giữ viền nổi bật sắc nét theo trạng thái nhưng KHÔNG gọi lại setStyleSheet mỗi giây lên QFrame cha
        (loại bỏ 100% chi phí re-parse QSS & vẽ lại toàn khung gây giật trên máy cấu hình yếu / VPS RDP).
        """
        has_up = bool(self._latest_recommendation and self._latest_recommendation.get("has_upgrade"))
        if has_up and hasattr(self, "rec_frame"):
            grade = str(self._latest_recommendation.get("grade", "GOOD")).upper()
            bg = "#3b0a0a" if grade == "CAUTION" else "#2b1c04"
            bd = "#fde047" if grade != "CAUTION" else "#f87171"
            self._set_stylesheet_if_changed(
                self.rec_frame,
                f"QFrame {{ background-color: {bg}; border: 2px solid {bd}; border-radius: 9px; padding: 4px 10px; }}",
            )

    def update_live_heartbeat_banner(self):
        """Cập nhật thanh nhịp tim siêu nhẹ (0ms CSS re-parse; tự nghỉ khi cửa sổ thu nhỏ Minimize)"""
        if not hasattr(self, "lbl_heartbeat_status"):
            return
        if self.isMinimized() or not self.isVisible():
            return
        self.heartbeat_pulse_toggle = not self.heartbeat_pulse_toggle
        self._pulse_ai_suggestion_highlights()
        interval_s = max(2, int(self.config.scan_interval_sec))

        if not self.engine.connected:
            dot = "🟡" if self.heartbeat_pulse_toggle else "⚪"
            self._set_stylesheet_if_changed(
                self.heartbeat_frame,
                "background-color: #1e1b4b; border: 1px solid #6366f1; border-radius: 6px; padding: 3px 10px;",
            )
            self._set_stylesheet_if_changed(
                self.lbl_heartbeat_status,
                "font-size: 12px; font-weight: bold; color: #a5b4fc; border: none;",
            )
            self._set_text_if_changed(
                self.lbl_heartbeat_status,
                f"{dot} CHẾ ĐỘ OFFLINE / BACKTEST — Chưa kết nối MT5 (Bấm [🔌 Kết Nối MT5] góc trên để quét nến trực tiếp)",
            )
            return

        elapsed = max(0.0, time.time() - float(getattr(self.engine, "last_scan_ts", 0.0)))
        remain_s = max(0, int(round(interval_s - (elapsed % interval_s))))
        cyc = int(getattr(self.engine, "scan_cycle_count", 0))
        sync_str = getattr(self.engine, "last_sync_time_str", "--:--:--")

        top_hint = ""
        if self.last_scan_rows_cache:
            ready_rows = [
                r for r in self.last_scan_rows_cache
                if r.get("direction") in ("BUY", "SELL") and r.get("approved", False)
            ]
            if ready_rows:
                best_r = max(ready_rows, key=lambda x: x.get("score", 0))
                short_st = str(best_r.get("status", "")).split("➔")[0].strip()
                wr_txt = f" | Win ~{best_r.get('est_winrate', 50.0):.1f}%"
                top_hint = f"  |  🎯 Tín hiệu đạt chuẩn: {best_r['symbol']} {best_r['direction']} ({best_r['score']}/100{wr_txt}) ➔ {short_st[:52]}"
            else:
                best_r = max(self.last_scan_rows_cache, key=lambda x: x.get("score", 0))
                short_st = str(best_r.get("status", "")).split("[")[0].strip()
                wr_txt = f" | Win ~{best_r.get('est_winrate', 45.0):.1f}%"
                top_hint = f"  |  🔍 Cao nhất: {best_r['symbol']} ({best_r['score']}/100{wr_txt}) — {short_st[:48]}"

        if self.auto_trading_enabled:
            dot = "🟢" if self.heartbeat_pulse_toggle else "✨"
            self._set_stylesheet_if_changed(
                self.heartbeat_frame,
                "background-color: #052e16; border: 1px solid #22c55e; border-radius: 6px; padding: 3px 10px;",
            )
            self._set_stylesheet_if_changed(
                self.lbl_heartbeat_status,
                "font-size: 12px; font-weight: bold; color: #4ade80; border: none;",
            )
            self._set_text_if_changed(
                self.lbl_heartbeat_status,
                f"{dot} ĐANG QUÉT LIVE #{cyc} (Quét tiếp sau {remain_s}s • Lúc {sync_str})  |  "
                f"🚀 AUTO TRADE: ĐANG BẬT — Sẵn sàng tự vào lệnh (Đang mở: {self.last_open_positions_count}/{self.config.max_open_trades})"
                f"{top_hint}",
            )
        else:
            dot = "🟠" if self.heartbeat_pulse_toggle else "⏸️"
            self._set_stylesheet_if_changed(
                self.heartbeat_frame,
                "background-color: #2e1d05; border: 1px solid #f59e0b; border-radius: 6px; padding: 3px 10px;",
            )
            self._set_stylesheet_if_changed(
                self.lbl_heartbeat_status,
                "font-size: 12px; font-weight: bold; color: #fbbf24; border: none;",
            )
            self._set_text_if_changed(
                self.lbl_heartbeat_status,
                f"{dot} ĐANG QUÉT RADAR #{cyc} (Quét tiếp sau {remain_s}s • Lúc {sync_str})  |  "
                f"⚠️ AUTO TRADE ĐANG TẮT — Hãy bấm nút [▶️ BẬT AUTO TRADE] góc trên phải để cho phép vào lệnh!"
                f"{top_hint}",
            )

    def on_scanner_row_clicked(self, row, _col):
        item = self.tbl_scanner.item(row, 0)
        if item:
            self.selected_scanner_symbol = item.text().strip()
            self._render_scan_decision_report(self.last_scan_rows_cache, force_refresh_text=True)

    def _render_scan_decision_report(self, rows, force_refresh_text: bool = False):
        if not hasattr(self, "txt_scan_report"):
            return
        if not rows:
            self._last_scan_report_body = ""
            self._set_text_preserve_scroll(self.txt_scan_report, "Chưa có dữ liệu quét cho các cặp tiền đã chọn.")
            return

        now_str = datetime.datetime.now().strftime("%H:%M:%S %d/%m/%Y")
        mode_str = "EXNESS MT5 LIVE" if self.engine.connected else "CHẾ ĐỘ OFFLINE (Chưa kết nối MT5)"
        auto_str = "ĐANG BẬT 🚀" if self.auto_trading_enabled else "ĐANG TẮT ⏸️"

        ordered_rows = sorted(
            rows,
            key=lambda r: (
                1 if self.selected_scanner_symbol and r.get("symbol") == self.selected_scanner_symbol else 0,
                1 if r.get("can_enter") else 0,
                1 if r.get("direction") in ("BUY", "SELL") else 0,
                int(r.get("score", 0)),
                float(r.get("est_winrate", 0.0)),
            ),
            reverse=True,
        )

        blocks = [
            f"🕒 CẬP NHẬT PHÂN TÍCH LÚC {now_str}  |  Nguồn: {mode_str}  |  Auto Trade: {auto_str}  |  Tổng số cặp: {len(ordered_rows)}"
        ]

        # 1. Phân tích Chart Live & Chiến thuật liên tục cho các lệnh ĐANG CHẠY
        live_tactics = list(getattr(self.engine, "live_position_tactics", []) or [])
        if live_tactics:
            pos_lines = ["═══ ⚡ PHÂN TÍCH CHART & CHIẾN THUẬT LIÊN TỤC (LỆNH ĐANG CHẠY) ═══"]
            for lt in live_tactics:
                rep_lt = lt.get("detail_report", "")
                if rep_lt:
                    pos_lines.append(rep_lt)
            blocks.append("\n".join(pos_lines))

        # 2. Giải phẫu lệnh thua gần nhất & Chiến lược khắc phục đang áp dụng cho lần sau
        now_ts = datetime.datetime.now().timestamp()
        active_tactic_rows = []
        if hasattr(self.engine, "ai_engine"):
            for sym_k in (self.engine.ai_engine.state.get("symbol_next_tactics", {}) or {}).keys():
                act = self.engine.ai_engine.get_active_symbol_tactic(sym_k, now_ts)
                if act:
                    rem_m = max(1, int((float(act.get("expires_ts", now_ts)) - now_ts) // 60))
                    active_tactic_rows.append(
                        f"🎯 {sym_k} (đang áp dụng — còn {rem_m}p | sau lệnh #{act.get('source_ticket')} {act.get('cause_title')}): {act.get('next_plan_vn')}"
                    )
            recent_losses = self.engine.ai_engine.get_recent_loss_autopsies(limit=3)
            if active_tactic_rows or recent_losses:
                loss_lines = ["═══ 🩺 PHÂN TÍCH LỆNH THUA GẦN NHẤT & CHIẾN LƯỢC CHO LẦN SAU ═══"]
                for row_t in active_tactic_rows:
                    loss_lines.append(row_t)
                for au in recent_losses:
                    causes_str = " ; ".join(au.get("root_causes", [])[:2])
                    loss_lines.append(
                        f"• [{au.get('time_str', '')}] #{au.get('ticket')} {au.get('symbol')} {au.get('direction')} "
                        f"(${float(au.get('pnl', 0.0)):+.2f} | {float(au.get('r_mult', 0.0)):+.2f}R | Đỉnh lãi MFE +{float(au.get('mfe_r', 0.0)):.2f}R)\n"
                        f"   ❌ Vì sao thua: {causes_str}\n"
                        f"   ✅ Chiến lược lần sau: {au.get('next_strategy_vn', '')}"
                    )
                blocks.append("\n".join(loss_lines))

        if self.selected_scanner_symbol:
            blocks.append(f"📌 Đang ghim cặp [{self.selected_scanner_symbol}] lên đầu (Click cặp khác trên Radar để đổi)")

        blocks.append("═══ 📡 PHÂN TÍCH CHỈ SỐ & ĐIỀU KIỆN VÀO LỆNH RADAR ═══")

        for r in ordered_rows:
            rep = r.get("diagnostic_report", "")
            if rep:
                blocks.append(rep)
            else:
                blocks.append(
                    f"📌 {r.get('symbol')}: {r.get('decision_label', r.get('status'))} | "
                    f"Điểm {r.get('score')}/100 | Win ~{r.get('est_winrate', 50.0):.1f}%"
                )

        body_only = f"{mode_str}|{auto_str}|" + "\n\n".join(blocks[1:])
        if not force_refresh_text and body_only == self._last_scan_report_body:
            return
        self._last_scan_report_body = body_only
        self._set_text_preserve_scroll(self.txt_scan_report, "\n\n".join(blocks))

    def _on_active_tab_changed(self, tab_idx: int):
        """Khi người dùng mở sang Tab 2 (Live MT5), đồng bộ tức thì bảng Radar & Lệnh Mở đã được quét ngầm"""
        if tab_idx == 1:
            if self._tab2_positions_dirty:
                self._tab2_positions_dirty = False
                self._populate_positions_table(self._last_positions_cache)
            if self._tab2_scanner_dirty:
                self._tab2_scanner_dirty = False
                self._populate_scanner_table(self.last_scan_rows_cache)
                self._render_scan_decision_report(self.last_scan_rows_cache, force_refresh_text=False)

    def on_manual_inspect_all(self):
        """Chạy kiểm tra toàn bộ chỉ số, trend, AI, tin tức, vốn & MT5 Algo trên luồng ngầm không làm đơ UI."""
        self.append_log("🔍 Đang thực hiện kiểm tra chuyên sâu toàn bộ chỉ số, Trend, AI & điều kiện vào lệnh cho mọi cặp...")
        self.on_timer_tick(force_full_report=True, allow_network_fetch=True)

    def on_timer_tick(self, force_full_report: bool = False, allow_network_fetch: bool = False):
        if self._live_scan_worker is not None and self._live_scan_worker.isRunning():
            if force_full_report:
                self._pending_manual_inspect = True
            return

        # Trên máy yếu: Nếu đang dồn CPU chạy Backtest ở Tab 1 và chưa bật Auto Trade / chưa có lệnh mở,
        # tạm nhường nhịp quét Radar ngầm để Backtest hoàn thành nhanh nhất và giao diện mượt 100%!
        if (
            self._low_spec_mode
            and not force_full_report
            and self._bt_worker is not None
            and self._bt_worker.isRunning()
            and not self.auto_trading_enabled
            and self.last_open_positions_count == 0
        ):
            return

        self._live_scan_worker = LiveScanWorker(
            engine=self.engine,
            config=self.config,
            symbols_snapshot=list(self.config.symbols),
            auto_execute=bool(self.auto_trading_enabled),
            user_manually_disconnected=bool(self.user_manually_disconnected),
            log_full_report=bool(force_full_report),
            allow_network_fetch=bool(allow_network_fetch),
        )
        self._live_scan_worker.finished_signal.connect(self._on_live_scan_finished)
        self._live_scan_worker.start()

    def _on_live_scan_finished(self, payload: dict):
        if not isinstance(payload, dict):
            return

        log_full = bool(payload.get("log_full_report", False))
        if payload.get("newly_connected"):
            self._auto_sync_capital_if_needed()
            det_lbl = self.config.detected_broker_name or "MT5"
            self._set_text_if_changed(self.lbl_conn_status, f"🟢 ĐÃ KẾT NỐI: {det_lbl.upper()}")
            self._set_stylesheet_if_changed(
                self.lbl_conn_status,
                "font-size: 13px; font-weight: bold; color: #4ade80; border: none;",
            )
            self.btn_connect.setText("🔌 Ngắt Kết Nối")
            self.auto_trading_enabled = bool(getattr(self.config, "auto_trade_enabled", False))
            self._sync_auto_trade_button_ui()
            self._load_config_to_ui()
            self.scan_timer.start(max(2, int(self.config.scan_interval_sec)) * 1000)
            self.tabs.setCurrentIndex(1)
            self.append_log(f"🔄 Đã tự động kết nối MT5 [{det_lbl}] & khôi phục trạng thái giao dịch thành công!")

        if not payload.get("connected"):
            self._last_summary_cache = None
            if payload.get("lost_connection"):
                self._set_text_if_changed(self.lbl_conn_status, "🟡 ĐANG TỰ KẾT NỐI LẠI MT5...")
                self.update_live_heartbeat_banner()
            else:
                self._refresh_live_prop_guard_banner(None)
                rows = list(payload.get("scan_rows") or [])
                self.last_scan_rows_cache = rows
                if log_full and rows:
                    lines = ["📋 [BÁO CÁO KIỂM TRA OFFLINE TOÀN DIỆN]:"]
                    for row in rows:
                        top_fail = row["failed_factors"][0] if row.get("failed_factors") else "Đủ chuẩn kỹ thuật"
                        lines.append(
                            f"   • {row['symbol']} [{row.get('entry_tf', 'M15')}]: {row.get('decision_label', row.get('status'))} | "
                            f"Trend={row['h1_trend']} | ADX={row['adx']} | RSI={row['rsi']} | "
                            f"Điểm={row['score']}/100 | Win Dự Kiến={row.get('est_winrate', 50.0):.1f}% | Lý do: {top_fail}"
                        )
                    self.append_log("\n".join(lines))
                if self.tabs.currentIndex() == 1 or log_full:
                    self._tab2_scanner_dirty = False
                    self._populate_scanner_table(rows)
                    self._render_scan_decision_report(rows, force_refresh_text=log_full)
                else:
                    self._tab2_scanner_dirty = True
                    self._refresh_live_ai_advisor_banner()
                self.update_live_heartbeat_banner()

            if self._pending_manual_inspect:
                self._pending_manual_inspect = False
                QTimer.singleShot(50, lambda: self.on_timer_tick(force_full_report=True, allow_network_fetch=True))
            return

        now_str = str(payload.get("now_str") or datetime.datetime.now().strftime("%H:%M:%S"))
        summary = payload.get("summary")
        if summary:
            self._last_summary_cache = dict(summary)
            if getattr(self.engine, "account_or_capital_changed_flag", False):
                self.engine.account_or_capital_changed_flag = False
                self._load_config_to_ui()
                if hasattr(self, "_update_strategy_badge"):
                    self._update_strategy_badge()
            det_short = summary.get("detected_broker") or summary["server"]
            self._set_text_if_changed(self.lbl_conn_status, f"🟢 {str(det_short).upper()}")
            algo_tag = "Algo MT5: BẬT ✅" if summary.get("algo_ready", summary.get("trade_expert")) else "Algo MT5: TẮT ⚠️"
            pnl_sign = "+" if summary["profit"] >= 0 else ""
            self._set_text_if_changed(
                self.lbl_account,
                f"TK #{summary['login']} ({det_short}) | Balance: ${summary['balance']:,.2f} | "
                f"Equity: ${summary['equity']:,.2f} ({pnl_sign}${summary['profit']:,.2f}) | {algo_tag}",
            )
            self._set_text_if_changed(
                self.lbl_live_equity,
                f"💰 Balance: ${summary['balance']:,.2f}  |  Equity: ${summary['equity']:,.2f} ({pnl_sign}${summary['profit']:,.2f})  |  "
                f"Lỗ ngày: {summary['daily_dd_pct']:.2f}% / Phanh {self.config.max_daily_dd_pct:.1f}%  |  Đồng bộ: {now_str}",
            )
            self._refresh_live_prop_guard_banner(summary)

        positions = list(payload.get("positions") or [])
        self._last_positions_cache = positions
        self.last_open_positions_count = len(positions)

        scan_rows = list(payload.get("scan_rows") or [])
        self.last_scan_rows_cache = scan_rows
        cyc = int(payload.get("cycle") or getattr(self.engine, "scan_cycle_count", 0))
        eff_thr = self._get_effective_min_score()
        sens_short = SENSITIVITY_MODES.get(
            getattr(self.config, "sensitivity_mode", "BALANCED_SNIPER"), "⚖️ Cân Bằng"
        ).split("(")[0].strip()
        mode_tag = "🚀 AUTO: BẬT" if self.auto_trading_enabled else "⏸️ CHỈ QUÉT RADAR"
        self.scanner_group.setTitle(
            f"📡 RADAR TRỰC TIẾP — Chu kỳ #{cyc} ({now_str}) | {mode_tag} | {sens_short} (≥{eff_thr}đ)"
        )

        if self.tabs.currentIndex() == 1 or log_full:
            self._tab2_positions_dirty = False
            self._tab2_scanner_dirty = False
            self._populate_positions_table(positions)
            self._populate_scanner_table(scan_rows)
            self._render_scan_decision_report(scan_rows, force_refresh_text=log_full)
        else:
            self._tab2_positions_dirty = True
            self._tab2_scanner_dirty = True
            self._refresh_live_ai_advisor_banner()

        self.update_live_heartbeat_banner()

        if self._pending_manual_inspect:
            self._pending_manual_inspect = False
            QTimer.singleShot(50, lambda: self.on_timer_tick(force_full_report=True, allow_network_fetch=True))

    def _populate_scanner_table(self, rows):
        v_scroll = self.tbl_scanner.verticalScrollBar().value()
        cur_row = self.tbl_scanner.currentRow()
        self.tbl_scanner.setUpdatesEnabled(False)

        if self.tbl_scanner.rowCount() != len(rows):
            self.tbl_scanner.setRowCount(len(rows))

        for r_idx, item in enumerate(rows):
            st_txt = str(item.get("status", ""))
            est_wr = float(item.get("est_winrate", 50.0))
            tip_txt = item.get("diagnostic_report", "")
            tech_rdy = bool(item.get("technical_ready", item.get("direction") in ("BUY", "SELL")))
            ai_ok = bool(item.get("approved", True))
            if tech_rdy and ai_ok and not st_txt.startswith("✅"):
                verdict_col = f"🔥 [AI KHUYẾN NGHỊ] {st_txt}  •  {item['reasons']}"
            elif tech_rdy and not ai_ok:
                verdict_col = f"🛡️ [AI CHẶN BẪY] {st_txt}  •  {item['reasons']}"
            else:
                verdict_col = f"{st_txt}  •  {item['reasons']}"
            row_bg = (
                QColor("#072a1d")
                if (tech_rdy and ai_ok)
                else (QColor("#2c1507") if (tech_rdy and not ai_ok) else QColor("#1e293b" if r_idx % 2 == 0 else "#172033"))
            )
            vals = [
                item["symbol"],
                str(item["price"]),
                f"{item['spread_pips']} p",
                item["h1_trend"],
                str(item["adx"]),
                str(item["rsi"]),
                f"{item['score']} / 100",
                f"🧠 {est_wr:.1f}%",
                f"SL {item['sl_pips']}p / TP {item['tp_pips']}p",
                f"{item['lot']} lot",
                verdict_col,
            ]
            for c_idx, text in enumerate(vals):
                cell = self.tbl_scanner.item(r_idx, c_idx)
                if cell is None:
                    cell = QTableWidgetItem(text)
                    cell.setTextAlignment(Qt.AlignCenter if c_idx < 10 else Qt.AlignLeft | Qt.AlignVCenter)
                    self.tbl_scanner.setItem(r_idx, c_idx, cell)
                else:
                    cell.setText(text)
                cell.setBackground(row_bg)
                if tip_txt:
                    cell.setToolTip(tip_txt)

                if c_idx == 3:
                    if item["h1_trend"] == "BULLISH":
                        cell.setForeground(QColor("#4ade80"))
                    elif item["h1_trend"] == "BEARISH":
                        cell.setForeground(QColor("#f87171"))
                    else:
                        cell.setForeground(QColor("#f8fafc"))
                elif c_idx == 6:
                    eff_thr = self._get_effective_min_score()
                    if item.get("direction") in ("BUY", "SELL") and item.get("approved", True) and item["score"] >= eff_thr:
                        cell.setForeground(QColor("#4ade80"))
                    elif item["score"] >= eff_thr:
                        cell.setForeground(QColor("#fbbf24"))
                    else:
                        cell.setForeground(QColor("#f8fafc"))
                elif c_idx == 7:
                    if est_wr >= 56.0:
                        cell.setForeground(QColor("#4ade80"))
                    elif est_wr >= 45.0:
                        cell.setForeground(QColor("#fbbf24"))
                    else:
                        cell.setForeground(QColor("#f87171"))
                elif c_idx == 10:
                    if st_txt.startswith("✅"):
                        cell.setForeground(QColor("#4ade80"))
                    elif st_txt.startswith("⏸️ CHỜ BẬT AUTO TRADE"):
                        cell.setForeground(QColor("#fbbf24"))
                    elif st_txt.startswith(("🛑", "🛡️", "⚠️", "📰")):
                        cell.setForeground(QColor("#fb923c"))
                    elif st_txt.startswith("⏳"):
                        cell.setForeground(QColor("#38bdf8"))
                    else:
                        cell.setForeground(QColor("#cbd5e1"))

        h_scroll = self.tbl_scanner.horizontalScrollBar().value()
        if 0 <= cur_row < len(rows):
            self.tbl_scanner.setCurrentCell(cur_row, 0)
        self.tbl_scanner.setUpdatesEnabled(True)
        self.tbl_scanner.verticalScrollBar().setValue(v_scroll)
        self.tbl_scanner.horizontalScrollBar().setValue(h_scroll)
        self._refresh_live_ai_advisor_banner()

    def _populate_positions_table(self, positions):
        v_scroll = self.tbl_positions.verticalScrollBar().value()
        cur_row = self.tbl_positions.currentRow()
        self.tbl_positions.setUpdatesEnabled(False)

        if self.tbl_positions.rowCount() != len(positions):
            self.tbl_positions.setRowCount(len(positions))

        for r_idx, pos in enumerate(positions):
            tactic_txt = str(pos.get("tactic_short", "Đang phân tích chart..."))
            tactic_code = str(pos.get("tactic_code", "NORMAL_HOLD"))
            tip_txt = str(pos.get("detail_report", ""))
            vals = [
                str(pos["ticket"]),
                pos["symbol"],
                pos["type"],
                f"{pos['volume']} lot",
                str(pos["price_open"]),
                str(pos["price_current"]),
                str(pos["sl"]),
                str(pos["tp"]),
                f"{pos['r_multiple']:+.2f} R",
                f"${pos['profit']:+.2f} ({pos['status']})",
                tactic_txt,
            ]
            color = (
                QColor("#4ade80")
                if pos["profit"] > 0
                else (QColor("#f87171") if pos["profit"] < 0 else QColor("#f8fafc"))
            )
            tactic_color_map = {
                "STRONG_TREND_HOLD": QColor("#4ade80"),
                "PROFIT_DEFENSE_TIGHTEN": QColor("#fbbf24"),
                "STRUCTURE_WEAKENING": QColor("#fb923c"),
                "SEVERE_REVERSAL_DEFENSE": QColor("#f87171"),
                "NORMAL_HOLD": QColor("#93c5fd"),
            }
            for c_idx, text in enumerate(vals):
                cell = self.tbl_positions.item(r_idx, c_idx)
                if cell is None:
                    cell = QTableWidgetItem(text)
                    cell.setTextAlignment(Qt.AlignLeft | Qt.AlignVCenter if c_idx == 10 else Qt.AlignCenter)
                    self.tbl_positions.setItem(r_idx, c_idx, cell)
                else:
                    cell.setText(text)
                if tip_txt:
                    cell.setToolTip(tip_txt)
                cell.setForeground(tactic_color_map.get(tactic_code, color) if c_idx == 10 else color)

        h_scroll = self.tbl_positions.horizontalScrollBar().value()
        if 0 <= cur_row < len(positions):
            self.tbl_positions.setCurrentCell(cur_row, 0)
        self.tbl_positions.setUpdatesEnabled(True)
        self.tbl_positions.verticalScrollBar().setValue(v_scroll)
        self.tbl_positions.horizontalScrollBar().setValue(h_scroll)

    def _apply_auth_entitlements_to_engine(self):
        mat = self.auth_manager.get_feature_access_matrix()
        ent = self.auth_manager.get_entitlements()
        self.engine.server_access_approved = bool(mat["active_valid"])
        self.engine.server_deny_reason = "" if mat["active_valid"] else mat["summary_vn"]
        self.engine.entitlement_allow_real = bool(mat["allow_auto_trade_real"])
        self.engine.entitlement_max_lot = mat["max_lot"] if mat["max_lot"] else ent.get("maxLotSize", None)

    def _apply_subscription_tier_ui_locks(self):
        """
        Cập nhật giao diện Đóng / Mở từng nhóm tính năng theo đúng Gói Bản Quyền & Gia Hạn:
        - GUEST (Chưa đăng nhập) / EXPIRED (Hết hạn): Khóa nút chạy Backtest, AI, Auto-Trade, Luật Quỹ.
        - TRIAL_7D (7 Ngày Dùng Thử): Mở Backtest cơ bản (≤30N, 2 mã) & Auto-Trade Demo 0.01L; khóa AI 18D/Đua Top/Chỉ Số Mỹ/Prop Firm.
        - BASIC (Đã gia hạn BASIC): Mở MT5 Real 0.5L, 3–5 mã FX/Vàng, Tin Đỏ, Backtest 1N; khóa Train Sâu AI 18D/Đua Top/Chỉ Số Mỹ/Prop Firm.
        - PRO (Đã gia hạn PRO VIP): Mở khóa toàn bộ 100% tính năng không giới hạn!
        """
        self._apply_auth_entitlements_to_engine()
        self._refresh_account_server_pill()
        if hasattr(self, "account_plans_panel"):
            self.account_plans_panel.refresh_panel_state()

        mat = self.auth_manager.get_feature_access_matrix()
        st = mat["state"]
        valid = bool(mat["active_valid"])

        # 1. Nút Auto-Trade trên Header
        if not valid and self.auto_trading_enabled:
            self.auto_trading_enabled = False
            self.config.auto_trade_enabled = False
            self.config.save()
        if hasattr(self, "btn_auto"):
            self._sync_auto_trade_button_ui()

        # 2. Các nút Backtest & Huấn luyện AI trên Tab 1 + Thanh AI Global
        if hasattr(self, "btn_run_single"):
            if st == "GUEST":
                self.btn_run_single.setText("🔒 Backtest (Đăng nhập nhận 7N Trial)")
                self.btn_run_single.setStyleSheet("background-color: #475569; color: #fde047; border: 1px solid #a855f7; padding: 6px 10px; font-size: 12px; font-weight: bold;")
            elif not valid:
                self.btn_run_single.setText("⛔ Hết Hạn — Gia Hạn Để Backtest")
                self.btn_run_single.setStyleSheet("background-color: #7f1d1d; color: #fecaca; border: 1px solid #ef4444; padding: 6px 10px; font-size: 12px; font-weight: bold;")
            elif st == "TRIAL_7D":
                self.btn_run_single.setText("⚡ Backtest Dùng Thử (≤30N • 2 Mã)")
                self.btn_run_single.setStyleSheet("background-color: #0284c7; color: #ffffff; padding: 6px 10px; font-size: 12px; font-weight: bold;")
            elif st == "BASIC":
                self.btn_run_single.setText("⚡ Backtest BASIC (≤1 Năm • 5 Mã)")
                self.btn_run_single.setStyleSheet("background-color: #2563eb; color: #ffffff; padding: 6px 10px; font-size: 12px; font-weight: bold;")
            else:
                self.btn_run_single.setText("⚡ Backtest Nhanh")
                self.btn_run_single.setStyleSheet("background-color: #2563eb; color: #ffffff; padding: 6px 10px; font-size: 12px; font-weight: bold;")

        if hasattr(self, "btn_synthesize"):
            if mat["can_tournament_ai"]:
                self.btn_synthesize.setText("🤖 AI Tự Chọn Phương Pháp & Khung Nến Tối Ưu")
                self.btn_synthesize.setStyleSheet("background-color: #059669; color: #ffffff; border: 2px solid #fde047; padding: 6px 8px; font-size: 12px; font-weight: bold;")
            else:
                self.btn_synthesize.setText("🔒 [Gói PRO VIP] AI Tự Chọn Phương Pháp & Khung Nến")
                self.btn_synthesize.setStyleSheet("background-color: #1e293b; color: #94a3b8; border: 1px dashed #f59e0b; padding: 6px 8px; font-size: 12px; font-weight: bold;")

        if hasattr(self, "btn_global_ai_autofind"):
            if mat["can_tournament_ai"]:
                self.btn_global_ai_autofind.setText("🤖 AI Tự Chọn Khung & PP")
                self.btn_global_ai_autofind.setStyleSheet("background-color: #059669; color: #ffffff; border: 1px solid #fde047; border-radius: 5px; padding: 3px 9px; font-size: 11px; font-weight: bold;")
            else:
                self.btn_global_ai_autofind.setText("🔒 [PRO] AI Tự Chọn PP")
                self.btn_global_ai_autofind.setStyleSheet("background-color: #1e293b; color: #94a3b8; border: 1px dashed #f59e0b; border-radius: 5px; padding: 3px 9px; font-size: 11px; font-weight: bold;")

        if hasattr(self, "btn_multi_horizon"):
            if mat["can_deep_train_18d"]:
                self.btn_multi_horizon.setText("🧠 Huấn Luyện Sâu AI 18D (LightGBM + PyTorch)")
                self.btn_multi_horizon.setStyleSheet("background-color: #6d28d9; color: #fde047; border: 1px solid #c084fc; padding: 6px 8px; font-size: 12px; font-weight: bold;")
            else:
                self.btn_multi_horizon.setText("🔒 [Gói PRO VIP] Huấn Luyện Sâu AI 18D (10 Năm)")
                self.btn_multi_horizon.setStyleSheet("background-color: #1e293b; color: #94a3b8; border: 1px dashed #a855f7; padding: 6px 8px; font-size: 12px; font-weight: bold;")

        # 3. Khóa / Mở Chỉ Số Mỹ & Crypto trên thanh chọn mã
        if hasattr(self, "symbol_checkboxes"):
            for s_code, chk in self.symbol_checkboxes.items():
                cat = get_instrument_spec(s_code).get("category", "FOREX")
                if cat in ("INDEX", "CRYPTO"):
                    if mat["allow_indices_crypto"]:
                        chk.setEnabled(True)
                        chk.setText(s_code)
                    else:
                        chk.setEnabled(False)
                        chk.setText(f"{s_code}🔒")

        # 4. Khóa / Mở Lá chắn Tin Đỏ (Yêu cầu BASIC+) & Cấu hình Trade Quỹ Prop Firm (Yêu cầu PRO VIP)
        if hasattr(self, "chk_news_filter"):
            self.chk_news_filter.setEnabled(bool(mat["allow_news_shield"]))
            if hasattr(self, "inp_news_mins"):
                self.inp_news_mins.setEnabled(bool(mat["allow_news_shield"]))

        if hasattr(self, "prop_box"):
            allow_pf = bool(mat["allow_prop_firm"])
            self.prop_box.setTitle(
                "🏛️ TRADE QUỸ (PROP FIRM) & TỰ NHẬN DIỆN QUỸ / SÀN MT5"
                if allow_pf
                else "🔒 🏛️ TRADE QUỸ PROP FIRM (Tính năng độc quyền — Mở khóa khi gia hạn GÓI PRO VIP)"
            )
            for w_name in (
                "cb_prop_profile",
                "chk_is_prop_firm",
                "inp_prop_base_cap",
                "cb_prop_dd_type",
                "inp_prop_firm_daily",
                "inp_prop_firm_total",
                "inp_prop_target",
                "inp_prop_max_open_risk",
                "inp_prop_consistency",
                "inp_prop_min_hold",
                "chk_prop_lock_target",
                "chk_prop_no_weekend",
            ):
                w_obj = getattr(self, w_name, None)
                if w_obj is not None:
                    w_obj.setEnabled(allow_pf)

    def _on_ping_schedule_seconds_updated(self, interval_sec: int):
        eff_sec = max(30, int(interval_sec))
        self.server_ping_timer.start(eff_sec * 1000)
        lbl = "1 Giờ/lần" if eff_sec == 3600 else ("24 Giờ/lần" if eff_sec >= 86400 else f"{eff_sec} Giây/lần")
        self.append_log(f"⏱️ Đã cập nhật chu kỳ tự động Ping kiểm tra hạn dùng với Web Server: {lbl}")
        if self.auth_manager.authenticated:
            self._trigger_server_ping()

    def _on_in_app_auth_changed(self):
        self._apply_subscription_tier_ui_locks()
        mat = self.auth_manager.get_feature_access_matrix()
        if self.auth_manager.authenticated:
            self.append_log(f"🔐 Đồng bộ tài khoản thành công: {self.auth_manager.user.get('email', '')} ➔ {mat['badge_text']}")
            if mat["active_valid"]:
                self._schedule_incremental_single_backtest(force_run=True, custom_reason=f"Mở khóa theo gói {mat['state']}")
        else:
            self.append_log("🚪 Đã đăng xuất tài khoản — Đã chuyển giao diện về chế độ Khóa chờ đăng nhập.")

    def _refresh_account_server_pill(self):
        if not hasattr(self, "btn_account_server"):
            return
        mat = self.auth_manager.get_feature_access_matrix()
        st = mat["state"]
        u = self.auth_manager.user or {}
        sub = self.auth_manager.subscription or {}
        tier = str(sub.get("tier", "FREE")).upper()
        email = str(u.get("email", "") or "")
        short_user = email.split("@")[0][:9] if email else "Khách"

        if st == "GUEST":
            bg, bd = "#4c1d95", "#a855f7"
            self.btn_account_server.setText("🎁 Đăng Nhập (7N Trial)")
        elif st == "EXPIRED":
            bg, bd = "#7f1d1d", "#ef4444"
            self.btn_account_server.setText(f"⛔ {short_user} [HẾT HẠN]")
        elif st == "TRIAL_7D":
            bg, bd = "#083344", "#06b6d4"
            rem_d = max(0, self.auth_manager.get_remaining_seconds() // 86400)
            self.btn_account_server.setText(f"🎁 {short_user} [Trial {rem_d}N]")
        elif st == "BASIC":
            bg, bd = "#0c4a6e", "#38bdf8"
            self.btn_account_server.setText(f"⚡ {short_user} [BASIC 🟢]")
        else:
            bg, bd = "#064e3b", "#34d399"
            self.btn_account_server.setText(f"👑 {short_user} [{tier} 🟢]")

        self.btn_account_server.setStyleSheet(
            f"background-color: {bg}; color: #fde047; border: 1.5px solid {bd}; "
            "border-radius: 6px; padding: 4px 7px; font-size: 11px; font-weight: bold;"
        )
        self.btn_account_server.setToolTip(
            f"Trạng thái gói: {mat['badge_text']}\n"
            f"Tài khoản: {u.get('fullName', 'Chưa đăng nhập')} ({email or 'N/A'})\n"
            f"Hạn còn lại: {self.auth_manager.get_remaining_days_text()}\n"
            f"Web Server: {self.auth_manager.server_url} (Chu kỳ Ping: {self.auth_manager.ping_schedule_mode})\n"
            f"Phản hồi Ping: {self.auth_manager.last_status_message}\n"
            "👉 Bấm để mở Tab Đăng nhập / 7 Ngày Dùng Thử / Gia Hạn Gói!"
        )

    def open_account_license_dialog(self):
        self.tabs.setCurrentIndex(3)

    def _trigger_server_ping(self, manual_notify: bool = False):
        if self._ping_worker is not None and self._ping_worker.isRunning():
            return
        if not self.auth_manager.authenticated and not manual_notify:
            return
        self._manual_ping_notify = bool(manual_notify)
        mt5_sum = dict(self._last_summary_cache) if (self.engine.connected and self._last_summary_cache) else None
        pos_list = list(self._last_positions_cache) if self.engine.connected else None
        self._ping_worker = ServerPingWorker(
            auth_mgr=self.auth_manager,
            mt5_summary=mt5_sum,
            open_positions=pos_list,
        )
        self._ping_worker.finished_signal.connect(self._on_server_ping_finished)
        self._ping_worker.start()

    def _on_server_ping_finished(self, res: dict):
        if not isinstance(res, dict):
            return
        was_approved = bool(self.engine.server_access_approved)
        approved = bool(res.get("approved", False))
        msg = str(res.get("message", ""))
        self._apply_subscription_tier_ui_locks()

        if approved:
            if not was_approved:
                self.append_log(f"🎉 [MỞ KHÓA TỪ WEB SERVER] Đã xác nhận gia hạn / kích hoạt thành công: {msg}")
                self._schedule_incremental_single_backtest(force_run=True, custom_reason="Mở khóa gói mới từ Web Server")
            if self._manual_ping_notify:
                self._manual_ping_notify = False
                QMessageBox.information(
                    self,
                    "Web Server Xác Nhận Hợp Lệ",
                    f"✅ Đồng bộ & kiểm tra thời hạn với Web Server thành công!\n\n"
                    f"• Máy chủ: {self.auth_manager.server_url}\n"
                    f"• Thời hạn còn lại: {self.auth_manager.get_remaining_days_text()}\n"
                    f"• Chi tiết: {msg}",
                )
            return

        # WEB SERVER PHẢN HỒI HẾT HẠN HOẶC CHƯA ĐĂNG NHẬP -> KHÓA TÍNH NĂNG TRONG UI (KHÔNG TREO / TẮT APP!)
        notify_now = self._manual_ping_notify
        self._manual_ping_notify = False
        if not res.get("unauthenticated"):
            self.append_log(f"⛔ [WEB SERVER KIỂM TRA HẠN DÙNG] Chưa cho phép dùng tiếp: {msg}")
            self.tabs.setCurrentIndex(3)
        if notify_now:
            QMessageBox.warning(
                self,
                "Cần Gia Hạn Gói Bản Quyền Trên Web",
                f"⛔ Web Server phản hồi:\n{msg}\n\n"
                "👉 Vui lòng bấm [🌐 Mở Trang Web Gia Hạn] ngay tại Tab 4 để gia hạn gói BASIC hoặc PRO, sau đó bấm [🔄 Ping Web Kiểm Tra] để mở khóa ngay!",
            )

    def closeEvent(self, event):
        for timer_attr in ("scan_timer", "heartbeat_timer", "_bt_debounce_timer", "server_ping_timer"):
            tm = getattr(self, timer_attr, None)
            if tm is not None and tm.isActive():
                tm.stop()
        self._pending_bt_request = None
        self._pending_manual_inspect = False
        for w_attr in ("_live_scan_worker", "_bt_worker", "_ping_worker"):
            wk = getattr(self, w_attr, None)
            if wk is not None and wk.isRunning():
                try:
                    if hasattr(wk, "progress_signal"):
                        wk.progress_signal.disconnect()
                    if hasattr(wk, "finished_signal"):
                        wk.finished_signal.disconnect()
                    if hasattr(wk, "error_signal"):
                        wk.error_signal.disconnect()
                except Exception:
                    pass
                if not wk.wait(900):
                    wk.terminate()
                    wk.wait(400)
        super().closeEvent(event)
