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
)
from PySide6.QtCore import Qt, QTimer, QThread, Signal
from PySide6.QtGui import QColor, QTextCursor

from config import (
    BotConfig,
    STRATEGY_METHODS,
    SENSITIVITY_MODES,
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
"""


class MT5AutoTraderWindow(QMainWindow):
    def __init__(self):
        super().__init__()
        self.setWindowTitle(
            "👑 APEX SNIPER VIP (Bản Cá Nhân) | Lãi Kép Tự Động Exness Real & Bắn Tỉa Đa Khung"
        )
        self.resize(1420, 860)
        self.setStyleSheet(DARK_STYLESHEET)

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
        self._load_config_to_ui()

        self.scan_timer = QTimer(self)
        self.scan_timer.timeout.connect(self.on_timer_tick)

        self.heartbeat_timer = QTimer(self)
        self.heartbeat_timer.timeout.connect(self.update_live_heartbeat_banner)
        self.heartbeat_timer.start(1000)

        # Mở mặc định ở Tab 2 (Giao Dịch Thực Tế Exness MT5 Live) nếu đã kết nối MT5, để thấy ngay Radar & Nhịp tim!
        self.tabs.setCurrentIndex(1)
        self._try_auto_connect_on_startup()

    def _create_kpi_card(self, title: str, default_val: str, val_color: str = "#4ade80"):
        card = QFrame()
        card.setObjectName("KpiCard")
        vbox = QVBoxLayout(card)
        vbox.setContentsMargins(10, 6, 10, 6)
        vbox.setSpacing(2)
        lbl_t = QLabel(title)
        lbl_t.setStyleSheet("color: #94a3b8; font-size: 11px; font-weight: bold;")
        lbl_v = QLabel(default_val)
        lbl_v.setStyleSheet(f"color: {val_color}; font-size: 14px; font-weight: bold;")
        vbox.addWidget(lbl_t)
        vbox.addWidget(lbl_v)
        return card, lbl_v

    def _build_ui(self):
        central = QWidget()
        self.setCentralWidget(central)
        main_layout = QVBoxLayout(central)
        main_layout.setContentsMargins(10, 8, 10, 8)
        main_layout.setSpacing(6)

        # ==================== THANH HEADER TINH GỌN (1 HÀNG DUY NHẤT, KHÔNG TRÙNG LẶP NÚT) ====================
        header_frame = QFrame()
        header_frame.setStyleSheet(
            "background-color: #1e293b; border: 1px solid #334155; border-radius: 8px; padding: 4px 10px;"
        )
        header_row = QHBoxLayout(header_frame)
        header_row.setContentsMargins(8, 4, 8, 4)

        self.lbl_app_brand = QLabel("👑 APEX SNIPER VIP")
        self.lbl_app_brand.setStyleSheet(
            "background-color: #451a03; color: #fde047; border: 1px solid #f59e0b; "
            "border-radius: 5px; padding: 3px 8px; font-size: 12px; font-weight: bold;"
        )

        self.lbl_conn_status = QLabel("🟢 EXNESS MT5 READY")
        self.lbl_conn_status.setStyleSheet("font-size: 13px; font-weight: bold; color: #4ade80; border: none;")

        self.lbl_account = QLabel("Đang kiểm tra MT5...")
        self.lbl_account.setStyleSheet("color: #cbd5e1; font-weight: bold; border: none;")

        self.lbl_strategy_badge = QLabel("")
        self.lbl_strategy_badge.setStyleSheet("color: #38bdf8; font-weight: bold; border: none;")

        self.btn_connect = QPushButton("🔌 Kết Nối MT5")
        self.btn_connect.setStyleSheet("background-color: #0284c7; padding: 6px 12px;")
        self.btn_connect.clicked.connect(self.toggle_connection)

        self.btn_auto = QPushButton("▶️ BẬT AUTO TRADE (LÃI KÉP)")
        self.btn_auto.setStyleSheet("background-color: #0d9488; padding: 6px 14px;")
        self.btn_auto.clicked.connect(self.toggle_auto_trade)

        self.btn_panic = QPushButton("🛑 Đóng Khẩn Cấp")
        self.btn_panic.setStyleSheet("background-color: #dc2626; padding: 6px 12px;")
        self.btn_panic.clicked.connect(self.panic_close_all)

        header_row.addWidget(self.lbl_app_brand)
        header_row.addSpacing(8)
        header_row.addWidget(self.lbl_conn_status)
        header_row.addSpacing(10)
        header_row.addWidget(self.lbl_account)
        header_row.addStretch()
        header_row.addWidget(self.lbl_strategy_badge)
        header_row.addSpacing(12)
        header_row.addWidget(self.btn_connect)
        header_row.addWidget(self.btn_auto)
        header_row.addWidget(self.btn_panic)

        main_layout.addWidget(header_frame)

        # ==================== THANH NHỊP TIM TRỰC TUYẾN & TRẠNG THÁI SẴN SÀNG VÀO LỆNH (HIỂN THỊ MỌI TAB) ====================
        self.heartbeat_frame = QFrame()
        self.heartbeat_frame.setStyleSheet(
            "background-color: #0b1324; border: 1px solid #f59e0b; border-radius: 6px; padding: 3px 10px;"
        )
        hb_row = QHBoxLayout(self.heartbeat_frame)
        hb_row.setContentsMargins(6, 2, 6, 2)

        self.lbl_heartbeat_status = QLabel("💓 Đang khởi tạo bộ quét tín hiệu trực tuyến...")
        self.lbl_heartbeat_status.setStyleSheet("font-size: 12px; font-weight: bold; color: #fbbf24; border: none;")

        self.btn_jump_live = QPushButton("📡 Mở Bảng Radar Trực Tiếp")
        self.btn_jump_live.setStyleSheet(
            "background-color: #1e293b; color: #38bdf8; border: 1px solid #38bdf8; padding: 3px 10px; font-size: 11px;"
        )
        self.btn_jump_live.clicked.connect(lambda: self.tabs.setCurrentIndex(1))

        hb_row.addWidget(self.lbl_heartbeat_status, 1)
        hb_row.addWidget(self.btn_jump_live)
        main_layout.addWidget(self.heartbeat_frame)

        # ==================== 3 TABS TINH GỌN, TÁCH BIỆT RÕ RÀNG ====================
        self.tabs = QTabWidget()
        main_layout.addWidget(self.tabs, 1)

        self._build_tab_backtest()
        self._build_tab_live_mt5()
        self._build_tab_ai_and_settings()

    # -------------------------------------------------------------------------
    # TAB 1: BACKTEST LÃI KÉP & TỔNG HỢP SIÊU PHƯƠNG PHÁP AI
    # -------------------------------------------------------------------------
    def _build_tab_backtest(self):
        tab = QWidget()
        layout = QVBoxLayout(tab)
        layout.setSpacing(6)

        # 1. Thanh điều khiển gọn trong 1 khung duy nhất + Phác đồ Acc Real tự động theo Vốn
        ctrl_group = QGroupBox("BỘ ĐIỀU KHIỂN CHIẾN THUẬT ACC REAL THEO VỐN & AI HỌC MÔ HÌNH / CHỈ SỐ KỸ THUẬT")
        ctrl_vbox = QVBoxLayout(ctrl_group)
        ctrl_vbox.setSpacing(6)

        row1 = QHBoxLayout()

        lbl_cap = QLabel("💰 Vốn Acc Real ($):")
        lbl_cap.setStyleSheet("font-weight: bold; color: #4ade80;")
        self.inp_bt_cap = QDoubleSpinBox()
        self.inp_bt_cap.setRange(10.0, 1000000.0)
        self.inp_bt_cap.setDecimals(0)
        self.inp_bt_cap.setSingleStep(50.0)
        self.inp_bt_cap.setFixedWidth(95)
        self.inp_bt_cap.editingFinished.connect(self.on_quick_capital_or_risk_changed)

        lbl_risk = QLabel("🛡️ Rủi Ro (%):")
        lbl_risk.setStyleSheet("font-weight: bold; color: #fb923c;")
        self.inp_bt_risk = QDoubleSpinBox()
        self.inp_bt_risk.setRange(0.2, 15.0)
        self.inp_bt_risk.setDecimals(1)
        self.inp_bt_risk.setSingleStep(0.5)
        self.inp_bt_risk.setSuffix(" %")
        self.inp_bt_risk.setFixedWidth(74)
        self.inp_bt_risk.editingFinished.connect(self.on_quick_capital_or_risk_changed)

        lbl_sc = QLabel("🎚️ Điểm Lọc:")
        lbl_sc.setStyleSheet("font-weight: bold; color: #a78bfa;")
        self.inp_bt_min_score = QSpinBox()
        self.inp_bt_min_score.setRange(45, 95)
        self.inp_bt_min_score.setFixedWidth(62)
        self.inp_bt_min_score.editingFinished.connect(self.on_quick_indicator_param_changed)

        lbl_rr = QLabel("⚖️ R:R:")
        lbl_rr.setStyleSheet("font-weight: bold; color: #34d399;")
        self.inp_bt_rr = QDoubleSpinBox()
        self.inp_bt_rr.setRange(1.0, 10.0)
        self.inp_bt_rr.setDecimals(1)
        self.inp_bt_rr.setSingleStep(0.1)
        self.inp_bt_rr.setFixedWidth(62)
        self.inp_bt_rr.editingFinished.connect(self.on_quick_indicator_param_changed)

        lbl_m = QLabel("🎯 Phương Pháp:")
        lbl_m.setStyleSheet("font-weight: bold; color: #38bdf8;")
        self.cb_bt_method = QComboBox()
        for m_key, m_name in STRATEGY_METHODS.items():
            self.cb_bt_method.addItem(m_name, m_key)
        self.cb_bt_method.currentIndexChanged.connect(self.on_bt_method_combo_changed)

        lbl_tf = QLabel("⏱️ Khung Nến:")
        lbl_tf.setStyleSheet("font-weight: bold; color: #f472b6;")
        self.cb_bt_tf = QComboBox()
        for tf_code, tf_label in BACKTEST_TIMEFRAMES.items():
            self.cb_bt_tf.addItem(tf_label, tf_code)
        self.cb_bt_tf.currentIndexChanged.connect(self.on_bt_tf_combo_changed)

        lbl_h = QLabel("⏳ Chu Kỳ Học:")
        lbl_h.setStyleSheet("font-weight: bold; color: #fbbf24;")
        self.cb_bt_horizon = QComboBox()
        for h_days, h_label in BACKTEST_HORIZONS:
            self.cb_bt_horizon.addItem(h_label, h_days)
        self.cb_bt_horizon.currentIndexChanged.connect(self.on_bt_horizon_combo_changed)

        row1.addWidget(lbl_cap)
        row1.addWidget(self.inp_bt_cap)
        row1.addSpacing(4)
        row1.addWidget(lbl_risk)
        row1.addWidget(self.inp_bt_risk)
        row1.addSpacing(4)
        row1.addWidget(lbl_sc)
        row1.addWidget(self.inp_bt_min_score)
        row1.addSpacing(4)
        row1.addWidget(lbl_rr)
        row1.addWidget(self.inp_bt_rr)
        row1.addSpacing(6)
        row1.addWidget(lbl_m)
        row1.addWidget(self.cb_bt_method, 3)
        row1.addSpacing(6)
        row1.addWidget(lbl_tf)
        row1.addWidget(self.cb_bt_tf, 2)
        row1.addSpacing(6)
        row1.addWidget(lbl_h)
        row1.addWidget(self.cb_bt_horizon, 2)
        ctrl_vbox.addLayout(row1)

        # Thanh Chọn Nhanh Danh Mục Cặp Tiền & Chỉ Số Mỹ (Forex / Vàng / US500 / NAS100 / US30 / BTC)
        sym_bar = QHBoxLayout()
        sym_bar.setSpacing(6)
        lbl_sym_bar = QLabel("🌐 Danh Mục:")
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
        self.cb_market_preset.currentIndexChanged.connect(self.on_market_preset_selected)
        sym_bar.addWidget(self.cb_market_preset, 2)

        self.symbol_checkboxes = {}
        quick_Order = [
            "EURUSD", "GBPUSD", "USDJPY", "AUDUSD", "USDCAD", "GBPJPY",
            "XAUUSD", "US500", "NAS100", "US30", "BTCUSD",
        ]
        for s_code in quick_Order:
            sp = get_instrument_spec(s_code)
            cat = sp.get("category", "FOREX")
            chk = QCheckBox(s_code)
            if cat == "INDEX":
                chk.setStyleSheet("font-weight: bold; color: #38bdf8; font-size: 12px;")
            elif cat == "GOLD":
                chk.setStyleSheet("font-weight: bold; color: #fbbf24; font-size: 12px;")
            elif cat == "CRYPTO":
                chk.setStyleSheet("font-weight: bold; color: #c084fc; font-size: 12px;")
            else:
                chk.setStyleSheet("color: #e2e8f0; font-size: 12px;")
            ex_alias = sp.get("mt5_aliases", [s_code])[0]
            chk.setToolTip(
                f"{sp.get('label', s_code)}\n"
                f"• Mã trên Exness MT5: {ex_alias}\n"
                f"• Lot tối thiểu sàn quy định: {sp.get('min_lot', 0.01)} lot\n"
                f"• Vốn khuyến nghị an toàn: >= ${sp.get('min_capital', 40)}"
            )
            self.symbol_checkboxes[s_code] = chk
            sym_bar.addWidget(chk)

        btn_apply_syms = QPushButton("✅ Áp Dụng Mã")
        btn_apply_syms.setStyleSheet("background-color: #0d9488; padding: 5px 10px; font-size: 12px; font-weight: bold;")
        btn_apply_syms.clicked.connect(self.on_apply_quick_symbols_clicked)
        sym_bar.addWidget(btn_apply_syms)
        ctrl_vbox.addLayout(sym_bar)

        # Thanh hiển thị Phác Đồ Acc Real Tự Động Theo Vốn Đầu Vào
        self.lbl_real_prescription = QLabel("")
        self.lbl_real_prescription.setWordWrap(True)
        self.lbl_real_prescription.setStyleSheet(
            "background-color: #0f172a; color: #38bdf8; border: 1px solid #0284c7; "
            "border-radius: 6px; padding: 5px 10px; font-size: 12px; font-weight: bold;"
        )
        ctrl_vbox.addWidget(self.lbl_real_prescription)

        row2 = QHBoxLayout()
        self.btn_multi_horizon = QPushButton(
            "📚 HUẤN LUYỆN AI ĐA CHU KỲ (LIGHTGBM + PYTORCH ATTENTION 18 CHIỀU • PA + VSA + S30)"
        )
        self.btn_multi_horizon.setStyleSheet("background-color: #7c3aed; padding: 8px 14px; font-size: 13px; font-weight: bold;")
        self.btn_multi_horizon.clicked.connect(self.run_multi_horizon_training_view)

        self.btn_synthesize = QPushButton(
            "🧬 Đua Top 11 Chiến Thuật & Tổng Hợp AI (Gen +1)"
        )
        self.btn_synthesize.setStyleSheet("background-color: #059669; padding: 8px 14px; font-size: 13px;")
        self.btn_synthesize.clicked.connect(
            lambda: self.run_strategy_tournament_view(days=self.current_backtest_days, auto_apply_best=True)
        )

        self.btn_run_single = QPushButton("⚡ Backtest Nhanh Phương Pháp Đang Chọn")
        self.btn_run_single.setStyleSheet("background-color: #2563eb; padding: 8px 12px;")
        self.btn_run_single.clicked.connect(self.on_click_run_selected_backtest)

        self.chk_use_ai = QCheckBox("🧠 Bật AI Nhận Diện Mô Hình & Chặn Bẫy Chỉ Số")
        self.chk_use_ai.setChecked(True)
        self.chk_use_ai.setStyleSheet("font-weight: bold; color: #4ade80;")
        self.chk_use_ai.stateChanged.connect(lambda _st: self._schedule_incremental_single_backtest())

        row2.addWidget(self.btn_multi_horizon, 2)
        row2.addWidget(self.btn_synthesize, 2)
        row2.addWidget(self.btn_run_single, 1)
        row2.addSpacing(10)
        row2.addWidget(self.chk_use_ai)
        ctrl_vbox.addLayout(row2)

        # Thanh Tiến Trình Backtest & Tối Ưu Chỉ Số Thời Gian Thực (0% -> 100%)
        prog_row = QHBoxLayout()
        prog_row.setSpacing(8)
        self.pb_backtest = QProgressBar()
        self.pb_backtest.setRange(0, 100)
        self.pb_backtest.setValue(100)
        self.pb_backtest.setFixedWidth(210)
        self.pb_backtest.setFixedHeight(18)
        self.pb_backtest.setStyleSheet(
            "QProgressBar { background-color: #0f172a; border: 1px solid #334155; border-radius: 5px; text-align: center; color: #f8fafc; font-weight: bold; font-size: 11px; }"
            "QProgressBar::chunk { background-color: #0284c7; border-radius: 4px; }"
        )
        self.lbl_bt_progress = QLabel("✅ Sẵn sàng — Thay đổi bất kỳ 1 chỉ số nào bên trên sẽ tự động tính lại đúng chỉ số đó (1 lần duy nhất).")
        self.lbl_bt_progress.setStyleSheet("color: #93c5fd; font-size: 12px; font-weight: bold;")
        prog_row.addWidget(self.pb_backtest)
        prog_row.addWidget(self.lbl_bt_progress, 1)
        ctrl_vbox.addLayout(prog_row)

        layout.addWidget(ctrl_group)

        # 2. Bốn Thẻ KPI Đánh Giá Độ Chính Xác AI & Kỳ Vọng Thực Chiến Acc Real
        kpi_row = QHBoxLayout()
        card1, self.kpi_compound = self._create_kpi_card(
            "🛡️ KỲ VỌNG VỐN THỰC CHIẾN ACC REAL (KHÔNG LÃI ẢO)", "$50.00 ➔ $0.00", "#4ade80"
        )
        card2, self.kpi_winrate = self._create_kpi_card(
            "📊 ĐỘ CHÍNH XÁC QUYẾT ĐỊNH (WINRATE TRƯỚC ➔ SAU AI)", "0.0% ➔ 0.0% (0W / 0L)", "#38bdf8"
        )
        card3, self.kpi_pf_dd = self._create_kpi_card(
            "📈 PROFIT FACTOR (GỐC ➔ AI) & SỤT GIẢM TỐI ĐA", "PF: 0.00 ➔ 0.00 | Max DD: 0.0%", "#fbbf24"
        )
        card4, self.kpi_ai_gen = self._create_kpi_card(
            "🧠 AI NHẬN DIỆN MÔ HÌNH & CHẶN BẪY CHỈ SỐ TƯƠNG ĐỒNG", "Gen #1 | Chặn 0 bẫy (0% chuẩn)", "#c084fc"
        )
        kpi_row.addWidget(card1, 3)
        kpi_row.addWidget(card2, 3)
        kpi_row.addWidget(card3, 2)
        kpi_row.addWidget(card4, 3)
        layout.addLayout(kpi_row)

        # 2.5. Khung PHƯƠNG ÁN GỢI Ý TỐI ƯU SAU BACKTEST + Nút Áp Dụng Nhanh 1 Chạm
        self.rec_frame = QFrame()
        self.rec_frame.setStyleSheet(
            "background-color: #0d1f17; border: 1px solid #10b981; border-radius: 8px; padding: 5px 10px;"
        )
        rec_row = QHBoxLayout(self.rec_frame)
        rec_row.setContentsMargins(8, 4, 8, 4)
        rec_row.setSpacing(10)
        self.lbl_bt_recommendation = QLabel(
            "💡 <b>PHƯƠNG ÁN GỢI Ý SAU BACKTEST:</b> Đang phân tích dữ liệu lịch sử để đề xuất bộ chỉ số, danh mục mã & khung giờ tối ưu nhất..."
        )
        self.lbl_bt_recommendation.setWordWrap(True)
        self.lbl_bt_recommendation.setStyleSheet("color: #e2e8f0; font-size: 12px; border: none;")

        self.btn_apply_rec = QPushButton("✨ Áp Dụng Phương Án Gợi Ý Sang Live")
        self.btn_apply_rec.setStyleSheet(
            "background-color: #059669; color: #ffffff; font-weight: bold; padding: 8px 14px; border-radius: 6px; border: none;"
        )
        self.btn_apply_rec.clicked.connect(self.on_apply_recommendation_clicked)
        self.btn_apply_rec.setEnabled(False)

        rec_row.addWidget(self.lbl_bt_recommendation, 1)
        rec_row.addWidget(self.btn_apply_rec)
        layout.addWidget(self.rec_frame)

        # 3. Splitter 2 Bảng: Bảng Xếp Hạng Tổng Hợp ở trên + Nhật Ký Lệnh Thực Chiến ở dưới
        bt_splitter = QSplitter(Qt.Vertical)

        self.rank_group = QGroupBox(
            "🏆 BẢNG ĐỐI CHIẾU ĐỘ CHÍNH XÁC QUYẾT ĐỊNH CỦA AI & CÁC PHƯƠNG PHÁP (Click dòng bất kỳ để xem chi tiết lệnh)"
        )
        rank_layout = QVBoxLayout(self.rank_group)
        rank_layout.setContentsMargins(6, 8, 6, 6)
        self.tbl_strategy_ranking = QTableWidget(0, 9)
        self.tbl_strategy_ranking.setHorizontalHeaderLabels(
            [
                "Hạng",
                "Phương Pháp / Chu Kỳ Học AI",
                "Khung & Số Lệnh",
                "WR (Trước ➔ Sau AI)",
                "PF (Trước ➔ Sau AI)",
                "Chặn Bẫy Chỉ Số (% Chuẩn)",
                "Max DD",
                "Số Dư Acc Real ($)",
                "Lãi Ròng & ROI Thực Tế",
            ]
        )
        self.tbl_strategy_ranking.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeToContents)
        self.tbl_strategy_ranking.horizontalHeader().setSectionResizeMode(1, QHeaderView.Stretch)
        self.tbl_strategy_ranking.setAlternatingRowColors(True)
        self.tbl_strategy_ranking.setSelectionBehavior(QTableWidget.SelectRows)
        self.tbl_strategy_ranking.cellClicked.connect(self.on_ranking_table_row_clicked)
        rank_layout.addWidget(self.tbl_strategy_ranking)
        bt_splitter.addWidget(self.rank_group)

        self.trades_group = QGroupBox("📋 NHẬT KÝ TỪNG LỆNH LÃI KÉP (Lot tự động tăng theo Số dư)")
        trades_layout = QVBoxLayout(self.trades_group)
        trades_layout.setContentsMargins(6, 8, 6, 6)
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
        self.tbl_bt.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeToContents)
        self.tbl_bt.horizontalHeader().setSectionResizeMode(10, QHeaderView.Stretch)
        self.tbl_bt.setAlternatingRowColors(True)
        trades_layout.addWidget(self.tbl_bt)
        bt_splitter.addWidget(self.trades_group)

        bt_splitter.setSizes([215, 340])
        layout.addWidget(bt_splitter, 1)

        self.tabs.addTab(tab, "📈 1. Backtest Lãi Kép & Siêu Phương Pháp AI")

    # -------------------------------------------------------------------------
    # TAB 2: GIAO DỊCH THỰC TẾ EXNESS MT5 (RADAR & LỆNH ĐANG MỞ)
    # -------------------------------------------------------------------------
    def _build_tab_live_mt5(self):
        tab = QWidget()
        layout = QVBoxLayout(tab)
        layout.setSpacing(6)

        live_bar = QHBoxLayout()
        self.lbl_live_equity = QLabel("💰 Số dư MT5: Chưa kết nối — Đang hiển thị Radar theo dữ liệu gần nhất")
        self.lbl_live_equity.setStyleSheet("font-size: 13px; font-weight: bold; color: #4ade80;")

        lbl_live_m = QLabel("🎯 Phương Pháp Live:")
        lbl_live_m.setStyleSheet("font-weight: bold; color: #38bdf8;")
        self.cb_live_method = QComboBox()
        for m_key, m_name in STRATEGY_METHODS.items():
            short_m_name = m_name.split("(")[0].strip()
            self.cb_live_method.addItem(short_m_name, m_key)
        self.cb_live_method.setMinimumWidth(255)
        self.cb_live_method.setToolTip("Chọn trực tiếp Phương Pháp Giao Dịch cho chế độ Chạy Live (đồng bộ tức thì, không cần quay lại Tab Backtest)")
        self.cb_live_method.currentIndexChanged.connect(self.on_live_method_combo_changed)

        lbl_sens = QLabel("⚡ Độ Nhạy:")
        lbl_sens.setStyleSheet("font-weight: bold; color: #fbbf24;")
        self.cb_sensitivity = QComboBox()
        for s_key, s_label in SENSITIVITY_MODES.items():
            self.cb_sensitivity.addItem(s_label, s_key)
        self.cb_sensitivity.setMinimumWidth(235)
        self.cb_sensitivity.currentIndexChanged.connect(self.on_sensitivity_mode_changed)

        btn_inspect_now = QPushButton("🔍 Kiểm Tra Ngay")
        btn_inspect_now.setStyleSheet("background-color: #7c3aed; padding: 6px 10px;")
        btn_inspect_now.clicked.connect(self.on_manual_inspect_all)

        btn_sync_mt5 = QPushButton("🔄 Đồng Bộ Nến")
        btn_sync_mt5.setStyleSheet("background-color: #0369a1; padding: 6px 10px;")
        btn_sync_mt5.clicked.connect(self.on_click_sync_live_candles_only)

        btn_test_order = QPushButton("🎯 Test 0.01 Lot")
        btn_test_order.setStyleSheet("background-color: #ea580c; padding: 6px 10px;")
        btn_test_order.clicked.connect(self.fire_test_order_mt5)

        live_bar.addWidget(self.lbl_live_equity, 1)
        live_bar.addWidget(lbl_live_m)
        live_bar.addWidget(self.cb_live_method)
        live_bar.addWidget(lbl_sens)
        live_bar.addWidget(self.cb_sensitivity)
        live_bar.addWidget(btn_inspect_now)
        live_bar.addWidget(btn_sync_mt5)
        live_bar.addWidget(btn_test_order)
        layout.addLayout(live_bar)

        live_splitter = QSplitter(Qt.Vertical)

        self.scanner_group = QGroupBox(f"📡 RADAR TÍN HIỆU TRỰC TIẾP ({', '.join(self.config.symbols)})")
        s_layout = QVBoxLayout(self.scanner_group)
        self.tbl_scanner = QTableWidget(0, 11)
        self.tbl_scanner.setHorizontalHeaderLabels(
            [
                "Cặp Tiền",
                "Giá Hiện Tại",
                "Spread",
                "Xu Hướng",
                "ADX",
                "RSI",
                "Điểm Hội Tụ",
                "Tỉ Lệ Win %",
                "SL / TP Dự Kiến",
                "Lot Lãi Kép",
                "Quyết Định Thực Thi (Vì Sao Vào / Chờ / Chặn) & Lý Do",
            ]
        )
        self.tbl_scanner.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeToContents)
        self.tbl_scanner.horizontalHeader().setSectionResizeMode(10, QHeaderView.Stretch)
        self.tbl_scanner.setAlternatingRowColors(True)
        self.tbl_scanner.cellClicked.connect(self.on_scanner_row_clicked)
        s_layout.addWidget(self.tbl_scanner)
        live_splitter.addWidget(self.scanner_group)

        self.pos_group = QGroupBox("⚡ LỆNH ĐANG MỞ TRÊN EXNESS MT5 (Phân Tích Chart Live & Chiến Thuật SL/Trailing Tự Động)")
        p_layout = QVBoxLayout(self.pos_group)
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
        self.tbl_positions.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeToContents)
        self.tbl_positions.horizontalHeader().setSectionResizeMode(10, QHeaderView.Stretch)
        self.tbl_positions.setAlternatingRowColors(True)
        p_layout.addWidget(self.tbl_positions)
        live_splitter.addWidget(self.pos_group)

        bottom_splitter = QSplitter(Qt.Horizontal)

        report_group = QGroupBox(
            "🧠 PHÂN TÍCH LỆNH ĐANG CHẠY, LỆNH THUA & RADAR CHI TIẾT (Click 1 dòng ở Radar để ghim lên đầu)"
        )
        r_layout = QVBoxLayout(report_group)
        self.txt_scan_report = QTextEdit()
        self.txt_scan_report.setReadOnly(True)
        self.txt_scan_report.setStyleSheet("font-family: Consolas, 'Courier New', monospace; font-size: 12px;")
        self.txt_scan_report.setPlainText(
            "⏳ Đang chờ chu kỳ quét hoặc bấm [🔍 Kiểm Tra & Phân Tích Ngay] để xem chi tiết từng chỉ số, "
            "trend, lý do vì sao vào được / không vào được và tỉ lệ Win % dự kiến..."
        )
        r_layout.addWidget(self.txt_scan_report)
        bottom_splitter.addWidget(report_group)

        log_group = QGroupBox("📝 NHẬT KÝ HOẠT ĐỘNG HỆ THỐNG")
        l_layout = QVBoxLayout(log_group)
        self.txt_log = QTextEdit()
        self.txt_log.setReadOnly(True)
        l_layout.addWidget(self.txt_log)
        bottom_splitter.addWidget(log_group)

        bottom_splitter.setSizes([640, 420])
        live_splitter.addWidget(bottom_splitter)

        live_splitter.setSizes([205, 130, 235])
        layout.addWidget(live_splitter, 1)

        self.tabs.addTab(tab, "🚀 2. Giao Dịch Thực Tế Exness MT5 (Live)")

    # -------------------------------------------------------------------------
    # TAB 3: CÔNG THỨC SIÊU PHƯƠNG PHÁP AI & CẤU HÌNH GỌN
    # -------------------------------------------------------------------------
    def _build_tab_ai_and_settings(self):
        tab = QWidget()
        layout = QHBoxLayout(tab)
        layout.setSpacing(10)

        # Cột Trái: Công Thức Siêu Phương Pháp Tổng Hợp AI & Ký Ức Đã Học
        ai_box = QGroupBox("👑 CÔNG THỨC SIÊU PHƯƠNG PHÁP TỔNG HỢP AI & KÝ ỨC TỰ HỌC (ai_memory.json)")
        ai_layout = QVBoxLayout(ai_box)

        self.lbl_ai_stats = QLabel("Đang tải trạng thái Bộ Não AI...")
        self.lbl_ai_stats.setStyleSheet("font-size: 13px; font-weight: bold; color: #fbbf24;")
        ai_layout.addWidget(self.lbl_ai_stats)

        self.txt_ai_rules = QTextEdit()
        self.txt_ai_rules.setReadOnly(True)
        ai_layout.addWidget(self.txt_ai_rules, 1)

        layout.addWidget(ai_box, 6)

        # Cột Phải: Cấu Hình Tinh Gọn (Không còn các nút trùng lặp hay mục tiêu trần)
        cfg_box = QGroupBox("⚙️ CẤU HÌNH QUẢN LÝ VỐN LÃI KÉP & TÀI KHOẢN MT5")
        c_vbox = QVBoxLayout(cfg_box)
        form = QFormLayout()
        form.setSpacing(10)

        self.inp_symbols = QLineEdit()
        self.inp_init_cap = QDoubleSpinBox()
        self.inp_init_cap.setRange(10.0, 1000000.0)
        self.inp_init_cap.setDecimals(2)

        self.inp_risk_pct = QDoubleSpinBox()
        self.inp_risk_pct.setRange(0.2, 15.0)
        self.inp_risk_pct.setSingleStep(0.25)
        self.inp_risk_pct.setSuffix(" %")

        self.inp_rr_ratio = QDoubleSpinBox()
        self.inp_rr_ratio.setRange(1.0, 10.0)
        self.inp_rr_ratio.setSingleStep(0.1)

        self.inp_daily_dd = QDoubleSpinBox()
        self.inp_daily_dd.setRange(1.0, 50.0)
        self.inp_daily_dd.setSuffix(" %")

        self.inp_max_trades = QSpinBox()
        self.inp_max_trades.setRange(1, 10)

        self.inp_min_score = QSpinBox()
        self.inp_min_score.setRange(45, 95)
        self.inp_min_score.setSuffix(" / 100")

        self.inp_max_spread = QDoubleSpinBox()
        self.inp_max_spread.setRange(0.5, 10.0)
        self.inp_max_spread.setSingleStep(0.2)
        self.inp_max_spread.setSuffix(" pips")

        self.chk_breakeven = QCheckBox("Tự động dời SL Hòa Vốn (+2 pips) sớm ngay khi đạt +0.95R")
        self.chk_trailing = QCheckBox("Tự động trượt Trailing Stop gồng lời khi đạt +1.45R")
        self.chk_session = QCheckBox("Bộ lọc phiên thanh khoản Á - Âu - Mỹ (08:00 sáng - 05:00 sáng VN)")
        self.chk_news_filter = QCheckBox("📰 Lá chắn Tin Đỏ 3 Tầng (Khóa trước/sau tin 30p & Tự kéo BE trước bão tin)")
        self.chk_news_filter.setStyleSheet("font-weight: bold; color: #fbbf24;")

        self.inp_mt5_login = QLineEdit()
        self.inp_mt5_login.setPlaceholderText("Để trống nếu tự nhận MT5 đang mở")
        self.inp_mt5_pass = QLineEdit()
        self.inp_mt5_pass.setEchoMode(QLineEdit.Password)
        self.inp_mt5_pass.setPlaceholderText("Để trống nếu đã đăng nhập trên MT5")
        self.inp_mt5_server = QLineEdit()
        self.inp_mt5_server.setPlaceholderText("VD: Exness-MT5Trial14")

        form.addRow("Danh mục cặp tiền:", self.inp_symbols)
        form.addRow("Vốn gốc ban đầu ($):", self.inp_init_cap)
        form.addRow("Rủi ro Lãi Kép / lệnh (%):", self.inp_risk_pct)
        form.addRow("Tỷ lệ Risk : Reward (1:R):", self.inp_rr_ratio)
        form.addRow("Khóa bảo vệ lỗ ngày tối đa (%):", self.inp_daily_dd)
        form.addRow("Số lệnh mở tối đa cùng lúc:", self.inp_max_trades)
        form.addRow("Điểm Hội Tụ tối thiểu:", self.inp_min_score)
        form.addRow("Giới hạn Spread tối đa:", self.inp_max_spread)
        form.addRow(self.chk_breakeven)
        form.addRow(self.chk_trailing)
        form.addRow(self.chk_session)
        form.addRow(self.chk_news_filter)
        form.addRow("MT5 Login (Tùy chọn):", self.inp_mt5_login)
        form.addRow("MT5 Password (Tùy chọn):", self.inp_mt5_pass)
        form.addRow("MT5 Server (Tùy chọn):", self.inp_mt5_server)

        c_vbox.addLayout(form)

        btn_save = QPushButton("💾 LƯU CẤU HÌNH & CẬP NHẬT LÃI KÉP")
        btn_save.setStyleSheet("background-color: #2563eb; padding: 10px; font-size: 13px;")
        btn_save.clicked.connect(self.save_ui_to_config)
        c_vbox.addWidget(btn_save)
        c_vbox.addStretch()

        layout.addWidget(cfg_box, 4)

        self.tabs.addTab(tab, "🧠 3. Bộ Não AI & Cấu Hình Gọn")

    # -------------------------------------------------------------------------
    # CÁC HÀM TIỆN ÍCH & ĐỒNG BỘ ZERO-JUMP UI (KHÔNG NHẢY VIEW)
    # -------------------------------------------------------------------------
    def _sync_auto_trade_button_ui(self):
        if self.auto_trading_enabled:
            self.btn_auto.setText("⏸️ ĐANG CHẠY AUTO LÃI KÉP (Bấm để dừng)")
            self.btn_auto.setStyleSheet("background-color: #d97706; padding: 6px 14px;")
        else:
            self.btn_auto.setText("▶️ BẬT AUTO TRADE (LÃI KÉP)")
            self.btn_auto.setStyleSheet("background-color: #0d9488; padding: 6px 14px;")

    def _get_effective_min_score(self) -> int:
        sens = str(getattr(self.config, "sensitivity_mode", "BALANCED_SNIPER")).upper()
        if sens == "ACTIVE_WAVE":
            return max(70, int(self.config.min_confluence_score) - 3)
        if sens == "BALANCED_SNIPER":
            return max(72, int(self.config.min_confluence_score) - 2)
        return int(self.config.min_confluence_score)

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

    def on_click_sync_live_candles_only(self):
        if self.engine.connected:
            self.engine._resolve_symbols()
        self.engine.ai_engine = AISelfLearningEngine()
        self.on_timer_tick()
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
        ok, _ = self.engine.connect()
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
            self.scan_timer.start(max(2, self.config.scan_interval_sec) * 1000)
            self.update_live_heartbeat_banner()
            self._schedule_incremental_single_backtest(force_run=True, custom_reason="Khởi tạo chỉ số chuẩn ban đầu")

    def _auto_sync_capital_if_needed(self, force: bool = False):
        summary = self.engine.get_account_summary()
        if not summary:
            return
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

    def append_log(self, text: str):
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
        ):
            spin.blockSignals(True)
            spin.setValue(val)
            spin.blockSignals(False)

        self.inp_daily_dd.setValue(self.config.max_daily_dd_pct)
        self.inp_max_trades.setValue(self.config.max_open_trades)
        self.inp_max_spread.setValue(self.config.max_spread_pips)
        self.chk_breakeven.setChecked(self.config.use_breakeven)
        self.chk_trailing.setChecked(self.config.use_trailing_stop)
        self.chk_session.setChecked(self.config.use_session_filter)
        self.chk_news_filter.setChecked(getattr(self.config, "use_news_filter", True))
        self.inp_mt5_login.setText(str(self.config.mt5_login) if self.config.mt5_login > 0 else "")
        self.inp_mt5_pass.setText(self.config.mt5_password)
        self.inp_mt5_server.setText(self.config.mt5_server)

        self._set_combo_by_data(self.cb_bt_method, self.config.strategy_method)
        if hasattr(self, "cb_live_method"):
            self._set_combo_by_data(self.cb_live_method, self.config.strategy_method)
        self._set_combo_by_data(self.cb_bt_tf, self.current_backtest_tf)
        self._set_combo_by_data(self.cb_bt_horizon, self.current_backtest_days)
        if hasattr(self, "cb_sensitivity"):
            self._set_combo_by_data(
                self.cb_sensitivity, getattr(self.config, "sensitivity_mode", "BALANCED_SNIPER")
            )
        self._update_strategy_badge()

    def _update_strategy_badge(self):
        method_short = STRATEGY_METHODS.get(self.config.strategy_method, self.config.strategy_method).split("(")[0].strip()
        gen = self.engine.ai_engine.state.get("generation", 1) if hasattr(self, "engine") else 1
        pres = self.config.get_real_account_prescription()
        news_summary = (
            self.engine.news_guard.get_upcoming_news_summary_text()
            if hasattr(self, "engine") and hasattr(self.engine, "news_guard")
            else "📰 Lịch Tin Tức: Đã bật bảo vệ 3 tầng"
        )
        self.lbl_strategy_badge.setText(
            f"💰 Vốn Real: ${self.config.initial_capital:,.0f} ({self.config.account_mode})  |  "
            f"🎯 {method_short}  |  ⏱️ Khung: {self.current_backtest_tf}  |  🧠 AI Gen #{gen}"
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
            "use_trailing_stop": bool(self.config.use_trailing_stop),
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
            "risk_pct": ("Rủi ro/lệnh", lambda v: f"{v:.1f}%"),
            "rr_ratio": ("Tỷ lệ R:R", lambda v: f"1:{v:.1f}"),
            "min_confluence_score": ("Điểm lọc", lambda v: f"{v}đ"),
            "atr_sl_multiplier": ("Hệ số SL ATR", lambda v: f"{v:.2f}x"),
            "use_breakeven": ("Khóa BE", lambda v: "Bật" if v else "Tắt"),
            "use_trailing_stop": ("Trailing", lambda v: "Bật" if v else "Tắt"),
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
    ):
        if self._bt_worker is not None and self._bt_worker.isRunning():
            # Đang có 1 luồng chạy -> Ghi đè yêu cầu mới nhất để chạy đúng 1 lần ngay khi luồng hiện tại xong
            self._pending_bt_request = (mode, days, method_key, change_desc, sig_snapshot, auto_apply_best)
            return

        use_ai = self.chk_use_ai.isChecked() if hasattr(self, "chk_use_ai") else True
        self._last_bt_params = dict(sig_snapshot) if sig_snapshot else self._capture_bt_params()
        self._bt_auto_apply_best = auto_apply_best
        self._set_bt_buttons_enabled(False)
        self.pb_backtest.setValue(4)
        self.lbl_bt_progress.setText(f"⏳ Đang xử lý ({change_desc})...")

        if mode == "SINGLE":
            kwargs = {
                "symbols": list(self.config.symbols),
                "days": int(days),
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
                "strategy_method": str(method_key),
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
                "evolve_ai_on_best": bool(auto_apply_best),
                "tf_mode": str(self.current_backtest_tf),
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
                "strategy_method": str(method_key),
            }

        self._bt_worker = BacktestWorker(mode=mode, kwargs=kwargs, days=days, method_key=method_key, change_desc=change_desc)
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
        self._set_bt_buttons_enabled(True)
        self.pb_backtest.setValue(100)

        if isinstance(payload, dict) and "error" not in payload:
            if mode == "SINGLE":
                res = payload
                self.tournament_cache[method_key] = res
                if self.tbl_strategy_ranking.rowCount() == 0:
                    self.tbl_strategy_ranking.setRowCount(1)
                    self._fill_ranking_row(
                        0,
                        {
                            "rank": 1,
                            "method_key": method_key,
                            "method_name": STRATEGY_METHODS.get(method_key, method_key),
                            "tf_mode": res.get("tf_mode", "M15"),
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
                        if it0 and it0.data(Qt.UserRole) == method_key:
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
                                "method_key": method_key,
                                "method_name": STRATEGY_METHODS.get(method_key, method_key),
                                "tf_mode": res.get("tf_mode", "M15"),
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
                self._render_backtest_result_dict(res, days=days, random_window=False)
                self._update_strategy_badge()
                self.lbl_bt_progress.setText(
                    f"✅ Đã tính xong 1 lần ({change_desc}) ➔ {res['total_trades']} lệnh | WR {res['win_rate']:.1f}% | PF {res['profit_factor']:.2f} | Lãi ${res['net_profit']:+.2f}"
                )

            elif mode == "TOURNAMENT":
                comp = payload
                rankings = comp.get("rankings", [])
                self.tournament_cache = comp.get("all_results", {})
                horizon_txt = self._format_horizon_label(days)
                v_scroll = self.tbl_strategy_ranking.verticalScrollBar().value()
                self.tbl_strategy_ranking.setUpdatesEnabled(False)
                self.rank_group.setTitle(
                    f"🏆 BẢNG XẾP HẠNG LÃI KÉP TRONG {horizon_txt} — VỐN GỐC ${self.config.initial_capital:,.0f} (Click dòng bất kỳ để xem lệnh)"
                )
                self.tbl_strategy_ranking.setRowCount(len(rankings))
                for r_idx, r in enumerate(rankings):
                    self._fill_ranking_row(r_idx, r)
                self.tbl_strategy_ranking.verticalScrollBar().setValue(v_scroll)
                self.tbl_strategy_ranking.setUpdatesEnabled(True)

                if getattr(self, "_bt_auto_apply_best", True) and rankings:
                    best_key = comp["best_method"]
                    best_name = comp["best_method_name"]
                    best_res = comp["best_result"]
                    self.config.strategy_method = best_key
                    self.config.backtest_days = days
                    self.config.save()
                    self._set_combo_by_data(self.cb_bt_method, best_key)
                    if hasattr(self, "cb_live_method"):
                        self._set_combo_by_data(self.cb_live_method, best_key)
                    self._last_bt_params = self._capture_bt_params()
                    self.tbl_strategy_ranking.selectRow(0)
                    self._render_backtest_result_dict(best_res, days=days, random_window=False)
                    self._update_strategy_badge()
                    self.append_log(
                        f"👑 [AI TỔNG HỢP {horizon_txt} | Gen#{best_res.get('ai_generation', 1)}] "
                        f"Phương án tối ưu nhất: {best_name} | {best_res.get('total_trades', 0)} lệnh | "
                        f"Số dư Lãi Kép: ${best_res.get('final_balance', 0):,.2f} ({best_res.get('roi_pct', 0):+.1f}%)"
                    )
                elif rankings:
                    cur_res = self.tournament_cache.get(self.config.strategy_method, comp.get("best_result", {}))
                    if cur_res:
                        self._render_backtest_result_dict(cur_res, days=days, random_window=False)
                        self._update_strategy_badge()
                self.lbl_bt_progress.setText(f"✅ Hoàn tất Đua Top 12 Chiến Thuật ({horizon_txt}) — Đã xuất Phương Án Gợi Ý bên dưới!")

            elif mode == "MULTI_HORIZON":
                comp = payload
                rankings = comp.get("rankings", [])
                self.tournament_cache = comp.get("all_results", {})
                strat_label = STRATEGY_METHODS.get(method_key, method_key).split("(")[0].strip()
                v_scroll = self.tbl_strategy_ranking.verticalScrollBar().value()
                self.tbl_strategy_ranking.setUpdatesEnabled(False)
                self.rank_group.setTitle(
                    f"📚 BẢNG KẾT QUẢ HỌC SÂU ĐA CHU KỲ (1 TUẦN ➔ 10 NĂM) — {strat_label} (Click dòng bất kỳ để xem chi tiết lệnh)"
                )
                self.tbl_strategy_ranking.setRowCount(len(rankings))
                for r_idx, r in enumerate(rankings):
                    self._fill_ranking_row(r_idx, r)
                self.tbl_strategy_ranking.verticalScrollBar().setValue(v_scroll)
                self.tbl_strategy_ranking.setUpdatesEnabled(True)
                best_res = comp.get("best_result")
                if best_res:
                    self.tbl_strategy_ranking.selectRow(7 if len(rankings) > 7 else 0)
                    self._render_backtest_result_dict(best_res, days=best_res.get("days", 365), random_window=False)
                    self._update_strategy_badge()
                    self.append_log(
                        f"📚 [HOÀN TẤT HỌC SÂU 12 CHU KỲ TỪ 1 TUẦN ➔ 10 NĂM | Gen#{best_res.get('ai_generation', 1)}] "
                        f"Đã huấn luyện & nâng cấp {strat_label}!"
                    )
                self.lbl_bt_progress.setText("✅ Hoàn tất Huấn Luyện AI Đa Chu Kỳ (1 Tuần ➔ 10 Năm)!")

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
        tf_code = str(self.cb_bt_tf.currentData() or "AUTO")
        if tf_code == self.current_backtest_tf:
            return
        self.current_backtest_tf = tf_code
        self.config.backtest_tf_mode = tf_code
        self.config.save()
        self._update_strategy_badge()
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
        m_key = self.cb_bt_method.currentData() or self.config.strategy_method
        days = int(self.cb_bt_horizon.currentData() or self.current_backtest_days)
        tf_code = str(self.cb_bt_tf.currentData() or self.current_backtest_tf)
        self.current_backtest_days = days
        self.current_backtest_tf = tf_code
        self.config.strategy_method = m_key
        self.config.backtest_days = days
        self.config.backtest_tf_mode = tf_code
        self.config.save()
        if hasattr(self, "cb_live_method"):
            self._set_combo_by_data(self.cb_live_method, m_key)
        self._schedule_incremental_single_backtest(force_run=True, custom_reason="Chạy lại kiểm định phương pháp đang chọn")

    def save_ui_to_config(self):
        raw_syms = [normalize_canonical_symbol(s.strip()) for s in self.inp_symbols.text().split(",") if s.strip()]
        syms = list(dict.fromkeys(raw_syms))
        if syms:
            self.config.symbols = syms
        self.config.initial_capital = float(self.inp_init_cap.value())
        self.config.risk_per_trade_pct = float(self.inp_risk_pct.value())
        self.config.rr_ratio = float(self.inp_rr_ratio.value())
        self.config.max_daily_dd_pct = float(self.inp_daily_dd.value())
        self.config.max_open_trades = int(self.inp_max_trades.value())
        self.config.min_confluence_score = int(self.inp_min_score.value())
        self.config.max_spread_pips = float(self.inp_max_spread.value())
        self.config.use_breakeven = self.chk_breakeven.isChecked()
        self.config.use_trailing_stop = self.chk_trailing.isChecked()
        self.config.use_session_filter = self.chk_session.isChecked()
        self.config.use_news_filter = self.chk_news_filter.isChecked()

        login_txt = self.inp_mt5_login.text().strip()
        self.config.mt5_login = int(login_txt) if login_txt.isdigit() else 0
        self.config.mt5_password = self.inp_mt5_pass.text().strip()
        self.config.mt5_server = self.inp_mt5_server.text().strip()

        self.config.save()
        self._load_config_to_ui()
        if self.engine.connected:
            self.engine._resolve_symbols()
        self.on_timer_tick()
        self._schedule_incremental_single_backtest()
        self.append_log("💾 Đã lưu cấu hình và chỉ tính lại đúng các chỉ số vừa thay đổi (1 lần duy nhất)!")

    def on_mt5_new_data_event(self):
        self.refresh_ai_brain_ui()
        self._update_strategy_badge()

    def refresh_ai_brain_ui(self):
        self.engine.ai_engine = AISelfLearningEngine()
        rules_lines = self.engine.ai_engine.state.get("learned_rules", [])
        if not rules_lines:
            rules_lines = self.engine.ai_engine.synthesize_learned_rules()
        samples = self.engine.ai_engine.state.get("total_samples_learned", 0)
        gen = self.engine.ai_engine.state.get("generation", 1)
        if hasattr(self, "lbl_ai_stats"):
            self.lbl_ai_stats.setText(
                f"🧠 Thế hệ AI: Gen #{gen}  |  Đã học tích lũy: {samples} mẫu giao dịch thực tế  |  "
                f"Nguồn: {self.last_data_source} ({datetime.datetime.now().strftime('%H:%M:%S')})"
            )
            autopsies = self.engine.ai_engine.get_recent_loss_autopsies(limit=6)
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
                        f"  - Chiến lược lần sau: {au.get('next_strategy_vn', '')}"
                    )
                autopsy_sec = (
                    "\n\n=== 🩺 SỔ GIẢI PHẪU LỆNH THUA & CHIẾN LƯỢC KHẮC PHỤC LẦN SAU ===\n\n"
                    + "\n\n".join(a_blocks)
                )
            self._set_text_preserve_scroll(
                self.txt_ai_rules,
                "=== CÔNG THỨC SIÊU PHƯƠNG PHÁP TỔNG HỢP AI & CÁC QUY TẮC ĐÃ HỌC ===\n\n"
                + "\n\n".join(rules_lines)
                + autopsy_sec,
            )

    def sync_all_data_and_ui(self, force_refresh: bool = True):
        if self.engine.connected:
            self.engine._resolve_symbols()
        self.engine.ai_engine = AISelfLearningEngine()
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
            change_desc=f"Đua Top 12 Chiến Thuật ({self._format_horizon_label(days)})",
            auto_apply_best=auto_apply_best,
        )

    def _fill_ranking_row(self, r_idx: int, r: dict):
        rank_no = r.get("rank", r_idx + 1)
        m_key = r["method_key"]
        m_name = r["method_name"]
        tf_tag = r.get("tf_mode", "M15")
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
            m_name,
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
            cell.setData(Qt.UserRole, m_key)
            cell.setTextAlignment(Qt.AlignCenter if c_idx != 1 else Qt.AlignLeft | Qt.AlignVCenter)
            if rank_no == 1:
                cell.setForeground(QColor("#4ade80"))
            elif r["net_profit"] > 0:
                cell.setForeground(QColor("#38bdf8"))
            else:
                cell.setForeground(QColor("#f87171"))
            self.tbl_strategy_ranking.setItem(r_idx, c_idx, cell)

    def _update_single_method_in_ranking_table(self, m_key: str, res: dict):
        for r_idx in range(self.tbl_strategy_ranking.rowCount()):
            first_item = self.tbl_strategy_ranking.item(r_idx, 0)
            if first_item and first_item.data(Qt.UserRole) == m_key:
                rank_txt = first_item.text()
                rank_no = 1 if "#1" in rank_txt else (2 if "#2" in rank_txt else r_idx + 1)
                updated_row = {
                    "rank": rank_no,
                    "method_key": m_key,
                    "method_name": STRATEGY_METHODS.get(m_key, m_key),
                    "tf_mode": res.get("tf_mode", "M15"),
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
        m_key = item.data(Qt.UserRole)
        if not m_key:
            return
        if str(m_key).startswith("HORIZON_"):
            cached_res = self.tournament_cache.get(m_key)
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
        self.config.strategy_method = m_key
        self.config.save()
        self._set_combo_by_data(self.cb_bt_method, m_key)
        if hasattr(self, "cb_live_method"):
            self._set_combo_by_data(self.cb_live_method, m_key)
        cached_m = self.tournament_cache.get(m_key)
        if cached_m and cached_m.get("recommendation"):
            self._last_bt_params = self._capture_bt_params()
            self._render_backtest_result_dict(cached_m, days=self.current_backtest_days, random_window=False)
            self._update_strategy_badge()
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

    def _render_recommendation_box(self, rec: dict):
        self._latest_recommendation = rec if isinstance(rec, dict) else None
        if not hasattr(self, "lbl_bt_recommendation"):
            return
        if not self._latest_recommendation:
            self.lbl_bt_recommendation.setText(
                "💡 <b>PHƯƠNG ÁN GỢI Ý SAU BACKTEST:</b> Bấm <b>⚡ Backtest Nhanh</b> hoặc chỉnh 1 thông số bất kỳ để xem đề xuất tối ưu."
            )
            self.btn_apply_rec.setEnabled(False)
            return

        grade = str(rec.get("grade", "GOOD")).upper()
        if grade == "EXCELLENT":
            bg, bd = "#052e16", "#10b981"
        elif grade == "CAUTION":
            bg, bd = "#450a0a", "#ef4444"
        else:
            bg, bd = "#2e1d05", "#f59e0b"
        self.rec_frame.setStyleSheet(
            f"background-color: {bg}; border: 1px solid {bd}; border-radius: 8px; padding: 5px 10px;"
        )
        self.lbl_bt_recommendation.setText(rec.get("compact_html", ""))
        has_up = bool(rec.get("has_upgrade", False))
        self.btn_apply_rec.setEnabled(has_up)
        if has_up:
            self.btn_apply_rec.setText("✨ Áp Dụng Phương Án Gợi Ý Sang Live")
            self.btn_apply_rec.setStyleSheet(
                "background-color: #059669; color: #ffffff; font-weight: bold; padding: 8px 14px; border-radius: 6px; border: none;"
            )
        else:
            self.btn_apply_rec.setText("✅ Chỉ Số Hiện Tại Đã Tối Ưu")
            self.btn_apply_rec.setStyleSheet(
                "background-color: #1e293b; color: #4ade80; font-weight: bold; padding: 8px 14px; border-radius: 6px; border: 1px solid #16a34a;"
            )

    def on_apply_recommendation_clicked(self):
        rec = self._latest_recommendation
        if not rec or not rec.get("suggested_config"):
            return
        sug = rec["suggested_config"]
        self.config.strategy_method = str(sug.get("strategy_method", self.config.strategy_method))
        self.current_backtest_tf = str(sug.get("tf_mode", self.current_backtest_tf))
        self.config.backtest_tf_mode = self.current_backtest_tf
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
            f"✨ ĐÃ ÁP DỤNG PHƯƠNG ÁN GỢI Ý TỐI ƯU SANG LIVE: "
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
        self.engine.ai_engine = AISelfLearningEngine()
        gen = res.get("ai_generation", 1)

        label_period = self._format_horizon_label(days, random_window=random_window)
        method_name = res.get("strategy_method_name", STRATEGY_METHODS.get(self.config.strategy_method, ""))
        sign = "+" if res["net_profit"] >= 0 else ""
        mult = res["final_balance"] / max(res["initial_capital"], 1.0)

        # Cập nhật 4 Thẻ KPI Đánh giá độ chính xác AI & Kỳ vọng Acc Real
        raw_wr = res.get("raw_win_rate", res.get("win_rate", 0.0))
        raw_pf = res.get("raw_profit_factor", res.get("profit_factor", 0.0))
        veto_acc = res.get("ai_veto_accuracy", 0.0)
        v_hard = int(res.get("ai_veto_hard_losses", res.get("ai_veto_losses", 0)))
        v_fake = int(res.get("ai_veto_fakeouts", 0))
        cap_skips = int(res.get("capital_skip_count", 0))
        self.kpi_compound.setText(
            f"${res['initial_capital']:,.0f} ➔ ${res['final_balance']:,.2f} ({sign}${res['net_profit']:,.2f} | {mult:.2f}x | {sign}{res['roi_pct']:.1f}%)"
        )
        self.kpi_winrate.setText(
            f"WR: {raw_wr:.1f}% ➔ {res['win_rate']:.1f}% ({res['wins']}W / {res['losses']}L — {res['total_trades']} lệnh [{res.get('tf_mode', 'M15')}])"
        )
        self.kpi_pf_dd.setText(
            f"PF: {raw_pf:.2f} ➔ {res['profit_factor']:.2f}  |  Max DD: {res['max_dd_pct']}%"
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
            f"📋 CHI TIẾT {res['total_trades']} LỆNH LÃI KÉP — {method_name.split('(')[0].strip()}  |  " + "   ".join(p_parts)
        )

        if hasattr(self, "lbl_ai_stats"):
            self.lbl_ai_stats.setText(
                f"🧠 Siêu Tổ Hợp LightGBM + PyTorch Attention 18D (Gen #{gen})  |  Đã học: {res.get('ai_samples', 0)} mẫu ({self.last_data_source})  |  "
                f"Chặn {res.get('ai_veto_count', 0)} bẫy (+{res.get('ai_saved_r', 0)}R)"
            )
            rules_lines = res.get("learned_rules", [])
            self._set_text_preserve_scroll(
                self.txt_ai_rules,
                "=== CÔNG THỨC SIÊU PHƯƠNG PHÁP TỔNG HỢP AI & CÁC QUY TẮC ĐÃ HỌC ===\n\n"
                + "\n\n".join(rules_lines),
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
        self.tbl_bt.verticalScrollBar().setValue(v_scroll)
        self.tbl_bt.horizontalScrollBar().setValue(h_scroll)
        self.tbl_bt.setUpdatesEnabled(True)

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
                self.lbl_conn_status.setText("🟢 ĐÃ KẾT NỐI EXNESS MT5")
                self.lbl_conn_status.setStyleSheet("font-size: 13px; font-weight: bold; color: #4ade80; border: none;")
                self.btn_connect.setText("🔌 Ngắt Kết Nối")
                self.auto_trading_enabled = bool(getattr(self.config, "auto_trade_enabled", False))
                self._sync_auto_trade_button_ui()
                self.sync_all_data_and_ui(force_refresh=True)
                self.scan_timer.start(max(2, self.config.scan_interval_sec) * 1000)
            else:
                QMessageBox.warning(
                    self,
                    "Chưa Kết Nối Được Exness MT5",
                    "Hãy mở phần mềm MetaTrader 5 Exness và đăng nhập tài khoản trước khi kết nối!",
                )
        else:
            self.user_manually_disconnected = True
            self.auto_trading_enabled = False
            self._sync_auto_trade_button_ui()
            self.engine.disconnect()
            self.lbl_conn_status.setText("🟡 ĐÃ NGẮT KẾT NỐI MT5")
            self.btn_connect.setText("🔌 Kết Nối MT5")

    def fire_test_order_mt5(self):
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
        if not self.engine.connected:
            ok, _ = self.engine.connect()
            if not ok:
                self.toggle_connection()
                return
            self._auto_sync_capital_if_needed()
            self.lbl_conn_status.setText("🟢 ĐÃ KẾT NỐI EXNESS MT5")
            self.btn_connect.setText("🔌 Ngắt Kết Nối")
            self.scan_timer.start(max(2, self.config.scan_interval_sec) * 1000)

        self.auto_trading_enabled = not self.auto_trading_enabled
        self.config.auto_trade_enabled = self.auto_trading_enabled
        self.config.save()
        if self.auto_trading_enabled:
            self.btn_auto.setText("⏸️ ĐANG CHẠY AUTO LÃI KÉP (Bấm để dừng)")
            self.btn_auto.setStyleSheet("background-color: #d97706; padding: 6px 14px;")
            method_label = STRATEGY_METHODS.get(self.config.strategy_method, self.config.strategy_method)
            self.append_log(f"🚀 ĐÃ BẬT AUTO TRADE LÃI KÉP TRÊN EXNESS MT5 | Phương pháp: {method_label}")
            self.on_timer_tick()
        else:
            self.btn_auto.setText("▶️ BẬT AUTO TRADE (LÃI KÉP)")
            self.btn_auto.setStyleSheet("background-color: #0d9488; padding: 6px 14px;")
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

    def update_live_heartbeat_banner(self):
        """Cập nhật thanh nhịp tim mỗi 1 giây để người dùng luôn thấy rõ tool đang sống, đang quét & lý do Vào/Chờ lệnh"""
        if not hasattr(self, "lbl_heartbeat_status"):
            return
        self.heartbeat_pulse_toggle = not self.heartbeat_pulse_toggle
        interval_s = max(2, int(self.config.scan_interval_sec))

        if not self.engine.connected:
            dot = "🟡" if self.heartbeat_pulse_toggle else "⚪"
            self.heartbeat_frame.setStyleSheet(
                "background-color: #1e1b4b; border: 1px solid #6366f1; border-radius: 6px; padding: 3px 10px;"
            )
            self.lbl_heartbeat_status.setStyleSheet("font-size: 12px; font-weight: bold; color: #a5b4fc; border: none;")
            self.lbl_heartbeat_status.setText(
                f"{dot} CHẾ ĐỘ OFFLINE / BACKTEST — Chưa kết nối MT5 (Bấm [🔌 Kết Nối MT5] góc trên để quét nến trực tiếp)"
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
            self.heartbeat_frame.setStyleSheet(
                "background-color: #052e16; border: 1px solid #22c55e; border-radius: 6px; padding: 3px 10px;"
            )
            self.lbl_heartbeat_status.setStyleSheet("font-size: 12px; font-weight: bold; color: #4ade80; border: none;")
            self.lbl_heartbeat_status.setText(
                f"{dot} ĐANG QUÉT LIVE #{cyc} (Quét tiếp sau {remain_s}s • Lúc {sync_str})  |  "
                f"🚀 AUTO TRADE: ĐANG BẬT — Sẵn sàng tự vào lệnh (Đang mở: {self.last_open_positions_count}/{self.config.max_open_trades})"
                f"{top_hint}"
            )
        else:
            dot = "🟠" if self.heartbeat_pulse_toggle else "⏸️"
            self.heartbeat_frame.setStyleSheet(
                "background-color: #2e1d05; border: 1px solid #f59e0b; border-radius: 6px; padding: 3px 10px;"
            )
            self.lbl_heartbeat_status.setStyleSheet("font-size: 12px; font-weight: bold; color: #fbbf24; border: none;")
            self.lbl_heartbeat_status.setText(
                f"{dot} ĐANG QUÉT RADAR #{cyc} (Quét tiếp sau {remain_s}s • Lúc {sync_str})  |  "
                f"⚠️ AUTO TRADE ĐANG TẮT — Hãy bấm nút [▶️ BẬT AUTO TRADE] góc trên phải để cho phép vào lệnh!"
                f"{top_hint}"
            )

    def on_scanner_row_clicked(self, row, _col):
        item = self.tbl_scanner.item(row, 0)
        if item:
            self.selected_scanner_symbol = item.text().strip()
            self._render_scan_decision_report(self.last_scan_rows_cache)

    def _render_scan_decision_report(self, rows):
        if not hasattr(self, "txt_scan_report"):
            return
        if not rows:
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

        self._set_text_preserve_scroll(self.txt_scan_report, "\n\n".join(blocks))

    def on_manual_inspect_all(self):
        """Chạy kiểm tra toàn bộ chỉ số, trend, AI, tin tức, vốn & MT5 Algo ngay lập tức và in báo cáo đầy đủ."""
        self.append_log("🔍 Đang thực hiện kiểm tra chuyên sâu toàn bộ chỉ số, Trend, AI & điều kiện vào lệnh cho mọi cặp...")
        if self.engine.connected:
            summary = self.engine.get_account_summary()
            if summary:
                algo_tag = "Algo MT5: BẬT ✅" if summary.get("algo_ready", summary.get("trade_expert")) else "Algo MT5: TẮT ⚠️"
                pnl_sign = "+" if summary["profit"] >= 0 else ""
                self.lbl_account.setText(
                    f"TK #{summary['login']} ({summary['server']}) | Balance: ${summary['balance']:,.2f} | "
                    f"Equity: ${summary['equity']:,.2f} ({pnl_sign}${summary['profit']:,.2f}) | {algo_tag}"
                )
            positions = self.engine.manage_open_positions()
            self.last_open_positions_count = len(positions)
            self._populate_positions_table(positions)
            scan_rows = self.engine.scan_and_trade(auto_execute=self.auto_trading_enabled, log_full_report=True)
        else:
            scan_rows = scan_live_demo_market(self.config.symbols, self.config)
            lines = ["📋 [BÁO CÁO KIỂM TRA OFFLINE TOÀN DIỆN]:"]
            for row in scan_rows:
                top_fail = row["failed_factors"][0] if row.get("failed_factors") else "Đủ chuẩn kỹ thuật"
                lines.append(
                    f"   • {row['symbol']} [{row.get('entry_tf', 'M15')}]: {row.get('decision_label', row.get('status'))} | "
                    f"Trend={row['h1_trend']} | ADX={row['adx']} | RSI={row['rsi']} | "
                    f"Điểm={row['score']}/100 | Win Dự Kiến={row.get('est_winrate', 50.0):.1f}% | Lý do: {top_fail}"
                )
            self.append_log("\n".join(lines))

        self.last_scan_rows_cache = scan_rows
        self._populate_scanner_table(scan_rows)
        self._render_scan_decision_report(scan_rows)
        self.update_live_heartbeat_banner()

    def on_timer_tick(self):
        if not self.user_manually_disconnected and not self.engine.connected:
            if self.engine.ensure_connected(quiet=True):
                self._auto_sync_capital_if_needed()
                self.lbl_conn_status.setText("🟢 ĐÃ KẾT NỐI EXNESS MT5")
                self.lbl_conn_status.setStyleSheet("font-size: 13px; font-weight: bold; color: #4ade80; border: none;")
                self.btn_connect.setText("🔌 Ngắt Kết Nối")
                self.auto_trading_enabled = bool(getattr(self.config, "auto_trade_enabled", False))
                self._sync_auto_trade_button_ui()
                self.tabs.setCurrentIndex(1)
                self.append_log("🔄 Đã tự động kết nối Exness MT5 & khôi phục trạng thái Auto Trade thành công!")

        if not self.engine.connected:
            rows = scan_live_demo_market(self.config.symbols, self.config)
            self.last_scan_rows_cache = rows
            self._populate_scanner_table(rows)
            self._render_scan_decision_report(rows)
            self.update_live_heartbeat_banner()
            return

        now_str = datetime.datetime.now().strftime("%H:%M:%S")
        summary = self.engine.get_account_summary()
        if summary is None and not self.user_manually_disconnected:
            if not self.engine.ensure_connected(quiet=True):
                self.lbl_conn_status.setText("🟡 ĐANG TỰ KẾT NỐI LẠI MT5...")
                self.update_live_heartbeat_banner()
                return
            summary = self.engine.get_account_summary()

        if summary:
            if getattr(self.engine, "account_or_capital_changed_flag", False):
                self.engine.account_or_capital_changed_flag = False
                self._load_config_to_ui()
                if hasattr(self, "_update_strategy_badge"):
                    self._update_strategy_badge()
            algo_tag = "Algo MT5: BẬT ✅" if summary.get("algo_ready", summary.get("trade_expert")) else "Algo MT5: TẮT ⚠️"
            pnl_sign = "+" if summary["profit"] >= 0 else ""
            self.lbl_account.setText(
                f"TK #{summary['login']} ({summary['server']}) | Balance: ${summary['balance']:,.2f} | "
                f"Equity: ${summary['equity']:,.2f} ({pnl_sign}${summary['profit']:,.2f}) | {algo_tag}"
            )
            self.lbl_live_equity.setText(
                f"💰 Balance: ${summary['balance']:,.2f}  |  Equity Lãi Kép: ${summary['equity']:,.2f} ({pnl_sign}${summary['profit']:,.2f})  |  "
                f"Sụt giảm ngày: {summary['daily_dd_pct']:.2f}% / Khóa {self.config.max_daily_dd_pct:.1f}%  |  Đồng bộ: {now_str}"
            )

        positions = self.engine.manage_open_positions()
        self.last_open_positions_count = len(positions)
        self._populate_positions_table(positions)

        scan_rows = self.engine.scan_and_trade(auto_execute=self.auto_trading_enabled)
        self.last_scan_rows_cache = scan_rows
        cyc = int(getattr(self.engine, "scan_cycle_count", 0))
        eff_thr = self._get_effective_min_score()
        sens_short = SENSITIVITY_MODES.get(
            getattr(self.config, "sensitivity_mode", "BALANCED_SNIPER"), "⚖️ Cân Bằng"
        ).split("(")[0].strip()
        mode_tag = "🚀 AUTO TRADE: ĐANG BẬT" if self.auto_trading_enabled else "⏸️ CHỈ QUÉT RADAR (Chưa bật Auto Trade)"
        self.scanner_group.setTitle(
            f"📡 RADAR TRỰC TIẾP — Chu kỳ #{cyc} ({now_str})  |  {mode_tag}  |  {sens_short} (Ngưỡng >= {eff_thr}/100)"
        )
        self._populate_scanner_table(scan_rows)
        self._render_scan_decision_report(scan_rows)
        self.update_live_heartbeat_banner()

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
            vals = [
                item["symbol"],
                str(item["price"]),
                f"{item['spread_pips']} p",
                item["h1_trend"],
                str(item["adx"]),
                str(item["rsi"]),
                f"{item['score']} / 100",
                f"{est_wr:.1f}%",
                f"SL {item['sl_pips']}p / TP {item['tp_pips']}p",
                f"{item['lot']} lot",
                f"{st_txt}  •  {item['reasons']}",
            ]
            for c_idx, text in enumerate(vals):
                cell = self.tbl_scanner.item(r_idx, c_idx)
                if cell is None:
                    cell = QTableWidgetItem(text)
                    cell.setTextAlignment(Qt.AlignCenter if c_idx < 10 else Qt.AlignLeft | Qt.AlignVCenter)
                    self.tbl_scanner.setItem(r_idx, c_idx, cell)
                else:
                    cell.setText(text)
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

        if 0 <= cur_row < len(rows):
            self.tbl_scanner.setCurrentCell(cur_row, 0)
        self.tbl_scanner.verticalScrollBar().setValue(v_scroll)
        self.tbl_scanner.setUpdatesEnabled(True)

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

        if 0 <= cur_row < len(positions):
            self.tbl_positions.setCurrentCell(cur_row, 0)
        self.tbl_positions.verticalScrollBar().setValue(v_scroll)
        self.tbl_positions.setUpdatesEnabled(True)
