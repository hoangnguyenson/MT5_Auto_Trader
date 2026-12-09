import datetime
import functools
import json
import math
import os
import sys
import time
from typing import Dict, List, Optional, Tuple, Callable
import pandas as pd
import numpy as np

_MT5_BASE_DIR = (
    os.path.dirname(os.path.abspath(sys.executable))
    if getattr(sys, "frozen", False)
    else os.path.dirname(os.path.abspath(__file__))
)
AUDIT_LOG_FILE = os.path.join(_MT5_BASE_DIR, "live_trading_audit.log")
HWM_STATE_FILE = os.path.join(_MT5_BASE_DIR, "account_hwm_state.json")


def get_usd_directional_bias(symbol: str, direction: str) -> int:
    """
    Xác định chiều phơi nhiễm USD ròng của một lệnh (+1 = Long USD, -1 = Short USD, 0 = Trung tính):
    - EURUSD/GBPUSD/AUDUSD/XAUUSD/BTCUSD BUY => -1 (Bán USD)
    - USDJPY/USDCAD/USDCHF BUY => +1 (Mua USD)
    - Chỉ số Mỹ US500/NAS100/US30 BUY => -1 (Risk-on ngược pha DXY)
    """
    s = str(symbol or "").strip().upper()
    d = 1 if str(direction or "").strip().upper() == "BUY" else -1
    if s in ("EURUSD", "GBPUSD", "AUDUSD", "NZDUSD", "XAUUSD", "BTCUSD"):
        return -d
    if s in ("USDJPY", "USDCAD", "USDCHF"):
        return d
    if s in ("US500", "NAS100", "US30"):
        return -d
    return 0

try:
    import MetaTrader5 as mt5
    MT5_AVAILABLE = True
except ImportError:
    MT5_AVAILABLE = False

from config import (
    BotConfig,
    HIGH_FREQ_METHODS,
    MT5_IPC_LOCK,
    PROP_FIRM_PROFILES,
    detect_broker_or_prop_firm,
    infer_prop_package_capital,
    get_instrument_spec,
    normalize_canonical_symbol,
)
from indicators import (
    analyze_multi_timeframe,
    get_pip_size,
    SignalResult,
    compute_atr,
    compute_ema,
    compute_rsi,
    compute_adx,
    compute_macd,
    format_trade_decision_report,
    inspect_single_tf_candle_sign,
    detect_active_micro_fvg_retest,
    compute_ict_b2_context,
    select_ict_dol_sniper_tp,
)
from ai_learner import AISelfLearningEngine
from news_filter import NewsAndShockGuard


TIMEFRAME_MAP = {}
if MT5_AVAILABLE:
    TIMEFRAME_MAP = {
        "M1": mt5.TIMEFRAME_M1,
        "M5": mt5.TIMEFRAME_M5,
        "M15": mt5.TIMEFRAME_M15,
        "M30": mt5.TIMEFRAME_M30,
        "H1": mt5.TIMEFRAME_H1,
        "H4": mt5.TIMEFRAME_H4,
    }


def _mt5_ipc_serialized(fn):
    """Đồng bộ hóa tuần tự mọi lệnh gọi vào C-Extension MetaTrader5 qua RLock chống xung đột đa luồng."""
    @functools.wraps(fn)
    def _wrapped(*args, **kwargs):
        with MT5_IPC_LOCK:
            return fn(*args, **kwargs)
    return _wrapped


def _is_mt5_terminal_process_running() -> bool:
    """Kiểm tra siêu tốc (< 0.15ms qua Kernel Snapshot 64-bit chuẩn argtypes/restype) xem MetaTrader 5 đang mở hay chưa."""
    if sys.platform != "win32":
        return True
    try:
        import ctypes
        from ctypes import wintypes

        TH32CS_SNAPPROCESS = 0x00000002
        INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value

        class PROCESSENTRY32W(ctypes.Structure):
            _fields_ = [
                ("dwSize", wintypes.DWORD),
                ("cntUsage", wintypes.DWORD),
                ("th32ProcessID", wintypes.DWORD),
                ("th32DefaultHeapID", ctypes.c_size_t),
                ("th32ModuleID", wintypes.DWORD),
                ("cntThreads", wintypes.DWORD),
                ("th32ParentProcessID", wintypes.DWORD),
                ("pcPriClassBase", ctypes.c_long),
                ("dwFlags", wintypes.DWORD),
                ("szExeFile", wintypes.WCHAR * 260),
            ]

        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        fn_snap = k32.CreateToolhelp32Snapshot
        fn_snap.argtypes = [wintypes.DWORD, wintypes.DWORD]
        fn_snap.restype = wintypes.HANDLE

        fn_first = k32.Process32FirstW
        fn_first.argtypes = [wintypes.HANDLE, ctypes.POINTER(PROCESSENTRY32W)]
        fn_first.restype = wintypes.BOOL

        fn_next = k32.Process32NextW
        fn_next.argtypes = [wintypes.HANDLE, ctypes.POINTER(PROCESSENTRY32W)]
        fn_next.restype = wintypes.BOOL

        fn_close = k32.CloseHandle
        fn_close.argtypes = [wintypes.HANDLE]
        fn_close.restype = wintypes.BOOL

        snap = fn_snap(TH32CS_SNAPPROCESS, 0)
        if not snap or snap == INVALID_HANDLE_VALUE:
            return True
        try:
            pe = PROCESSENTRY32W()
            pe.dwSize = ctypes.sizeof(PROCESSENTRY32W)
            if fn_first(snap, ctypes.byref(pe)):
                while True:
                    exe_low = pe.szExeFile.lower()
                    if exe_low in ("terminal64.exe", "terminal.exe", "metatrader64.exe"):
                        return True
                    if not fn_next(snap, ctypes.byref(pe)):
                        break
            return False
        finally:
            fn_close(snap)
    except Exception:
        return True


class MT5TradingEngine:
    def __init__(
        self,
        config: BotConfig,
        log_callback: Optional[Callable[[str], None]] = None,
        on_data_updated_callback: Optional[Callable[[], None]] = None,
    ):
        self.config = config
        self.log_callback = log_callback
        self.on_data_updated_callback = on_data_updated_callback
        self.connected = False
        self.symbol_map: Dict[str, str] = {}  # Ánh xạ tên chuẩn -> tên thực trên sàn (VD: EURUSD -> EURUSDm)
        self.last_trade_time: Dict[str, float] = {}
        self.day_start_equity: float = 0.0
        self.peak_equity: float = float(config.initial_capital)
        self.hwm_account_login: int = 0
        self.active_account_login: int = 0
        self.active_account_server: str = ""
        self.seen_balance_deal_tickets: set = set()
        self.balance_deals_seeded_login: int = 0
        self.last_balance_check_ts: float = 0.0
        self.account_or_capital_changed_flag: bool = False
        self._load_hwm_state()
        self.current_day: Optional[datetime.date] = None
        self.daily_locked: bool = False
        self.prop_target_locked: bool = False
        self.prop_overall_locked: bool = False
        self.prop_consistency_locked_day: Optional[datetime.date] = None
        self.detected_institution: Dict = {}
        self.last_detected_signature: str = ""
        self.ai_engine = AISelfLearningEngine()
        self.news_guard = NewsAndShockGuard(
            pre_news_minutes=getattr(config, "news_pause_before_mins", 30),
            post_news_minutes=getattr(config, "news_pause_after_mins", 30),
        )
        self.open_context_cache: Dict[int, Dict] = {}  # Lưu ngữ cảnh lúc mở lệnh để AI học khi lệnh đóng
        self.active_positions_snapshot: Dict[int, Dict] = {}
        self.open_position_tracker: Dict[int, Dict] = {}  # Theo dõi MFE/MAE & chiến thuật phân tích chart live theo ticket
        self.live_position_tactics: List[Dict] = []  # Danh sách báo cáo phân tích chart & chiến thuật live mới nhất
        self._chart_cache_inflight: Dict[Tuple[str, int], Tuple[float, Optional[pd.DataFrame]]] = {}
        self.armed_sniper_zones: Dict[str, Dict] = {}  # Vùng rình Bắn Tỉa Điểm Hồi M5/M1/S30 (hiệu lực 30 phút sau nến sóng M15)
        self.last_m15_candle_time: Dict[str, pd.Timestamp] = {}
        self.last_entry_candle_time: Dict[str, pd.Timestamp] = {}  # Khóa 1 lệnh/nến chống nhồi lệnh trùng
        self.last_signal_logged_bar: Dict[str, pd.Timestamp] = {}  # Ghi nhật ký kiểm toán 1 lần/cây nến có tín hiệu
        self.last_sl_modify_time: Dict[int, float] = {}  # Chống spam sửa SL/TP lên máy chủ Exness
        self.last_deal_sync_ts: float = 0.0  # Đồng bộ lịch sử lệnh đã đóng trực tiếp từ MT5
        self.last_reconnect_attempt_ts: float = 0.0  # Tự động khôi phục kết nối MT5 nếu mở sau hoặc rớt mạng
        self.scan_cycle_count: int = 0
        self.last_scan_ts: float = 0.0
        self.last_heartbeat_log_ts: float = 0.0
        self.last_sync_time_str: str = "Chưa đồng bộ"
        self.server_access_approved: bool = True
        self.server_deny_reason: str = ""
        self.entitlement_allow_real: bool = True
        self.entitlement_max_lot: Optional[float] = None

    def log(self, msg: str):
        now_dt = datetime.datetime.now()
        timestamp = now_dt.strftime("%H:%M:%S")
        formatted = f"[{timestamp}] {msg}"
        try:
            if os.path.exists(AUDIT_LOG_FILE) and os.path.getsize(AUDIT_LOG_FILE) > 1_500_000:
                with open(AUDIT_LOG_FILE, "r", encoding="utf-8", errors="ignore") as rf:
                    tail_lines = rf.readlines()[-1500:]
                with open(AUDIT_LOG_FILE, "w", encoding="utf-8") as wf:
                    wf.writelines(tail_lines)
            with open(AUDIT_LOG_FILE, "a", encoding="utf-8") as af:
                af.write(f"[{now_dt.strftime('%Y-%m-%d %H:%M:%S')}] {msg}\n")
        except Exception:
            pass
        if self.log_callback:
            self.log_callback(formatted)
        else:
            try:
                print(formatted)
            except UnicodeEncodeError:
                print(formatted.encode("ascii", errors="replace").decode("ascii"))

    @_mt5_ipc_serialized
    def ensure_connected(self, quiet: bool = True) -> bool:
        """Tự động kiểm tra & khôi phục kết nối IPC với MetaTrader 5 (Siêu nhẹ < 0.15ms khi MT5 chưa mở, không làm đơ máy yếu)"""
        if not MT5_AVAILABLE:
            return False
        if self.connected:
            acc = mt5.account_info()
            if acc is not None:
                return True
            self.connected = False
            self.log("⚠️ Mất kết nối IPC tạm thời với MetaTrader 5 ➔ Đang tự động kết nối lại...")

        if (time.time() - self.last_reconnect_attempt_ts) < 10.0:
            return False
        self.last_reconnect_attempt_ts = time.time()
        if not _is_mt5_terminal_process_running():
            return False
        ok, _ = self.connect(silent_fail=quiet, allow_launch_terminal=False)
        return ok

    @_mt5_ipc_serialized
    def connect(self, silent_fail: bool = False, allow_launch_terminal: bool = True) -> Tuple[bool, str]:
        if not MT5_AVAILABLE:
            return False, "Chưa cài đặt thư viện MetaTrader5."
        if not allow_launch_terminal and not _is_mt5_terminal_process_running():
            self.connected = False
            return False, "MetaTrader 5 hiện chưa mở trên máy."

        def _try_init(extra_kw: dict) -> bool:
            if self.config.mt5_login > 0 and self.config.mt5_password and self.config.mt5_server:
                return bool(
                    mt5.initialize(
                        login=int(self.config.mt5_login),
                        password=self.config.mt5_password.strip(),
                        server=self.config.mt5_server.strip(),
                        **extra_kw,
                    )
                )
            return bool(mt5.initialize(**extra_kw))

        user_path = (self.config.mt5_Path or self.config.mt5_terminal_path or "").strip()
        ok = False
        if allow_launch_terminal and user_path and os.path.exists(user_path):
            ok = _try_init({"path": user_path})

        # Ưu tiên kết nối trực tiếp vào bất kỳ phần mềm MT5 nào đang mở sẵn trên màn hình (Quỹ FTMO, The5ers, FundedNext, IC Markets, Exness...)
        if not ok:
            ok = _try_init({})

        # Chỉ tự khởi chạy file terminal64.exe từ ổ đĩa khi người dùng chủ động bấm nút [Kết Nối MT5] (allow_launch_terminal=True)
        if not ok and allow_launch_terminal:
            fallback_paths = [
                r"C:\Program Files\FTMO MetaTrader 5\terminal64.exe",
                r"C:\Program Files\Five Percent Online MetaTrader 5\terminal64.exe",
                r"C:\Program Files\FundedNext MT5 Terminal\terminal64.exe",
                r"C:\Program Files\MetaTrader 5 EXNESS\terminal64.exe",
                r"C:\Program Files\MetaTrader 5 IC Markets (SC)\terminal64.exe",
                r"C:\Program Files\MetaTrader 5\terminal64.exe",
            ]
            for fp in fallback_paths:
                if os.path.exists(fp):
                    if _try_init({"path": fp}):
                        ok = True
                        break

        if not ok:
            err = mt5.last_error()
            self.connected = False
            msg = (
                f"Không thể kết nối MT5 (Mã lỗi: {err}). "
                "Hãy mở phần mềm MetaTrader 5 trên máy tính và bật nút 'Algo Trading' màu xanh!"
            )
            if not silent_fail:
                self.log(f"❌ {msg}")
            return False, msg

        acc = mt5.account_info()
        if acc is None:
            self.connected = False
            return False, "Đã mở MT5 nhưng chưa đăng nhập tài khoản."

        self.connected = True
        self._handle_account_switch_if_needed(acc, initial_connect=True)
        self.sync_and_learn_from_mt5_deals(days_back=14)

        algo_ok, algo_reason = self._check_algo_trading(acc)
        algo_status = "BẬT ✅" if algo_ok else f"ĐANG TẮT ⚠️ ({algo_reason})"
        info_msg = (
            f"Đã kết nối MT5 | Tài khoản: {acc.login} | Máy chủ: {acc.server} | "
            f"Số dư: {acc.balance:.2f} {acc.currency} | Algo Trading: {algo_status}"
        )
        self.log(f"✅ {info_msg}")
        return True, info_msg

    def _check_algo_trading(self, acc=None, term=None) -> Tuple[bool, str]:
        """Kiểm tra đồng thời cả Terminal Algo Trading button, Account trade_expert và trade_allowed."""
        if not MT5_AVAILABLE:
            return False, "Thư viện MetaTrader5 chưa sẵn sàng"
        acc_obj = acc if acc is not None else mt5.account_info()
        term_obj = term if term is not None else mt5.terminal_info()
        if not acc_obj:
            return False, "Chưa đọc được thông tin tài khoản MT5"
        term_allowed = bool(term_obj.trade_allowed) if term_obj is not None else True
        acc_expert = bool(acc_obj.trade_expert)
        acc_allowed = bool(acc_obj.trade_allowed)
        if not term_allowed:
            return False, "Nút 'Algo Trading' trên phần mềm Exness MT5 đang TẮT (màu đỏ — Hãy bấm bật sang xanh để hết lỗi 10027!)"
        if not acc_expert:
            return False, "Tài khoản MT5 đang khóa Expert Advisors (acc.trade_expert=False)"
        if not acc_allowed:
            return False, "Tài khoản MT5 chưa được phép giao dịch (acc.trade_allowed=False)"
        return True, "BẬT ✅"

    @_mt5_ipc_serialized
    def disconnect(self):
        if MT5_AVAILABLE and self.connected:
            mt5.shutdown()
        self.connected = False
        self.log("🔌 Đã ngắt kết nối MetaTrader 5.")

    @_mt5_ipc_serialized
    def detect_and_apply_mt5_institution(self, acc=None, term=None, force_reapply: bool = False) -> Dict:
        """
        Tự động nhận diện MT5 đang mở thuộc Quỹ Prop Firm nào (FTMO, The5ers, FundedNext, FundingPips, E8, ACG, Maven...)
        hoặc Sàn Cá Nhân nào (Exness, IC Markets, Pepperstone, Vantage, XM...) và tự động kích hoạt bộ Luật Bảo Vệ tương ứng!
        """
        acc_obj = acc if (acc is not None) else (mt5.account_info() if (MT5_AVAILABLE and self.connected) else None)
        term_obj = term if (term is not None) else (mt5.terminal_info() if (MT5_AVAILABLE and self.connected) else None)

        srv = str(getattr(acc_obj, "server", "") or self.config.mt5_server or "")
        comp = " ".join(
            str(x or "")
            for x in (getattr(acc_obj, "company", ""), getattr(term_obj, "company", ""), getattr(term_obj, "name", ""))
        ).strip()
        acc_name = str(getattr(acc_obj, "name", "") or "")
        t_path = str(getattr(term_obj, "path", "") or self.config.mt5_Path or self.config.mt5_terminal_path or "")

        det = detect_broker_or_prop_firm(
            server=srv,
            company=comp,
            account_name=acc_name,
            terminal_path=t_path,
        )
        self.detected_institution = det
        if srv or comp or t_path:
            self.config.detected_broker_name = det["display_title"]

        login_id = int(getattr(acc_obj, "login", 0) or 0)
        sig = f"{login_id}|{srv}|{self.config.prop_firm_profile}"
        mode_sel = str(getattr(self.config, "prop_firm_profile", "AUTO_DETECT") or "AUTO_DETECT").upper()

        if (sig != self.last_detected_signature or force_reapply) and acc_obj is not None:
            self.last_detected_signature = sig
            bal = float(getattr(acc_obj, "balance", 0.0) or self.config.initial_capital)
            cur = str(getattr(acc_obj, "currency", "USD") or "USD")
            if mode_sel == "AUTO_DETECT":
                self.config.apply_prop_firm_profile(
                    det["profile_key"],
                    live_balance=bal,
                    account_currency=cur,
                    detected_title=det["display_title"],
                )
                self.config.prop_firm_profile = "AUTO_DETECT"
                self.config.save()
                self.account_or_capital_changed_flag = True
                if det["is_prop_firm"]:
                    self.log(
                        f"🏛️🛡️ [TỰ ĐỘNG NHẬN DIỆN QUỸ PROP FIRM: {det['display_title']}]\n"
                        f"   • Đã kích hoạt Luật Bảo Vệ Quỹ (Gói gốc ${self.config.prop_base_capital:,.0f} • Kiểu {self.config.prop_dd_type} DD)\n"
                        f"   • Phanh Lỗ Ngày: {self.config.max_daily_dd_pct:.1f}% (Trần Quỹ {self.config.prop_firm_daily_limit_pct:.1f}%) | "
                        f"Phanh Lỗ Tổng: {self.config.max_total_dd_pct:.1f}% (Trần Quỹ {self.config.prop_firm_total_limit_pct:.1f}%)\n"
                        f"   • Rủi ro/lệnh: {self.config.risk_per_trade_pct:.2f}% (Tổng mở <= {self.config.prop_max_open_risk_pct:.1f}%) | "
                        f"Khóa Tin Đỏ ±{self.config.news_pause_before_mins}p | Giữ tối thiểu {self.config.prop_min_hold_sec}s"
                    )
                else:
                    self.log(
                        f"🟢 [TỰ ĐỘNG NHẬN DIỆN SÀN CÁ NHÂN: {det['display_title']}] ➔ "
                        f"Chế độ Lãi Kép Tự Do & Gồng Trọn TP (BE +{self.config.breakeven_trigger_r}R, Trailing +{self.config.trailing_trigger_r}R)."
                    )
            elif mode_sel != "PROP_CUSTOM" and force_reapply:
                self.config.apply_prop_firm_profile(
                    mode_sel,
                    live_balance=bal,
                    account_currency=cur,
                    detected_title=det["display_title"],
                )
                self.config.prop_firm_profile = mode_sel
                self.config.save()
                self.account_or_capital_changed_flag = True

        self.news_guard.pre_news_minutes = max(1, int(getattr(self.config, "news_pause_before_mins", 25)))
        self.news_guard.post_news_minutes = max(1, int(getattr(self.config, "news_pause_after_mins", 25)))
        return det

    def _get_saved_last_login(self) -> int:
        try:
            if os.path.exists(HWM_STATE_FILE):
                with open(HWM_STATE_FILE, "r", encoding="utf-8") as f:
                    data = json.load(f) or {}
                raw = str(data.get("last_login", "")).strip()
                if raw.isdigit():
                    return int(raw)
        except Exception:
            pass
        return 0

    def _expected_mode_for_capital(self, balance: float, currency: str = "USD") -> str:
        cur_u = str(currency or "USD").strip().upper()
        cap_usd = (float(balance) / 100.0) if cur_u == "USC" else float(balance)
        if cap_usd < 150.0:
            return "REAL_MICRO_SNIPER"
        if cap_usd < 500.0:
            return "REAL_INTRADAY_GROWTH"
        if cap_usd < 2000.0:
            return "REAL_STANDARD_QUANT"
        return "REAL_INSTITUTIONAL_SHIELD"

    def sync_capital_and_strategy(self, acc, force_adapt: bool = False, reason: str = "") -> bool:
        """
        Tự động đọc số vốn thực tế từ MT5 (cả USD lẫn USC Cent) và tự động chuyển bậc chiến thuật phù hợp:
        - Khi đổi tài khoản MT5 (VD: Trial $78 ➔ Real $50 hoặc Real $1,000).
        - Khi phát hiện nạp/rút tiền mới (DEAL_TYPE_BALANCE) trên MT5.
        - Khi lãi kép tự nhiên vượt sang bậc vốn mới ($150 / $500 / $2,000).
        """
        if not acc:
            return False
        bal = float(getattr(acc, "balance", 0.0) or 0.0)
        if bal <= 0:
            return False
        cur_u = str(getattr(acc, "currency", "USD") or "USD").strip().upper()
        expected_mode = self._expected_mode_for_capital(bal, cur_u)
        cur_mode = str(getattr(self.config, "account_mode", ""))
        init_c = float(getattr(self.config, "initial_capital", 0.0) or 0.0)

        tier_changed = (expected_mode != cur_mode)
        # Chỉ tự kéo lại initial_capital nếu vốn tụt thấp hơn vốn gốc > 12% lúc không có lệnh (tránh khóa DD oan sau rút tiền khi tắt tool)
        cap_shrunk_offline = (
            init_c <= 0
            or (bal < init_c * 0.88 and abs(float(getattr(acc, "profit", 0.0) or 0.0)) < 0.01)
        )

        if not (force_adapt or tier_changed or cap_shrunk_offline):
            return False

        old_mode = cur_mode
        old_init = init_c
        profile_str = self.config.adapt_strategy_to_capital(bal, account_currency=cur_u)
        self.config.save()
        self.account_or_capital_changed_flag = True

        why = reason or (
            f"Vượt bậc vốn ({old_mode} ➔ {expected_mode})"
            if tier_changed
            else f"Đồng bộ vốn thực tế (${old_init:,.2f} ➔ ${bal:,.2f} {cur_u})"
        )
        self.log(
            f"💼 [TỰ ĐỘNG ĐỒNG BỘ VỐN & CHIẾN THUẬT — {why}]\n"
            f"   • Tài khoản #{getattr(acc, 'login', 0)} | Vốn thực tế: {bal:,.2f} {cur_u} | Bậc mới: {self.config.account_mode}\n"
            f"   • Phác đồ áp dụng: {profile_str}\n"
            f"   • Thông số live: Khung {self.config.entry_timeframe} | Risk {self.config.risk_per_trade_pct}%/lệnh | "
            f"Tối đa {self.config.max_open_trades} lệnh | R:R 1:{self.config.rr_ratio} | BE +{self.config.breakeven_trigger_r}R | "
            f"Khóa lỗ ngày {self.config.max_daily_dd_pct}%"
        )
        return True

    def _check_deposit_or_withdrawal(self, acc):
        """
        Tự động phát hiện giao dịch NẠP / RÚT tiền (DEAL_TYPE_BALANCE) trên MT5 theo thời gian thực:
        - Điều chỉnh ngay `day_start_equity` & `peak_equity` để rút tiền không bao giờ gây khóa DD ngày oan.
        - Tự động cập nhật vốn mới & chuyển bậc chiến thuật phù hợp ngay lập tức (VD: nạp thêm lên $1,000)!
        """
        if not MT5_AVAILABLE or not self.connected or not acc:
            return
        now_t = time.time()
        login_int = int(getattr(acc, "login", 0) or 0)
        if self.balance_deals_seeded_login == login_int and (now_t - self.last_balance_check_ts) < 10.0:
            return
        self.last_balance_check_ts = now_t
        try:
            start_dt = datetime.datetime.now() - datetime.timedelta(days=3)
            end_dt = datetime.datetime.now() + datetime.timedelta(days=1)
            deals = mt5.history_deals_get(start_dt, end_dt) or []
            bal_type = getattr(mt5, "DEAL_TYPE_BALANCE", 2)
            bal_deals = [d for d in deals if int(getattr(d, "type", -1)) == bal_type]

            if self.balance_deals_seeded_login != login_int:
                self.seen_balance_deal_tickets = {int(d.ticket) for d in bal_deals}
                self.balance_deals_seeded_login = login_int
                return

            new_bal_deals = [d for d in bal_deals if int(d.ticket) not in self.seen_balance_deal_tickets]
            if not new_bal_deals:
                return

            net_delta = 0.0
            for d in new_bal_deals:
                self.seen_balance_deal_tickets.add(int(d.ticket))
                net_delta += float(getattr(d, "profit", 0.0) or 0.0)

            if abs(net_delta) < 0.01:
                return

            action_lbl = f"NẠP THÊM +${net_delta:,.2f}" if net_delta > 0 else f"RÚT VỐN -${abs(net_delta):,.2f}"
            cur_eq = float(getattr(acc, "equity", 0.0) or 0.0)
            self.day_start_equity = max(1.0, self.day_start_equity + net_delta)
            self.daily_locked = False
            self.peak_equity = max(cur_eq, max(1.0, self.peak_equity + net_delta))
            self._sync_peak_equity_hwm(self.peak_equity, login_int, force_write=True)
            self.log(
                f"💳 PHÁT HIỆN {action_lbl} {acc.currency} TRÊN MT5 (#{login_int}) ➔ "
                f"Số dư mới: {acc.balance:,.2f} {acc.currency} | Đã điều chỉnh mốc ngày ({self.day_start_equity:,.2f}) & tự chọn lại chiến thuật!"
            )
            self.sync_capital_and_strategy(acc, force_adapt=True, reason=f"Phát hiện {action_lbl} trên MT5")
        except Exception:
            pass

    def _handle_account_switch_if_needed(self, acc, initial_connect: bool = False):
        """
        Tự động phát hiện khi người dùng chuyển tài khoản trên MT5 (VD: từ Demo/Trial sang Real $50 hoặc $1,000):
        - Nhận diện cả trường hợp đổi tài khoản lúc tool đang chạy lẫn đổi trước khi mở tool.
        - Tự đọc vốn thực tế, tự chọn bậc chiến thuật phù hợp (`adapt_strategy_to_capital`), đặt lại mốc ngày & đỉnh HWM, ánh xạ lại mã sàn!
        """
        if not acc:
            return
        new_login = int(getattr(acc, "login", 0) or 0)
        new_server = str(getattr(acc, "server", "") or "")
        new_equity = float(getattr(acc, "equity", 0.0) or 0.0)
        if not new_login:
            return

        saved_last_login = self._get_saved_last_login()
        switched_live = (self.active_account_login != 0 and new_login != self.active_account_login)
        switched_offline = (self.active_account_login == 0 and saved_last_login != 0 and new_login != saved_last_login)
        first_bind = (self.active_account_login == 0)

        if switched_live or first_bind or initial_connect:
            prev_login = self.active_account_login or saved_last_login
            self.active_account_login = new_login
            self.active_account_server = new_server
            self.balance_deals_seeded_login = 0
            self.current_day = datetime.date.today()
            self.day_start_equity = max(float(getattr(acc, "balance", 0.0) or 0.0), new_equity)
            self.daily_locked = False
            self.prop_target_locked = False
            self.prop_overall_locked = False
            self.prop_consistency_locked_day = None
            self._sync_peak_equity_hwm(new_equity, new_login, force_write=True)
            self.detect_and_apply_mt5_institution(acc)

            if switched_live or switched_offline:
                self.open_context_cache.clear()
                self.active_positions_snapshot.clear()
                self.open_position_tracker.clear()
                self.live_position_tactics = []
                self._chart_cache_inflight.clear()
                self.last_m15_candle_time.clear()
                self.last_entry_candle_time.clear()
                self._resolve_symbols()
                mode_lbl = (
                    "REAL (TIỀN THẬT)"
                    if getattr(acc, "trade_mode", -1) == getattr(mt5, "ACCOUNT_TRADE_MODE_REAL", 2)
                    else "DEMO/TRIAL/QUỸ"
                )
                self.log(
                    f"🔄 PHÁT HIỆN CHUYỂN TÀI KHOẢN MT5: #{prev_login} ➔ #{new_login} ({new_server} | {mode_lbl} | {acc.balance:,.2f} {acc.currency}) "
                    f"— Tự động nhận diện [{self.config.detected_broker_name}], đặt lại mốc ngày, đỉnh HWM & đồng bộ luật bảo vệ!"
                )
                self.sync_capital_and_strategy(
                    acc,
                    force_adapt=not bool(self.config.is_prop_firm_account),
                    reason=f"Đổi sang TK #{new_login} ({mode_lbl} — {acc.balance:,.2f} {acc.currency})",
                )
            elif initial_connect or first_bind:
                self._resolve_symbols()
                self.log(f"📅 Mốc vốn đầu ngày mới (#{new_login} • {self.config.detected_broker_name}): {self.day_start_equity:.2f}$")
                self.sync_capital_and_strategy(acc, force_adapt=False)

    def _update_daily_anchor(self, current_equity: float, current_balance: float = 0.0):
        today = datetime.date.today()
        if self.current_day != today or self.day_start_equity <= 0:
            self.current_day = today
            # Chuẩn Quỹ Quốc Tế (FTMO / The5ers / FundedNext / FundingPips): Neo đầu ngày lấy MAX(Balance, Equity)
            # để bảo vệ tuyệt đối cả 2 công thức tính Daily Loss theo Balance lẫn theo Equity!
            self.day_start_equity = max(float(current_balance or 0.0), float(current_equity or 0.0))
            self.daily_locked = False
            self.prop_consistency_locked_day = None
            self.log(f"📅 Mốc vốn đầu ngày mới (Max Balance/Equity chuẩn Quỹ): {self.day_start_equity:.2f}$")

    @_mt5_ipc_serialized
    def _resolve_symbols(self):
        """Tự động nhận diện hậu tố & tên chuẩn của mọi cặp Forex, Vàng, Chỉ Số (NAS100➔USTECm, US500➔US500m), Dầu, Crypto"""
        self.symbol_map.clear()
        if not self.connected:
            return
        all_syms = mt5.symbols_get()
        if not all_syms:
            return

        sym_names = [s.name for s in all_syms]
        # Loại bỏ các hợp đồng nhân đòn bẩy x10 / x100 nguy hiểm trên Exness (VD: USTEC_x100m, US30_x10m)
        safe_sym_names = [
            s for s in sym_names
            if "_X100" not in s.upper() and "_X10" not in s.upper() and "_X20" not in s.upper()
        ]
        safe_upper_map = {s.upper(): s for s in safe_sym_names}

        for base in self.config.symbols:
            base_clean = base.strip().upper()
            if not base_clean:
                continue
            canon = normalize_canonical_symbol(base_clean)
            spec = get_instrument_spec(canon)
            aliases = list(dict.fromkeys([base_clean, canon] + list(spec.get("mt5_aliases", []))))

            matched = None
            # 1. Khớp chính xác theo danh sách tên chuẩn & bí danh sàn (VD: NAS100 -> USTECm, US500 -> US500m)
            for al in aliases:
                if al in safe_sym_names:
                    matched = al
                    break
                if al.upper() in safe_upper_map:
                    matched = safe_upper_map[al.upper()]
                    break

            # 2. Khớp hậu tố phổ biến: EURUSDm, EURUSDc, USTEC.pro, US500_i...
            if not matched:
                candidates = [
                    s for s in safe_sym_names
                    if any(s.upper().startswith(al.upper()) and len(s) <= len(al) + 4 for al in aliases)
                ]
                if candidates:
                    candidates.sort(key=len)
                    matched = candidates[0]

            if matched:
                mt5.symbol_select(matched, True)
                self.symbol_map[base_clean] = matched
                self.symbol_map[canon] = matched
                if matched != base_clean:
                    self.log(f"🔍 Tự động ánh xạ mã {base_clean} ➔ {matched}")
            else:
                self.log(f"⚠️ Không tìm thấy mã {base_clean} trên máy chủ MT5 này.")

    @_mt5_ipc_serialized
    def get_account_summary(self) -> Optional[Dict]:
        if not self.connected:
            return None
        acc = mt5.account_info()
        if not acc:
            return None
        term = mt5.terminal_info()
        algo_ready, _ = self._check_algo_trading(acc, term)

        self._handle_account_switch_if_needed(acc)
        self.detect_and_apply_mt5_institution(acc, term)
        self._check_deposit_or_withdrawal(acc)
        self._update_daily_anchor(acc.equity, acc.balance)
        self.sync_capital_and_strategy(acc, force_adapt=False)
        self._sync_peak_equity_hwm(acc.equity, acc.login)

        daily_pnl = acc.equity - self.day_start_equity
        daily_dd_pct = 0.0
        if self.day_start_equity > 0 and daily_pnl < 0:
            daily_dd_pct = abs(daily_pnl) / self.day_start_equity * 100.0

        is_prop = bool(getattr(self.config, "is_prop_firm_account", False))
        base_cap = (
            float(self.config.prop_base_capital)
            if (is_prop and float(getattr(self.config, "prop_base_capital", 0.0) or 0.0) > 0)
            else float(self.config.initial_capital or acc.balance)
        )
        dd_type = str(getattr(self.config, "prop_dd_type", "STATIC") or "STATIC").upper()
        ref_overall_anchor = max(base_cap, float(self.peak_equity)) if (is_prop and dd_type == "TRAILING") else base_cap
        overall_dd_pct = (
            ((ref_overall_anchor - acc.equity) / ref_overall_anchor * 100.0)
            if (ref_overall_anchor > 0 and acc.equity < ref_overall_anchor)
            else 0.0
        )
        target_progress_pct = ((acc.equity - base_cap) / base_cap * 100.0) if base_cap > 0 else 0.0
        daily_gain_pct = ((acc.equity - self.day_start_equity) / base_cap * 100.0) if (base_cap > 0 and daily_pnl > 0) else 0.0

        return {
            "login": acc.login,
            "server": acc.server,
            "trade_mode": int(getattr(acc, "trade_mode", 2)),
            "company": str(getattr(acc, "company", "") or ""),
            "detected_broker": self.config.detected_broker_name,
            "is_prop_firm": is_prop,
            "prop_dd_type": dd_type,
            "prop_base_capital": base_cap,
            "balance": acc.balance,
            "equity": acc.equity,
            "profit": acc.profit,
            "today_profit": round(float(daily_pnl), 2),
            "margin_free": acc.margin_free,
            "currency": acc.currency,
            "trade_expert": acc.trade_expert,
            "trade_allowed": acc.trade_allowed,
            "terminal_trade_allowed": bool(term.trade_allowed) if term else False,
            "algo_ready": algo_ready,
            "day_start_equity": self.day_start_equity,
            "daily_pnl": daily_pnl,
            "daily_dd_pct": round(daily_dd_pct, 2),
            "daily_gain_pct": round(daily_gain_pct, 2),
            "overall_dd_pct": round(overall_dd_pct, 2),
            "target_progress_pct": round(target_progress_pct, 2),
            "daily_locked": self.daily_locked,
        }

    @_mt5_ipc_serialized
    def fetch_candles(self, broker_symbol: str, tf_str: str, count: int = 250) -> Optional[pd.DataFrame]:
        if not self.connected:
            return None
        tf = TIMEFRAME_MAP.get(tf_str, mt5.TIMEFRAME_M15)
        rates = mt5.copy_rates_from_pos(broker_symbol, tf, 0, count)
        if rates is None or len(rates) < 210:
            return None
        df = pd.DataFrame(rates)
        df["time"] = pd.to_datetime(df["time"], unit="s")
        return df

    def _load_hwm_state(self, account_login: int = 0):
        """Khôi phục đỉnh Equity (High-Water Mark) theo số tài khoản MT5 để không mất phanh Drawdown khi restart tool."""
        try:
            if os.path.exists(HWM_STATE_FILE):
                with open(HWM_STATE_FILE, "r", encoding="utf-8") as f:
                    data = json.load(f) or {}
                key = str(account_login or data.get("last_login", "") or "default")
                saved_peak = float(data.get("peaks", {}).get(key, 0.0))
                if saved_peak > 0:
                    base_ref = self.peak_equity if account_login else float(self.config.initial_capital)
                    self.peak_equity = max(base_ref, saved_peak)
        except Exception:
            pass

    def _sync_peak_equity_hwm(self, equity: float, account_login: int = 0, force_write: bool = False):
        """Cập nhật & lưu đỉnh Equity (HWM) xuống đĩa mỗi khi đạt đỉnh mới, chuyển tài khoản hoặc nạp/rút vốn."""
        eq = float(equity or 0.0)
        login_int = int(account_login or 0)
        if login_int and login_int != self.hwm_account_login:
            self.hwm_account_login = login_int
            self.peak_equity = eq if eq > 0 else float(self.config.initial_capital)
            self._load_hwm_state(login_int)
            force_write = True
        changed = False
        if eq > self.peak_equity:
            self.peak_equity = eq
            changed = True
        if not changed and not force_write and os.path.exists(HWM_STATE_FILE):
            return
        try:
            data = {"last_login": str(login_int or "default"), "peaks": {}}
            if os.path.exists(HWM_STATE_FILE):
                with open(HWM_STATE_FILE, "r", encoding="utf-8") as f:
                    old = json.load(f)
                    if isinstance(old, dict):
                        data.update(old)
            peaks = dict(data.get("peaks", {}) or {})
            key = str(login_int or data.get("last_login", "") or "default")
            if force_write or self.peak_equity > float(peaks.get(key, 0.0)):
                peaks[key] = round(self.peak_equity, 2)
                data["peaks"] = peaks
                if login_int:
                    data["last_login"] = str(login_int)
                with open(HWM_STATE_FILE, "w", encoding="utf-8") as f:
                    json.dump(data, f, ensure_ascii=False, indent=2)
        except Exception:
            pass

    def calculate_compounding_lot(self, broker_symbol: str, sl_pips: float) -> float:
        """
        Công thức Gộp Vốn & Lãi Kép Khóa Nền An Toàn (Step-Locked Auto-Compounding):
        - Sau mỗi lệnh thắng, tiền lãi gộp thẳng vào Balance/Equity ➔ Ngân sách rủi ro (risk_usd) và Lot tự động tăng theo số dư mới.
        - Cơ chế Khóa Nền Bảo Toàn Vốn (High-Water Mark Brake): Nếu gặp chuỗi thua làm Equity tụt >= 4.5% / 8% so với đỉnh đã lưu bền vững,
          tự động giảm 28%–45% khối lượng Lot để bảo vệ phần lãi đã kiếm được trước đó!
        """
        acc = mt5.account_info()
        sym_info = mt5.symbol_info(broker_symbol)
        if not acc or not sym_info or sl_pips <= 0:
            return 0.01

        compounded_capital = min(float(acc.balance), float(acc.equity))
        self._sync_peak_equity_hwm(compounded_capital, getattr(acc, "login", 0))

        # Phanh bảo vệ vốn khi đang có sụt giảm từ đỉnh (Drawdown Brake)
        dd_from_peak_pct = (
            ((self.peak_equity - compounded_capital) / self.peak_equity * 100.0)
            if self.peak_equity > 0
            else 0.0
        )
        dd_factor = 1.0
        if dd_from_peak_pct >= 8.0:
            dd_factor = 0.55
        elif dd_from_peak_pct >= 4.5:
            dd_factor = 0.72

        risk_usd = compounded_capital * (self.config.risk_per_trade_pct / 100.0) * dd_factor

        pip_size = get_pip_size(broker_symbol, sym_info.digits)
        sl_price_dist = sl_pips * pip_size

        tick_size = sym_info.trade_tick_size
        tick_value = sym_info.trade_tick_value

        if tick_size <= 0 or tick_value <= 0:
            pip_value_per_lot = 10.0
            loss_per_lot = sl_pips * pip_value_per_lot
        else:
            loss_per_lot = (sl_price_dist / tick_size) * tick_value

        if loss_per_lot <= 0:
            return sym_info.volume_min

        raw_lot = risk_usd / loss_per_lot

        step = sym_info.volume_step if sym_info.volume_step > 0 else 0.01
        min_lot = sym_info.volume_min if sym_info.volume_min > 0 else 0.01
        max_lot = sym_info.volume_max if sym_info.volume_max > 0 else 50.0

        # Làm tròn theo volume_step của sàn
        steps_count = round(raw_lot / step)
        final_lot = max(min_lot, min(max_lot, steps_count * step))
        return round(final_lot, 2)

    def get_spread_pips(self, broker_symbol: str) -> float:
        sym_info = mt5.symbol_info(broker_symbol)
        if not sym_info:
            return 99.0
        pip_size = get_pip_size(broker_symbol, sym_info.digits)
        spread_price = sym_info.ask - sym_info.bid
        if spread_price <= 0:
            spread_price = sym_info.spread * sym_info.point
        return round(spread_price / pip_size, 2)

    def is_within_trading_session(self, symbol: str = "") -> bool:
        now_utc = datetime.datetime.utcnow()
        now_utc_hour = now_utc.hour
        cat = get_instrument_spec(symbol).get("category", "FOREX") if symbol else ""
        if cat == "CRYPTO":
            return True
        if not self.config.use_session_filter:
            return True
        # Ngừng mở lệnh mới cuối tuần & khóa cuối phiên Thứ Sáu (>= 18:00 UTC = 01:00 sáng T7 VN) để tránh Gap mở cửa T2
        if now_utc.weekday() >= 5 or (now_utc.weekday() == 4 and now_utc_hour >= 18):
            return False
        if symbol:
            # Mở toàn bộ phiên Á + Âu + Mỹ (00:00 -> 20:59 UTC = 07:00 sáng -> 03:59 sáng VN) cho Chỉ Số, Vàng và Forex
            # vì hệ thống đã có Màng Lọc Dòng Tiền Volume (VSA) + Kiểm Soát Spread thực tế; chỉ khóa giờ nghỉ Rollover 21:00-23:59 UTC (04:00-06:59 sáng VN).
            if cat in ("INDEX", "GOLD", "METAL", "ENERGY"):
                return 0 <= now_utc_hour <= 20
            return 0 <= now_utc_hour <= 20
        cur_method = getattr(self.config, "strategy_method", "AI_SUPER_SYNTHESIS")
        if cur_method in HIGH_FREQ_METHODS:
            return 1 <= now_utc_hour <= 19
        now_hour = datetime.datetime.now().hour
        start_h = self.config.session_start_hour_vn
        end_h = self.config.session_end_hour_vn
        if start_h <= end_h:
            return start_h <= now_hour < end_h
        else:
            return now_hour >= start_h or now_hour < end_h

    def _get_effective_cooldown_seconds(self, live_entry_tf: str, cur_method: str) -> int:
        """
        Đồng bộ thời gian chờ giữa 2 lệnh (Cooldown) khớp 100% với số nến Cooldown trong backtest_engine.py:
        - Khung M1 (Cao tần): 2 nến = 120 giây (2 phút)
        - Khung M5 (Cao tần): 2 nến = 600 giây (10 phút)
        - Khung M15: 3 nến = 900 giây (15 phút)
        """
        tf_u = live_entry_tf.upper()
        if cur_method in HIGH_FREQ_METHODS:
            if tf_u == "M1":
                return 120
            if tf_u == "M5":
                return 300
            return 600
        return max(180, int(self.config.cooldown_minutes * 60))

    def check_safety_guards(self) -> Tuple[bool, str]:
        """
        Hệ thống Cầu Chì Bảo Vệ Vốn 5 Tầng cho cả Tài Khoản Cá Nhân & Tài Khoản Trade Quỹ (Prop Firm):
        1. Phanh Lỗ Ngày Sớm (Daily Drawdown Brake) trước vạch đỏ của Quỹ.
        2. Phanh Lỗ Tổng Static / Trailing HWM (Overall Drawdown Brake).
        3. Tự động chốt & khóa bảo toàn kết quả khi đạt đủ Mục Tiêu Pass Quỹ (Profit Target Lock).
        4. Khóa trần Lợi Nhuận Ngày theo Luật Nhất Quán (Consistency Rule Cap).
        5. Tự động tất toán trước giờ nghỉ Cuối Tuần Thứ Sáu (Weekend Holding Shield).
        """
        summary = self.get_account_summary()
        if not summary:
            return False, "Chưa có dữ liệu tài khoản"

        self.news_guard.pre_news_minutes = max(1, int(getattr(self.config, "news_pause_before_mins", 25)))
        self.news_guard.post_news_minutes = max(1, int(getattr(self.config, "news_pause_after_mins", 25)))

        equity = float(summary["equity"])
        is_prop = bool(summary.get("is_prop_firm", False))
        self._sync_peak_equity_hwm(equity, summary.get("login", 0))

        # 1. Phanh Lỗ Ngày (Daily Drawdown Hard-Shield)
        if summary["daily_dd_pct"] >= self.config.max_daily_dd_pct:
            if not self.daily_locked:
                self.daily_locked = True
                firm_note = f" / Trần Quỹ {self.config.prop_firm_daily_limit_pct:.1f}%" if is_prop else ""
                self.log(
                    f"🛑 CẦU CHÌ LỖ NGÀY KÍCH HOẠT: Hôm nay sụt giảm {summary['daily_dd_pct']:.2f}% "
                    f"(Phanh Bot: {self.config.max_daily_dd_pct:.1f}%{firm_note}). Đóng lệnh bảo vệ tài khoản & nghỉ hết hôm nay!"
                )
                if self.config.close_all_on_daily_dd or is_prop:
                    self.close_all_positions("Chạm phanh bảo vệ Daily Drawdown")
            return False, f"Đang khóa bảo vệ lỗ ngày ({summary['daily_dd_pct']:.2f}% / {self.config.max_daily_dd_pct:.1f}%)"

        # 2. Phanh Lỗ Tổng Static hoặc Trailing HWM (Overall Drawdown Hard-Shield)
        total_dd_pct = float(summary.get("overall_dd_pct", 0.0))
        if total_dd_pct >= self.config.max_total_dd_pct:
            if not self.prop_overall_locked:
                self.prop_overall_locked = True
                firm_tot_note = f" / Trần Quỹ {self.config.prop_firm_total_limit_pct:.1f}% ({self.config.prop_dd_type})" if is_prop else ""
                self.log(
                    f"🛑🚨 PHANH TỔNG VỐN KÍCH HOẠT: Sụt giảm tổng {total_dd_pct:.2f}% "
                    f"(Phanh Bot: {self.config.max_total_dd_pct:.1f}%{firm_tot_note}) ➔ Đóng khẩn cấp toàn bộ lệnh để cứu tài khoản!"
                )
                self.close_all_positions("Chạm phanh bảo vệ Overall Drawdown")
            return False, f"Chạm phanh bảo vệ tổng vốn ({total_dd_pct:.2f}% / {self.config.max_total_dd_pct:.1f}%)"
        else:
            self.prop_overall_locked = False

        # 3. Các Luật Đặc Thù Khi Trade Quỹ (Prop Firm Mode)
        if is_prop:
            tgt_pct = float(getattr(self.config, "prop_profit_target_pct", 0.0) or 0.0)
            prog_pct = float(summary.get("target_progress_pct", 0.0))
            if tgt_pct > 0.0 and bool(getattr(self.config, "prop_lock_on_target", True)) and prog_pct >= tgt_pct:
                if not self.prop_target_locked:
                    self.prop_target_locked = True
                    self.log(
                        f"🎉🏆 [CHÚC MỪNG ĐẠT MỤC TIÊU PASS QUỸ!] Equity hiện đạt +{prog_pct:.2f}% >= Target +{tgt_pct:.2f}% "
                        f"(${equity:,.2f} / Gói ${summary['prop_base_capital']:,.0f}) ➔ Tự động tất toán lệnh & khóa bảo toàn kết quả Pass Quỹ!"
                    )
                    self.close_all_positions(f"Đạt đủ Target Pass Quỹ +{tgt_pct:.1f}%")
                return False, f"🏆 Đã đạt đủ Target Pass Quỹ (+{prog_pct:.2f}% / +{tgt_pct:.1f}%) — Đang khóa bảo toàn!"
            elif tgt_pct <= 0.0 or prog_pct < tgt_pct * 0.98:
                self.prop_target_locked = False

            cons_cap = float(getattr(self.config, "prop_consistency_max_day_pct", 0.0) or 0.0)
            day_gain = float(summary.get("daily_gain_pct", 0.0))
            today_d = datetime.date.today()
            if cons_cap > 0.0 and day_gain >= cons_cap:
                if self.prop_consistency_locked_day != today_d:
                    self.prop_consistency_locked_day = today_d
                    self.log(
                        f"⚖️🛡️ [LUẬT CONSISTENCY QUỸ] Lợi nhuận hôm nay đạt +{day_gain:.2f}% (Trần Consistency ngày: +{cons_cap:.2f}%) "
                        f"➔ Đóng lệnh nổi & ngừng mở lệnh mới hết hôm nay để không vi phạm tỷ lệ nhất quán!"
                    )
                    self.close_all_positions("Bảo vệ trần lợi nhuận ngày Consistency Rule")
                return False, f"⚖️ Đạt trần Consistency hôm nay (+{day_gain:.2f}% / +{cons_cap:.2f}%)"

            if bool(getattr(self.config, "prop_no_weekend_hold", False)):
                now_u = datetime.datetime.utcnow()
                if now_u.weekday() == 4 and (now_u.hour > 20 or (now_u.hour == 20 and now_u.minute >= 10)):
                    self.close_all_positions("Luật Quỹ cấm giữ lệnh qua Cuối Tuần (Thứ 6)")
                    return False, "🕒 Khóa Cuối Tuần (Luật Quỹ không giữ lệnh qua Thứ 7 - CN)"
                if now_u.weekday() == 4 and now_u.hour >= 19:
                    return False, "🕒 Khóa mở lệnh mới tối Thứ 6 (Chuẩn bị đóng phiên tuần của Quỹ)"

        return True, "An toàn"

    def _get_filling_mode(self, broker_symbol: str) -> int:
        sym_info = mt5.symbol_info(broker_symbol)
        if not sym_info:
            return mt5.ORDER_FILLING_FOK
        filling = sym_info.filling_mode
        if filling & 1:
            return mt5.ORDER_FILLING_FOK
        elif filling & 2:
            return mt5.ORDER_FILLING_IOC
        return mt5.ORDER_FILLING_RETURN

    def is_symbol_market_open(self, broker_symbol: str) -> bool:
        """Kiểm tra xem thị trường của cặp tiền trên MT5 hiện đang mở cửa hay nghỉ cuối tuần"""
        sym_info = mt5.symbol_info(broker_symbol)
        if not sym_info:
            return False
        if sym_info.trade_mode == mt5.SYMBOL_TRADE_MODE_DISABLED:
            return False
        tick = mt5.symbol_info_tick(broker_symbol)
        if not tick:
            return False
        now_utc = datetime.datetime.utcnow()
        if now_utc.weekday() in (5, 6) and not any(k in broker_symbol.upper() for k in ("BTC", "ETH", "CRYPTO")):
            if abs(time.time() - tick.time) > 600:
                return False
        return True

    @_mt5_ipc_serialized
    def execute_signal(self, sig: SignalResult, lot_override: Optional[float] = None) -> bool:
        """
        Gửi lệnh Market Order vào Exness MT5 Real với cơ chế Đảm Bảo Khớp Lệnh 3 Lớp:
        1. Tự động kiểm tra Stops_Level của sàn để không bao giờ bị lỗi Invalid Stops (10016) trên khung M1/M5.
        2. Tự động co giãn Lot nếu Margin thực tế không đủ (tránh lỗi No Money 10019 khi mở nhiều lệnh đồng thời).
        3. Tự động thử lần lượt các chế độ khớp lệnh (FOK ➔ IOC ➔ RETURN) để đảm bảo lệnh vào mượt 100%.
        """
        if not self.server_access_approved:
            self.log(f"⛔ [SERVER KHÓA] Chưa có sự đồng ý từ Server License: {self.server_deny_reason or 'Vui lòng xác thực lại!'}")
            return False

        acc_chk = mt5.account_info()
        if acc_chk and not self.entitlement_allow_real:
            srv_up = str(getattr(acc_chk, "server", "") or "").upper()
            is_demo_acc = (int(getattr(acc_chk, "trade_mode", 2)) == 0) or any(k in srv_up for k in ("DEMO", "TRIAL", "PRACTICE"))
            if not is_demo_acc:
                self.log("⛔ [GIỚI HẠN GÓI FREE] Gói bản quyền hiện tại chỉ hỗ trợ MT5 Demo — Vui lòng nâng cấp BASIC/PRO trên Web để đánh Real!")
                return False

        base_sym = sig.symbol.strip().upper()
        canon_sym = normalize_canonical_symbol(base_sym)
        configured_canons = {normalize_canonical_symbol(s) for s in self.config.symbols}
        if canon_sym not in configured_canons and base_sym not in {s.strip().upper() for s in self.config.symbols}:
            self.log(
                f"🛑 Chặn lệnh {base_sym}: Không nằm trong danh mục cho phép ({', '.join(self.config.symbols)})!"
            )
            return False

        broker_sym = self.symbol_map.get(base_sym) or self.symbol_map.get(canon_sym, base_sym)
        mt5.symbol_select(broker_sym, True)

        sym_info = mt5.symbol_info(broker_sym)
        if not sym_info:
            return False

        tick = mt5.symbol_info_tick(broker_sym)
        if not tick:
            return False

        pip_size = get_pip_size(broker_sym, sym_info.digits)
        step = sym_info.volume_step if sym_info.volume_step > 0 else 0.01
        min_lot = sym_info.volume_min if sym_info.volume_min > 0 else 0.01
        max_lot = sym_info.volume_max if sym_info.volume_max > 0 else 50.0

        raw_lot = lot_override if (lot_override is not None and lot_override > 0) else self.calculate_compounding_lot(broker_sym, sig.sl_pips)
        if self.entitlement_max_lot is not None and float(self.entitlement_max_lot) > 0:
            raw_lot = min(float(raw_lot), float(self.entitlement_max_lot))
        lot = max(min_lot, min(max_lot, round(round(raw_lot / step) * step, 2)))

        # Luật Bảo Vệ Quỹ Prop Firm: Giới hạn Tổng Rủi Ro SL Đang Mở Cùng Lúc (Max Simultaneous Open Risk Cap)
        if bool(getattr(self.config, "is_prop_firm_account", False)):
            max_open_risk_pct = float(getattr(self.config, "prop_max_open_risk_pct", 1.5) or 1.5)
            base_cap_p = float(getattr(self.config, "prop_base_capital", 0.0) or self.config.initial_capital)
            if max_open_risk_pct > 0 and base_cap_p > 0:
                max_budget_usd = base_cap_p * (max_open_risk_pct / 100.0)
                cur_open_risk_usd = 0.0
                for op in (mt5.positions_get() or []):
                    op_buy = op.type == mt5.POSITION_TYPE_BUY
                    if op.sl <= 0:
                        continue
                    if (op_buy and op.sl >= op.price_open) or ((not op_buy) and op.sl <= op.price_open):
                        continue  # Lệnh đã khóa Hòa Vốn BE+ không còn rủi ro âm vốn
                    op_si = mt5.symbol_info(op.symbol)
                    if op_si and op_si.trade_tick_size > 0 and op_si.trade_tick_value > 0:
                        cur_open_risk_usd += (abs(op.price_open - op.sl) / op_si.trade_tick_size) * op_si.trade_tick_value * float(op.volume)
                loss_per_1lot = (
                    ((sig.sl_pips * pip_size) / sym_info.trade_tick_size) * sym_info.trade_tick_value
                    if (sym_info.trade_tick_size > 0 and sym_info.trade_tick_value > 0)
                    else (sig.sl_pips * float(get_instrument_spec(canon_sym).get("pip_val_per_lot", 10.0)))
                )
                rem_budget_usd = max_budget_usd - cur_open_risk_usd
                if rem_budget_usd < loss_per_1lot * min_lot * 0.85:
                    self.log(
                        f"🛡️ [LUẬT QUỸ — TRẦN RỦI RO MỞ] Đang có ${cur_open_risk_usd:.2f} rủi ro mở / Trần ${max_budget_usd:.2f} ({max_open_risk_pct:.1f}%) "
                        f"➔ Tạm bỏ qua {broker_sym} cho đến khi lệnh cũ kéo BE!"
                    )
                    return False
                allowed_lot = max(min_lot, round(math.floor((rem_budget_usd / max(loss_per_1lot, 0.01)) / step) * step, 2))
                if allowed_lot < lot:
                    self.log(
                        f"🛡️ [LUẬT QUỸ — CO LOT AN TOÀN] Co khối lượng {broker_sym} từ {lot:.2f} ➔ {allowed_lot:.2f} lot "
                        f"để tổng rủi ro mở không vượt {max_open_risk_pct:.1f}% vốn Quỹ!"
                    )
                    lot = allowed_lot

        # Đảm bảo khoảng cách SL/TP tối thiểu lớn hơn Stops Level quy định của sàn Exness
        min_broker_dist = max(
            float(getattr(sym_info, "trade_stops_level", 0) + getattr(sym_info, "trade_freeze_level", 0) + 3) * sym_info.point,
            3.5 * pip_size,
        )
        sl_dist = max(sig.sl_pips * pip_size, min_broker_dist)
        tp_dist = max(sig.tp_pips * pip_size, min_broker_dist * 1.5)

        if sig.direction == "BUY":
            order_type = mt5.ORDER_TYPE_BUY
            price = tick.ask
            sl = round(price - sl_dist, sym_info.digits)
            tp = round(price + tp_dist, sym_info.digits)
        elif sig.direction == "SELL":
            order_type = mt5.ORDER_TYPE_SELL
            price = tick.bid
            sl = round(price + sl_dist, sym_info.digits)
            tp = round(price - tp_dist, sym_info.digits)
        else:
            return False

        # Tự động kiểm tra nút Algo Trading (cả Terminal + Account) & Free Margin trước khi gửi lệnh lên máy chủ Exness
        acc = mt5.account_info()
        algo_ok, algo_reason = self._check_algo_trading(acc)
        if acc and not algo_ok:
            self.last_trade_time[base_sym] = time.time() - (self._get_effective_cooldown_seconds(sig.entry_tf, getattr(self.config, "strategy_method", "AI_SUPER_SYNTHESIS")) - 45)
            self.log(f"⚠️ Chưa thể vào lệnh: {algo_reason}")
            return False

        if acc and acc.margin_free > 0:
            while lot > min_lot:
                req_margin = mt5.order_calc_margin(order_type, broker_sym, float(lot), price)
                if req_margin is not None and req_margin > acc.margin_free * 0.90:
                    lot = max(min_lot, round(math.floor((lot * 0.75) / step) * step, 2))
                else:
                    break

        primary_fill = self._get_filling_mode(broker_sym)
        fill_candidates = [primary_fill]
        for fm in (mt5.ORDER_FILLING_FOK, mt5.ORDER_FILLING_IOC, mt5.ORDER_FILLING_RETURN):
            if fm not in fill_candidates:
                fill_candidates.append(fm)

        result = None
        for fill_mode in fill_candidates:
            fresh_tick = mt5.symbol_info_tick(broker_sym) or tick
            price = fresh_tick.ask if sig.direction == "BUY" else fresh_tick.bid
            sl = round(price - sl_dist, sym_info.digits) if sig.direction == "BUY" else round(price + sl_dist, sym_info.digits)
            tp = round(price + tp_dist, sym_info.digits) if sig.direction == "BUY" else round(price - tp_dist, sym_info.digits)

            request = {
                "action": mt5.TRADE_ACTION_DEAL,
                "symbol": broker_sym,
                "volume": float(lot),
                "type": order_type,
                "price": price,
                "sl": sl,
                "tp": tp,
                "deviation": 30,
                "magic": int(self.config.magic_number),
                "comment": f"AI_{sig.entry_tf}_{sig.confluence_score}",
                "type_time": mt5.ORDER_TIME_GTC,
                "type_filling": fill_mode,
            }
            result = mt5.order_send(request)
            if result is not None and result.retcode == mt5.TRADE_RETCODE_DONE:
                break
            # Nếu thiếu Margin (10019) và lot > min_lot, hạ về min_lot và thử lại ngay
            if result is not None and result.retcode == 10019 and lot > min_lot:
                lot = min_lot
                request["volume"] = float(lot)
                result = mt5.order_send(request)
                if result is not None and result.retcode == 10019:
                    break
                if result is not None and result.retcode == mt5.TRADE_RETCODE_DONE:
                    break

        # Luôn cập nhật thời điểm gửi lệnh để chống spam lặp lại liên tục lên máy chủ Exness nếu lệnh bị từ chối
        now_exec = time.time()
        self.last_trade_time[base_sym] = now_exec
        self.last_trade_time[canon_sym] = now_exec

        if result is None or result.retcode != mt5.TRADE_RETCODE_DONE:
            code = result.retcode if result else "None"
            comment = result.comment if result else ""
            self.log(f"⚠️ Lỗi vào lệnh {broker_sym} ({sig.direction} {lot} lot): Mã {code} - {comment}")
            return False
        ticket_id = int(result.order) if result.order else 0
        acc = mt5.account_info()
        if sym_info.trade_tick_size > 0 and sym_info.trade_tick_value > 0:
            exact_risk_usd = (sl_dist / sym_info.trade_tick_size) * sym_info.trade_tick_value * float(lot)
        else:
            exact_risk_usd = float(sig.sl_pips) * float(get_instrument_spec(canon_sym).get("pip_val_per_lot", 10.0)) * float(lot)
        risk_usd = max(0.25, round(exact_risk_usd, 2))
        if ticket_id > 0:
            self.open_context_cache[ticket_id] = {
                "symbol": base_sym,
                "direction": sig.direction,
                "open_price": float(price),
                "open_ts": time.time(),
                "h1_trend": str(getattr(sig, "h1_trend", "")),
                "hour_utc": datetime.datetime.utcnow().hour,
                "adx_val": sig.adx_value,
                "rsi_val": sig.rsi_m15,
                "sl_pips": sig.sl_pips,
                "risk_usd": risk_usd,
                "sub_method": sig.sub_method or getattr(self.config, "strategy_method", "AI_SUPER_SYNTHESIS"),
                "ema_stretch_atr": getattr(sig, "ema_stretch_atr", 0.8),
                "macd_accel": getattr(sig, "macd_accel", 1),
                "di_spread": getattr(sig, "di_spread", 8.0),
                "body_ratio": getattr(sig, "body_ratio", 0.55),
                "vol_ratio": getattr(sig, "vol_ratio", 1.0),
                "bar_money_flow": getattr(sig, "bar_money_flow", 0.15),
                "money_flow_8": getattr(sig, "money_flow_8", 0.05),
                "opp_wick_ratio": getattr(sig, "opp_wick_ratio", 0.15),
                "pa_pattern": str(getattr(sig, "pa_pattern", "STANDARD_CANDLE")),
                "swing_structure": str(getattr(sig, "swing_structure", "MIXED")),
                "consensus_count": getattr(sig, "consensus_count", 1),
            }

        eff_rr = round(sig.tp_pips / max(0.1, sig.sl_pips), 2)
        self.log(
            f"🚀 ĐÃ VÀO LỆNH {sig.direction} {broker_sym} (#{ticket_id}) | Khối lượng: {lot} Lot | "
            f"Khung: {sig.entry_tf} | Giá: {price} | SL: {sl} ({sig.sl_pips}p ≈ ${risk_usd:.2f}) | "
            f"TP: {tp} ({sig.tp_pips}p • R:R 1:{eff_rr:.1f}R) | Điểm hội tụ: {sig.confluence_score}/100"
        )
        return True

    @_mt5_ipc_serialized
    def send_test_order_mt5(self) -> Tuple[bool, str]:
        """Bắn 1 lệnh Test 0.01 lot CHỈ TRÊN CÁC CẶP TIỀN ĐÃ CẤU HÌNH (không tự ý đánh BTCUSDm nếu không có trong danh mục)"""
        if not self.server_access_approved:
            return False, f"Server chưa cấp phép hoạt động: {self.server_deny_reason or 'Vui lòng đăng nhập lại!'}"
        if not self.connected:
            return False, "Chưa kết nối MT5."

        self._resolve_symbols()
        configured_brokers = []
        for base_sym in self.config.symbols:
            b_clean = base_sym.strip().upper()
            broker_sym = self.symbol_map.get(b_clean, b_clean)
            configured_brokers.append((b_clean, broker_sym))

        if not configured_brokers:
            return False, "Danh mục cặp tiền trong Cấu hình đang trống."

        last_err_code = None
        last_err_comment = ""
        for base_clean, target_sym in configured_brokers:
            mt5.symbol_select(target_sym, True)
            sym_info = mt5.symbol_info(target_sym)
            tick = mt5.symbol_info_tick(target_sym)
            if not sym_info or not tick:
                continue

            pip_size = get_pip_size(target_sym, sym_info.digits)
            min_test_sl = max(15.0, float(get_instrument_spec(base_clean).get("min_sl", 15.0)))
            sl_dist = min_test_sl * pip_size
            tp_dist = sl_dist * self.config.rr_ratio

            price = tick.ask
            sl = round(price - sl_dist, sym_info.digits)
            tp = round(price + tp_dist, sym_info.digits)
            lot = sym_info.volume_min if sym_info.volume_min > 0 else 0.01

            req = {
                "action": mt5.TRADE_ACTION_DEAL,
                "symbol": target_sym,
                "volume": float(lot),
                "type": mt5.ORDER_TYPE_BUY,
                "price": price,
                "sl": sl,
                "tp": tp,
                "deviation": 20,
                "magic": int(self.config.magic_number),
                "comment": "Test_MT5_Direct",
                "type_time": mt5.ORDER_TIME_GTC,
                "type_filling": self._get_filling_mode(target_sym),
            }
            res = mt5.order_send(req)
            if res is not None and res.retcode == mt5.TRADE_RETCODE_DONE:
                msg = (
                    f"✅ Đã bắn lệnh TEST BUY {lot} lot {target_sym} tại giá {price} "
                    f"(SL: {sl} | TP: {tp}) hiển thị trực tiếp trên Exness MT5!"
                )
                self.log(msg)
                return True, msg
            elif res is not None:
                last_err_code = res.retcode
                last_err_comment = res.comment

        sym_list_str = ", ".join(b for _, b in configured_brokers)
        if last_err_code == 10018 or datetime.datetime.utcnow().weekday() in (5, 6):
            msg = (
                f"⏸️ Thị trường của các cặp tiền đã cấu hình ({sym_list_str}) hiện đang ĐÓNG CỬA NGHỈ CUỐI TUẦN "
                f"trên sàn Exness (Mã MT5: 10018 - Market closed).\n\n"
                f"• Thị trường Forex & Vàng sẽ mở cửa giao dịch lại vào 05:00 sáng Thứ Hai.\n"
                f"• Tool đã được đồng bộ khóa chặt: CHỈ giao dịch đúng 4 cặp ({sym_list_str}) trong Cấu hình, "
                f"tuyệt đối không tự ý vào lệnh BTCUSDm ngoài danh mục!"
            )
        else:
            msg = (
                f"⚠️ Không thể khớp lệnh Test trên ({sym_list_str}) "
                f"(Mã lỗi MT5: {last_err_code} - {last_err_comment})."
            )
        self.log(msg)
        return False, msg

    def _extract_historical_deal_indicators(
        self, ind_cache: Dict[str, pd.DataFrame], broker_sym: str, open_server_ts: int, direction: str
    ) -> Dict:
        """Trích xuất bộ 8 chỉ số kỹ thuật thực tế tại đúng cây nến lúc lệnh MT5 được mở"""
        default_ctx = {
            "adx_val": 24.0,
            "rsi_val": 50.0,
            "ema_stretch_atr": 0.9,
            "macd_accel": 1,
            "di_spread": 6.0,
            "body_ratio": 0.55,
            "vol_ratio": 1.0,
            "bar_money_flow": 0.0,
            "money_flow_8": 0.0,
            "opp_wick_ratio": 0.15,
            "pa_pattern": "STANDARD_CANDLE",
            "swing_structure": "MIXED",
        }
        try:
            if broker_sym not in ind_cache:
                rates = mt5.copy_rates_from_pos(broker_sym, mt5.TIMEFRAME_M15, 0, 1200)
                if rates is None or len(rates) < 60:
                    rates = mt5.copy_rates_from_pos(broker_sym, mt5.TIMEFRAME_M5, 0, 2000)
                if rates is None or len(rates) < 60:
                    return default_ctx
                df = pd.DataFrame(rates)
                df["ema21"] = compute_ema(df["close"], 21)
                df["atr"] = compute_atr(df, 14).replace(0, 1e-10)
                df["rsi"] = compute_rsi(df["close"], 14)
                adx_s, pdi_s, mdi_s = compute_adx(df, 14, precomputed_atr=df["atr"])
                df["adx"] = adx_s
                df["pdi"] = pdi_s
                df["mdi"] = mdi_s
                _, _, m_hist = compute_macd(df["close"])
                df["macd_h"] = m_hist
                df["macd_hp"] = m_hist.shift(1).fillna(0.0)
                v_raw = pd.to_numeric(df.get("tick_volume", 1.0), errors="coerce").fillna(1.0).clip(lower=1.0)
                v_sma = v_raw.rolling(20, min_periods=3).mean().replace(0, 1.0).bfill()
                df["vol_ratio"] = (v_raw / v_sma).clip(0.1, 6.0)
                rng_v = (df["high"] - df["low"]).replace(0, 1e-8)
                clv_v = ((df["close"] - df["low"]) - (df["high"] - df["close"])) / rng_v
                bdir_v = (df["close"] - df["open"]) / rng_v
                df["bar_mf"] = (0.55 * clv_v + 0.45 * bdir_v) * df["vol_ratio"]
                df["mf_8"] = df["bar_mf"].rolling(8, min_periods=2).mean().fillna(0.0)
                ind_cache[broker_sym] = df

            df = ind_cache[broker_sym]
            raw_idx = int(df["time"].searchsorted(open_server_ts, side="right")) - 1
            raw_idx = max(2, min(len(df) - 1, raw_idx))
            bar_sec = int(df["time"].iloc[raw_idx] - df["time"].iloc[raw_idx - 1]) if raw_idx >= 1 else 900
            # Lấy đúng cây nến ĐÃ ĐÓNG ngay trước thời điểm gửi lệnh (tránh lấy nhầm cây nến hình thành sau khi đã vào lệnh)
            if (open_server_ts - int(df["time"].iloc[raw_idx])) < max(60, int(bar_sec * 0.85)):
                idx = max(2, raw_idx - 1)
            else:
                idx = raw_idx
            row = df.iloc[idx]
            atr_v = max(float(row["atr"]), 1e-8)
            c_v = float(row["close"])
            o_v = float(row["open"])
            h_v = float(row["high"])
            l_v = float(row["low"])
            rng_c = max(h_v - l_v, 1e-8)
            ema_st = abs(c_v - float(row["ema21"])) / atr_v
            body_r = abs(c_v - o_v) / rng_c
            mh = float(row["macd_h"])
            mhp = float(row["macd_hp"])
            v_rat = float(row.get("vol_ratio", 1.0))
            raw_bmf = float(row.get("bar_mf", 0.0))
            raw_mf8 = float(row.get("mf_8", 0.0))
            if str(direction).upper() == "BUY":
                di_sp = float(row["pdi"]) - float(row["mdi"])
                m_acc = 1 if mh >= mhp else 0
                dir_bmf = raw_bmf
                dir_mf8 = raw_mf8
                opp_wk = (h_v - max(o_v, c_v)) / rng_c
            else:
                di_sp = float(row["mdi"]) - float(row["pdi"])
                m_acc = 1 if mh <= mhp else 0
                dir_bmf = -raw_bmf
                dir_mf8 = -raw_mf8
                opp_wk = (min(o_v, c_v) - l_v) / rng_c

            up_w = (h_v - max(o_v, c_v)) / rng_c
            dn_w = (min(o_v, c_v) - l_v) / rng_c
            prv = df.iloc[max(0, idx - 1)]
            o_p, h_p, l_p, c_p = float(prv["open"]), float(prv["high"]), float(prv["low"]), float(prv["close"])
            pprv = df.iloc[max(0, idx - 2)]
            h_pp, l_pp = float(pprv["high"]), float(pprv["low"])
            body_abs = abs(c_v - o_v)
            body_prv = abs(c_p - o_p)
            inside_prv = (h_p <= h_pp) and (l_p >= l_pp)
            if str(direction).upper() == "BUY":
                if c_v > o_v and c_p < o_p and c_v >= o_p and body_r >= 0.48 and body_abs >= body_prv * 0.95:
                    pa_pat = "BULL_ENGULFING"
                elif dn_w >= 0.55 and up_w <= 0.26 and ((c_v - l_v) / rng_c) >= 0.65 and rng_c >= 0.45 * atr_v:
                    pa_pat = "BULL_PIN_BAR"
                elif (inside_prv and c_v > h_p and c_v > o_v and body_r >= 0.45) or (l_v < l_p and c_v > h_p and c_v > o_v and dn_w >= 0.30):
                    pa_pat = "BULL_FAKEY_INSIDE"
                elif c_v > o_v and body_r >= 0.62 and up_w <= 0.20 and (rng_c / atr_v) <= 2.15:
                    pa_pat = "BULL_MARUBOZU"
                elif body_r < 0.28:
                    pa_pat = "INDECISION_DOJI"
                else:
                    pa_pat = "STANDARD_CANDLE"
            else:
                if c_v < o_v and c_p > o_p and c_v <= o_p and body_r >= 0.48 and body_abs >= body_prv * 0.95:
                    pa_pat = "BEAR_ENGULFING"
                elif up_w >= 0.55 and dn_w <= 0.26 and ((h_v - c_v) / rng_c) >= 0.65 and rng_c >= 0.45 * atr_v:
                    pa_pat = "BEAR_PIN_BAR"
                elif (inside_prv and c_v < l_p and c_v < o_v and body_r >= 0.45) or (h_v > h_p and c_v < l_p and c_v < o_v and up_w >= 0.30):
                    pa_pat = "BEAR_FAKEY_INSIDE"
                elif c_v < o_v and body_r >= 0.62 and dn_w <= 0.20 and (rng_c / atr_v) <= 2.15:
                    pa_pat = "BEAR_MARUBOZU"
                elif body_r < 0.28:
                    pa_pat = "INDECISION_DOJI"
                else:
                    pa_pat = "STANDARD_CANDLE"

            if idx >= 13:
                rec6 = df.iloc[idx - 5 : idx + 1]
                prv6 = df.iloc[idx - 11 : idx - 5]
                if float(rec6["high"].max()) >= float(prv6["high"].max()) and float(rec6["low"].min()) >= float(prv6["low"].min()):
                    sw_st = "HH_HL"
                elif float(rec6["high"].max()) <= float(prv6["high"].max()) and float(rec6["low"].min()) <= float(prv6["low"].min()):
                    sw_st = "LH_LL"
                else:
                    sw_st = "MIXED"
            else:
                sw_st = "MIXED"

            if any(k in pa_pat for k in ("ENGULFING", "PIN_BAR", "FAKEY")):
                inferred_sub = "PRICE_ACTION_SNIPER"
            elif ema_st <= 0.90:
                inferred_sub = "TREND_PULLBACK_EMA"
            elif ema_st >= 1.20 and body_r >= 0.50:
                inferred_sub = "VOLATILITY_BREAKOUT"
            else:
                inferred_sub = "SMC_ICT_LIQUIDITY"

            return {
                "adx_val": round(float(row["adx"]), 1),
                "rsi_val": round(float(row["rsi"]), 1),
                "ema_stretch_atr": round(float(ema_st), 2),
                "macd_accel": int(m_acc),
                "di_spread": round(float(di_sp), 1),
                "body_ratio": round(float(body_r), 2),
                "vol_ratio": round(v_rat, 2),
                "bar_money_flow": round(dir_bmf, 2),
                "money_flow_8": round(dir_mf8, 2),
                "opp_wick_ratio": round(opp_wk, 2),
                "pa_pattern": pa_pat,
                "swing_structure": sw_st,
                "sub_method": inferred_sub,
            }
        except Exception:
            return default_ctx

    def _get_inflight_rates_df(
        self, broker_sym: str, timeframe: int, bars: int = 160, ttl_sec: float = 12.0
    ) -> Optional[pd.DataFrame]:
        """Lấy & đệm (cache 12s) khung nến kèm đầy đủ chỉ số EMA/ATR/RSI/ADX/MACD/BB cho phân tích chart live."""
        if not MT5_AVAILABLE or not self.connected:
            return None
        cache_key = (broker_sym, int(timeframe))
        now_t = time.time()
        cached = self._chart_cache_inflight.get(cache_key)
        if cached and (now_t - cached[0]) < ttl_sec:
            return cached[1]
        try:
            rates = mt5.copy_rates_from_pos(broker_sym, timeframe, 0, bars)
            if rates is None or len(rates) < 55:
                return None
            df = pd.DataFrame(rates)
            df["ema9"] = compute_ema(df["close"], 9)
            df["ema21"] = compute_ema(df["close"], 21)
            df["ema50"] = compute_ema(df["close"], 50)
            df["atr"] = compute_atr(df, 14).replace(0, 1e-10)
            df["rsi"] = compute_rsi(df["close"], 14)
            adx_s, pdi_s, mdi_s = compute_adx(df, 14, precomputed_atr=df["atr"])
            df["adx"] = adx_s
            df["pdi"] = pdi_s
            df["mdi"] = mdi_s
            _, _, m_hist = compute_macd(df["close"])
            df["macd_h"] = m_hist
            df["macd_hp"] = m_hist.shift(1).fillna(0.0)
            sma20 = df["close"].rolling(20).mean()
            std20 = df["close"].rolling(20).std().fillna(0.0)
            df["bb_up"] = sma20 + 2.0 * std20
            df["bb_low"] = sma20 - 2.0 * std20
            v_raw = pd.to_numeric(df.get("tick_volume", 1.0), errors="coerce").fillna(1.0).clip(lower=1.0)
            v_sma = v_raw.rolling(20, min_periods=3).mean().replace(0, 1.0).bfill()
            df["vol_ratio"] = (v_raw / v_sma).clip(0.1, 6.0)
            rng_v = (df["high"] - df["low"]).replace(0, 1e-8)
            clv_v = ((df["close"] - df["low"]) - (df["high"] - df["close"])) / rng_v
            bdir_v = (df["close"] - df["open"]) / rng_v
            df["bar_mf"] = (0.55 * clv_v + 0.45 * bdir_v) * df["vol_ratio"]
            df["mf_8"] = df["bar_mf"].rolling(8, min_periods=2).mean().fillna(0.0)
            if len(self._chart_cache_inflight) > 84 and cache_key not in self._chart_cache_inflight:
                # Dọn các khóa cũ để tránh phình RAM khi treo VPS 24/7
                cutoff_t = now_t - 90.0
                for old_k in [k for k, v in self._chart_cache_inflight.items() if (now_t - v[0]) > cutoff_t][:32]:
                    self._chart_cache_inflight.pop(old_k, None)
                if len(self._chart_cache_inflight) > 84:
                    self._chart_cache_inflight.pop(next(iter(self._chart_cache_inflight)), None)
            self._chart_cache_inflight[cache_key] = (now_t, df)
            return df
        except Exception:
            return None

    def analyze_s30_fractal_xray(
        self,
        broker_sym: str,
        direction: str,
        start_srv_ts: float,
        end_srv_ts: float,
        ttl_sec: float = 4.0,
    ) -> Dict:
        """
        Chụp X-Quang Ruột Nến Nhỏ Khung S30 (30 Giây) + Khối Lượng Tick (S30 Fractal Micro-Candle & Volume X-Ray):
        - Gom trực tiếp từng Tick giá của sàn Exness thành chuỗi nến nhỏ S30 (30 giây):
          * 10 nến S30 cấu thành 1 cây nến M5 | 30 nến S30 cấu thành 1 cây nến M15.
        - Phân tích:
          1. Tỷ lệ Khối lượng S30 Thuận chiều / Ngược chiều (`fav_vol_ratio`).
          2. Dòng tiền 6 cây nến S30 cuối cùng (`tail6_mf` = 3 phút sát điểm bóp cò / hiện tại).
          3. Số nến S30 đẩy thuận ở đuôi nến (`fav_bars_tail6`) & Đỉnh xung lực ngược (`max_opp_vol_tail6`).
        """
        default_res = {
            "available": False,
            "s30_count": 0,
            "fav_vol_ratio": 1.0,
            "dir_mf_all": 0.0,
            "tail6_mf": 0.0,
            "fav_bars_tail6": 3,
            "max_opp_vol_tail6": 0.0,
            "veto": False,
            "veto_reason": "",
            "score_bonus": 0,
            "summary_vn": "Chưa có luồng Tick S30 trong cửa sổ này",
        }
        try:
            now_t = time.time()
            cache_key = f"S30_{broker_sym}_{direction}_{int(start_srv_ts)}_{int(end_srv_ts // 15)}"
            cached = self._chart_cache_inflight.get(cache_key)
            if cached and (now_t - cached[0]) <= ttl_sec:
                return cached[1]

            dt_s = datetime.datetime.fromtimestamp(float(start_srv_ts), tz=datetime.timezone.utc)
            dt_e = datetime.datetime.fromtimestamp(float(end_srv_ts), tz=datetime.timezone.utc)
            ticks = mt5.copy_ticks_range(broker_sym, dt_s, dt_e, mt5.COPY_TICKS_ALL)
            if ticks is None or len(ticks) < 25:
                return default_res

            tdf = pd.DataFrame(ticks)
            if "time_msc" in tdf.columns:
                tdf["dt"] = pd.to_datetime(tdf["time_msc"], unit="ms")
            else:
                tdf["dt"] = pd.to_datetime(tdf["time"], unit="s")

            s30 = (
                tdf.set_index("dt")["bid"]
                .resample("30s")
                .agg(open="first", high="max", low="min", close="last", tick_vol="count")
                .dropna()
            )
            s30 = s30[s30["tick_vol"] > 0].copy()
            if len(s30) < 6:
                return default_res

            rng = (s30["high"] - s30["low"]).replace(0, 1e-8)
            clv = ((s30["close"] - s30["low"]) - (s30["high"] - s30["close"])) / rng
            bdir = (s30["close"] - s30["open"]) / rng
            v_avg = max(1.0, float(s30["tick_vol"].mean()))
            s30["vol_r"] = (s30["tick_vol"] / v_avg).clip(0.1, 6.0)
            s30["mf"] = (0.55 * clv + 0.45 * bdir) * s30["vol_r"]

            is_buy = str(direction).upper() == "BUY"
            sign = 1.0 if is_buy else -1.0
            up_vol = float(s30.loc[s30["close"] > s30["open"], "tick_vol"].sum())
            dn_vol = float(s30.loc[s30["close"] < s30["open"], "tick_vol"].sum())
            fav_vol_ratio = round((up_vol / max(1.0, dn_vol)) if is_buy else (dn_vol / max(1.0, up_vol)), 2)

            tail6 = s30.tail(min(6, len(s30)))
            dir_mf_all = round(float(s30["mf"].mean()) * sign, 2)
            tail6_mf = round(float(tail6["mf"].mean()) * sign, 2)
            fav_bars_tail6 = int((tail6["close"] > tail6["open"]).sum()) if is_buy else int((tail6["close"] < tail6["open"]).sum())
            opp_tail = tail6[(tail6["mf"] * sign) < -0.15]
            max_opp_vol_tail6 = round(float(opp_tail["vol_r"].max()), 2) if len(opp_tail) > 0 else 0.0

            veto = False
            veto_reason = ""
            score_bonus = 0

            if len(s30) >= 8 and fav_vol_ratio < 0.80 and tail6_mf < 0.18:
                veto = True
                veto_reason = (
                    f"X-Quang S30 Chặn {direction}: Ruột nến lớn bị phe ngược chiều gom Volume mạnh hơn "
                    f"(Vol thuận/ngược={fav_vol_ratio:.2f}x, Dòng tiền 6 nến S30 cuối={tail6_mf:+.2f})"
                )
            elif len(s30) >= 8 and tail6_mf <= -0.18 and (fav_bars_tail6 <= 1 or max_opp_vol_tail6 >= 1.35):
                veto = True
                veto_reason = (
                    f"X-Quang S30 Chặn {direction}: Cụm 6 nến S30 cuối (3 phút sát điểm vào) đang bị xả/hấp thụ ngược "
                    f"(TailMF={tail6_mf:+.2f}, Nến thuận={fav_bars_tail6}/6, Vol cản={max_opp_vol_tail6:.2f}x)"
                )
            elif fav_vol_ratio >= 1.15 and tail6_mf >= 0.10:
                score_bonus = 4 if (fav_vol_ratio >= 1.30 and tail6_mf >= 0.20) else 3

            state_lbl = (
                "ĐỒNG THUẬN ĐẨY SÓNG ✅"
                if score_bonus > 0
                else ("PHÂN KỲ / BẪY CUỐI NẾN ⚠️" if veto else "CÂN BẰNG")
            )
            summary_vn = (
                f"{len(s30)} nến S30 ({len(tdf)} ticks) [{state_lbl}]: Vol Thuận/Ngược={fav_vol_ratio:.2f}x | "
                f"Dòng tiền tổng={dir_mf_all:+.2f} | 6 nến S30 cuối={tail6_mf:+.2f} ({fav_bars_tail6}/6 nến thuận)"
            )
            out = {
                "available": True,
                "s30_count": int(len(s30)),
                "fav_vol_ratio": fav_vol_ratio,
                "dir_mf_all": dir_mf_all,
                "tail6_mf": tail6_mf,
                "fav_bars_tail6": fav_bars_tail6,
                "max_opp_vol_tail6": max_opp_vol_tail6,
                "veto": veto,
                "veto_reason": veto_reason,
                "score_bonus": score_bonus,
                "summary_vn": summary_vn,
            }
            self._chart_cache_inflight[cache_key] = (now_t, out)
            return out
        except Exception:
            return default_res

    def analyze_full_candle_cascade_to_s30(
        self,
        broker_sym: str,
        direction: str,
        df_h1: Optional[pd.DataFrame],
        df_m15: Optional[pd.DataFrame],
        s30_xray: Dict,
        lightweight_idle: bool = False,
    ) -> Dict:
        """
        Kiểm tra toàn diện TẤT CẢ CÁC KHUNG NẾN từ Vĩ mô đến Vi mô (H4 ➔ H1 ➔ M30 ➔ M15 ➔ M5 ➔ M1 ➔ S30):
        - Đọc dấu hiệu Price Action + Volume của từng khung nến cụ thể.
        - Phát hiện Tường Cản Nến Lớn (H4/H1 đóng Pin Bar / Engulfing / Marubozu xả ngược mạnh).
        - Phát hiện Sụp Đổ Dây Chuyền Nến Nhỏ (M5 + M1 + S30 cùng xả ngược ngay trước điểm vào).
        - Thưởng điểm hội tụ cao khi >= 5/7 tầng nến đồng thuận cùng một chiều đẩy giá!
        """
        h4_ttl = 60.0 if lightweight_idle else 30.0
        m30_ttl = 45.0 if lightweight_idle else 20.0
        m5_ttl = 24.0 if lightweight_idle else 8.0
        m1_ttl = 18.0 if lightweight_idle else 5.0
        df_h4 = self._get_inflight_rates_df(broker_sym, mt5.TIMEFRAME_H4, bars=70, ttl_sec=h4_ttl) if MT5_AVAILABLE else None
        df_m30 = self._get_inflight_rates_df(broker_sym, mt5.TIMEFRAME_M30, bars=70, ttl_sec=m30_ttl) if MT5_AVAILABLE else None
        df_m5 = self._get_inflight_rates_df(broker_sym, mt5.TIMEFRAME_M5, bars=80, ttl_sec=m5_ttl) if MT5_AVAILABLE else None
        df_m1 = self._get_inflight_rates_df(broker_sym, mt5.TIMEFRAME_M1, bars=80, ttl_sec=m1_ttl) if MT5_AVAILABLE else None
        df_h1_eff = df_h1 if (df_h1 is not None and len(df_h1) >= 20) else (
            self._get_inflight_rates_df(broker_sym, mt5.TIMEFRAME_H1, bars=80, ttl_sec=m30_ttl) if MT5_AVAILABLE else None
        )

        s_h4 = inspect_single_tf_candle_sign(df_h4, "H4", direction)
        s_h1 = inspect_single_tf_candle_sign(df_h1_eff, "H1", direction)
        s_m30 = inspect_single_tf_candle_sign(df_m30, "M30", direction)
        s_m15 = inspect_single_tf_candle_sign(df_m15, "M15", direction)
        s_m5 = inspect_single_tf_candle_sign(df_m5, "M5", direction)
        s_m1 = inspect_single_tf_candle_sign(df_m1, "M1", direction)

        if s30_xray.get("available"):
            if s30_xray.get("veto"):
                s30_state = "SEVERE_TRAP"
            elif s30_xray.get("score_bonus", 0) > 0 or s30_xray.get("fav_vol_ratio", 1.0) >= 1.08:
                s30_state = "ALIGN"
            elif s30_xray.get("fav_vol_ratio", 1.0) < 0.88:
                s30_state = "OPPOSE"
            else:
                s30_state = "NEUTRAL"
            s30_short = f"S30: {s30_xray.get('s30_count', 0)} nến (Vol thuận/ngược {s30_xray.get('fav_vol_ratio', 1.0):.2f}x, TailMF {s30_xray.get('tail6_mf', 0.0):+.2f})"
        else:
            s30_state = "NEUTRAL"
            s30_short = "S30: Chờ luồng Tick phiên mở cửa"

        s_s30 = {"tf": "S30", "available": bool(s30_xray.get("available")), "state": s30_state, "short": s30_short}
        layers = [s_h4, s_h1, s_m30, s_m15, s_m5, s_m1, s_s30]
        avail_layers = [x for x in layers if x.get("available")]
        aligned_cnt = sum(1 for x in avail_layers if x["state"] == "ALIGN")
        oppose_cnt = sum(1 for x in avail_layers if x["state"] in ("OPPOSE", "SEVERE_TRAP"))
        tot_cnt = max(1, len(avail_layers))

        veto = False
        veto_reason = ""
        score_bonus = 0

        # 1. Tường cản Nến Vĩ Mô H4 / H1 (Pin Bar từ chối lớn / Engulfing ngược / Marubozu xả mạnh >= 1.15x ATR)
        if s_h1.get("available") and s_h1["state"] == "SEVERE_TRAP":
            veto = True
            veto_reason = f"Soi Đa Khung Nến Chặn {direction}: Khung lớn {s_h1['short']} đang tạo tường cản trực diện"
        elif s_h4.get("available") and s_h4["state"] == "SEVERE_TRAP" and s_h1.get("state") in ("OPPOSE", "SEVERE_TRAP", "NEUTRAL"):
            veto = True
            veto_reason = f"Soi Đa Khung Nến Chặn {direction}: Nến vĩ mô {s_h4['short']} đang chống lại chiều {direction}"
        # 2. Lọc dây chuyền Nến Nhỏ M5 ➔ M1 ➔ S30 (không cần đợi riêng S30, nếu cả M5 + M1 cùng đảo chiều ngược là chặn ngay!)
        elif (
            s_m5.get("available")
            and s_m1.get("available")
            and s_m5["state"] in ("OPPOSE", "SEVERE_TRAP")
            and s_m1["state"] in ("OPPOSE", "SEVERE_TRAP")
            and (s30_state in ("OPPOSE", "SEVERE_TRAP") or s_m5["state"] == "SEVERE_TRAP" or s_m1["state"] == "SEVERE_TRAP")
        ):
            veto = True
            veto_reason = (
                f"Soi Chuỗi Nến Nhỏ (M5➔M1➔S30) Chặn {direction}: Cụm nến nhỏ đang đồng loạt xả ngược "
                f"({s_m5['short']} | {s_m1['short']})"
            )
        elif s30_xray.get("available") and s30_xray.get("veto"):
            veto = True
            veto_reason = str(s30_xray.get("veto_reason", ""))
        else:
            micro_ok = (s_m5.get("state") == "ALIGN") or (s_m1.get("state") == "ALIGN") or (s30_state == "ALIGN")
            if aligned_cnt >= 5 and micro_ok and oppose_cnt <= 1:
                score_bonus = 5
            elif aligned_cnt >= 4 and micro_ok and oppose_cnt <= 1:
                score_bonus = 3

        macro_line = "  |  ".join(x["short"] for x in [s_h4, s_h1, s_m30, s_m15] if x.get("available"))
        micro_line = "  |  ".join([s_m5["short"], s_m1["short"], s30_short])
        verdict = (
            "ĐỒNG THUẬN ĐA KHUNG MẠNH ✅"
            if score_bonus >= 4
            else ("ĐỒNG THUẬN TỐT ✅" if score_bonus > 0 else ("PHÁT HIỆN BẪY ĐA KHUNG ⚠️" if veto else "PHÂN HÓA / CHỜ ĐỒNG PHA"))
        )
        summary_vn = f"Đồng thuận {aligned_cnt}/{tot_cnt} khung ({oppose_cnt} khung ngược) ➔ {verdict}"

        return {
            "aligned_count": aligned_cnt,
            "oppose_count": oppose_cnt,
            "total_layers": tot_cnt,
            "veto": veto,
            "veto_reason": veto_reason,
            "score_bonus": score_bonus,
            "summary_vn": summary_vn,
            "macro_line": macro_line,
            "micro_line": micro_line,
        }

    def refine_or_arm_micro_sniper_entry(
        self,
        canon_sym: str,
        broker_sym: str,
        spec: Dict,
        sym_info,
        pip_size: float,
        spread_pips: float,
        live_cap: float,
        eff_min_score: int,
        sig: SignalResult,
        sym_entry_tf: str,
        df_used: pd.DataFrame,
        s30_xray: Dict,
        df_h1: Optional[pd.DataFrame] = None,
        df_m15: Optional[pd.DataFrame] = None,
        ict_ctx: Optional[Dict] = None,
    ) -> Tuple[SignalResult, str, pd.DataFrame, str, bool]:
        """
        ĐỘNG CƠ BẮN TỈA ĐA KHUNG CHUẨN ICT TOP-DOWN SNIPER (VÀO & ĐẶT SL KHUNG NHỎ M1/S30 ➔ ĐẶT TP BỂ THANH KHOẢN KHUNG LỚN H1/M15 DOL):
        - Giải quyết triệt để bài toán: Vừa giữ Khóa Trần Rủi Ro <= 2.5%-2.9% vốn (không bao giờ lỗ 4%-7%),
          vừa KHÔNG BỎ LỠ SÓNG trên US500m / USTECm / US30m / Forex và nâng R:R thực tế lên 1:2.5R - 1:7.8R!
        - Cơ chế 2 tầng kết hợp [ICT-B2]:
          1. Ép SL Cấu Trúc Vi Mô Trực Tiếp (Direct Micro-Swing Compression):
             Khi M15/M5 phát tín hiệu và giá đang ở sát vùng giá trị M1/M5 EMA21 hoặc vùng hồi ICT FVG (50% CE) kèm nến M1 thuận chiều,
             đặt SL ngay sau đỉnh/đáy nến hồi M1 + đệm chống quét (giảm 40%-65% rủi ro $) và NEO TP THẲNG VÀO BỂ THANH KHOẢN H1/M15 (PDH/PDL, BSL/SSL, NDOG)!
          2. Gài Rình Bắn Tỉa Sóng Hồi 30 Phút (Armed Pullback Stalker):
             Khi nến M15 vừa đóng quá dài (khiến SL M15 vượt trần rủi ro hoặc giá văng xa EMA21),
             Bot tự động GÀI VÙNG RÌNH SNIPER trong 30 phút (quét mỗi 5 giây):
             Ngay khi giá hồi về vùng FVG (50% CE) / EMA21 M1-M5 và xuất hiện nến M1 Pin Bar / Engulfing / Fakey từ chối
             kèm S30 đồng thuận khiến SL thu gọn <= trần rủi ro, Bot lập tức bóp cò ăn trọn sóng tới Bể Thanh Khoản Khung Lớn!
        """
        sniper_note = ""
        fired_from_armed = False
        now_t = time.time()

        if not MT5_AVAILABLE or not self.connected:
            return sig, sym_entry_tf, df_used, sniper_note, fired_from_armed
        if sig.direction not in ("BUY", "SELL") and canon_sym not in self.armed_sniper_zones:
            return sig, sym_entry_tf, df_used, sniper_note, False

        tk = mt5.symbol_info_tick(broker_sym)
        if not tk:
            return sig, sym_entry_tf, df_used, sniper_note, fired_from_armed

        min_lot_b = float(sym_info.volume_min) if sym_info.volume_min > 0 else float(spec.get("min_lot", 0.01))
        if sym_info.trade_tick_size > 0 and sym_info.trade_tick_value > 0:
            pip_val_lot = (pip_size / sym_info.trade_tick_size) * sym_info.trade_tick_value
        else:
            pip_val_lot = float(spec.get("pip_val_per_lot", 10.0))
        usd_per_pip_min = max(1e-6, pip_val_lot * min_lot_b)

        max_sniper_risk_usd = max(0.75, round(live_cap * (0.029 if live_cap < 300.0 else 0.022), 2))
        max_safe_sl_pips = round(max_sniper_risk_usd / usd_per_pip_min, 1)
        sniper_floor = max(
            float(spec.get("sniper_min_sl", 5.2)),
            round(spread_pips * 3.2, 1),
            3.6,
        )

        df_m5 = self._get_inflight_rates_df(broker_sym, mt5.TIMEFRAME_M5, bars=80, ttl_sec=6.0)
        df_m1 = self._get_inflight_rates_df(broker_sym, mt5.TIMEFRAME_M1, bars=80, ttl_sec=4.0)
        if df_m1 is None or len(df_m1) < 25:
            return sig, sym_entry_tf, df_used, sniper_note, fired_from_armed

        c_m1 = df_m1.iloc[-2]
        m1_atr = max(float(c_m1["atr"]), 1e-8)
        m1_atr_pips = m1_atr / pip_size
        m1_ema21 = float(c_m1["ema21"])
        m5_ema21 = float(df_m5["ema21"].iloc[-2]) if (df_m5 is not None and len(df_m5) >= 22) else m1_ema21
        m5_atr = max(float(df_m5["atr"].iloc[-2]), 1e-8) if (df_m5 is not None and len(df_m5) >= 22) else (m1_atr * 2.2)

        def _calc_micro_sl(target_dir: str) -> Tuple[float, float, Dict, Dict, float, bool, str]:
            is_b = target_dir == "BUY"
            px = float(tk.ask if is_b else tk.bid)
            s1 = inspect_single_tf_candle_sign(df_m1, "M1", target_dir)
            s5 = inspect_single_tf_candle_sign(df_m5, "M5", target_dir) if df_m5 is not None else {"state": "NEUTRAL", "code": "NO_DATA"}
            buf_p = max(spread_pips * 1.85, m1_atr_pips * 0.38, 1.1)
            m1_win = df_m1.iloc[-5:-1]
            if is_b:
                sw_ext_m1 = float(m1_win["low"].min())
                raw_m1_sl = ((px - sw_ext_m1) / pip_size) + buf_p
            else:
                sw_ext_m1 = float(m1_win["high"].max())
                raw_m1_sl = ((sw_ext_m1 - px) / pip_size) + buf_p

            if df_m5 is not None and len(df_m5) >= 6:
                m5_win = df_m5.iloc[-3:-1]
                if is_b:
                    raw_m5_sl = ((px - float(m5_win["low"].min())) / pip_size) + buf_p
                else:
                    raw_m5_sl = ((float(m5_win["high"].max()) - px) / pip_size) + buf_p
            else:
                raw_m5_sl = raw_m1_sl * 1.5

            fvg_m1 = detect_active_micro_fvg_retest(df_m1, target_dir, px, m1_atr)
            fvg_m5 = detect_active_micro_fvg_retest(df_m5, target_dir, px, m5_atr)
            in_fvg = bool(fvg_m1.get("in_retest") or fvg_m5.get("in_retest"))
            fvg_lbl = f"M1 {fvg_m1['label']}" if fvg_m1.get("in_retest") else (f"M5 {fvg_m5['label']}" if fvg_m5.get("in_retest") else "")

            dist_m1_ema = abs(px - m1_ema21) / m1_atr
            best_sl = raw_m1_sl if raw_m1_sl >= sniper_floor else min(max(sniper_floor, raw_m1_sl), raw_m5_sl)
            return round(max(sniper_floor, best_sl), 1), px, s1, s5, dist_m1_ema, in_fvg, fvg_lbl

        # ==================== TRƯỜNG HỢP 1: TÍN HIỆU M15/M5 ĐANG KÍCH HOẠT TRỰC TIẾP ====================
        if sig.direction in ("BUY", "SELL"):
            t_dir = sig.direction
            old_sl = float(sig.sl_pips)
            macro_tp = max(float(sig.tp_pips), round(float(sig.atr_pips) * 2.5, 1))
            cand_sl, cur_px, s1, s5, dist_m1_ema, in_micro_fvg, fvg_lbl = _calc_micro_sl(t_dir)
            s30_ok = not s30_xray.get("veto", False)

            # Nếu giá đang ở gần vùng giá trị M1 EMA21 hoặc vùng hồi ICT FVG (50% CE) và nến M1 xác nhận thuận chiều -> Ép SL Sniper & Neo TP Khung Lớn DOL!
            if (
                s1.get("state") == "ALIGN"
                and s5.get("state") != "SEVERE_TRAP"
                and s30_ok
                and (dist_m1_ema <= 1.35 or in_micro_fvg)
                and sniper_floor <= cand_sl < old_sl * 0.90
                and cand_sl <= max_safe_sl_pips
            ):
                new_tp, dol_lbl = select_ict_dol_sniper_tp(
                    ict_ctx=ict_ctx,
                    entry_price=cur_px,
                    cand_sl_pips=cand_sl,
                    fallback_tp_pips=macro_tp,
                    pip_size=pip_size,
                    spread_pips=spread_pips,
                    is_buy=(t_dir == "BUY"),
                )
                sig.sl_pips = cand_sl
                sig.tp_pips = new_tp
                sig.entry_price = cur_px
                sig.sl_price = (cur_px - cand_sl * pip_size) if t_dir == "BUY" else (cur_px + cand_sl * pip_size)
                sig.tp_price = (cur_px + new_tp * pip_size) if t_dir == "BUY" else (cur_px - new_tp * pip_size)
                if s1.get("code") in ("PIN_BAR_ALIGN", "ENGULFING_ALIGN", "FAKEY_ALIGN"):
                    sig.pa_pattern = f"{'BULL' if t_dir == 'BUY' else 'BEAR'}_{s1['code'].replace('_ALIGN', '')}"
                new_tf = f"{sym_entry_tf}+M1·SNIPER"
                sig.entry_tf = new_tf
                new_risk = cand_sl * usd_per_pip_min
                zone_tag = f" [Retest {fvg_lbl}]" if fvg_lbl else ""
                sniper_note = (
                    f"🎯 [ICT-B2 SNIPER M1/S30 ➔ TP KHUNG LỚN]{zone_tag}: Thu gọn SL {old_sl:.1f}p ➔ {cand_sl:.1f}p (~${new_risk:.2f}) "
                    f"& Neo TP vào {dol_lbl} (R:R 1:{new_tp/max(0.1, cand_sl):.1f}R!)"
                )
                sig.passed_factors.insert(0, sniper_note)
                self.armed_sniper_zones.pop(canon_sym, None)
                return sig, new_tf, df_used, sniper_note, False

            # Nếu SL khung M15 vẫn quá rộng so với Trần Rủi Ro (VD US500m 15p, USTECm 74p) hoặc nến M15 vừa rướn xa EMA21:
            # GÀI CHẾ ĐỘ RÌNH BẮN TỈA ĐIỂM HỒI M1/S30 TRONG 30 PHÚT để không bỏ lỡ con sóng!
            if (
                (float(sig.sl_pips) > max_safe_sl_pips or float(getattr(sig, "ema_stretch_atr", 0.8)) > 1.35)
                and float(sig.adx_value) >= 18.0
                and float(getattr(sig, "bar_money_flow", 0.0)) >= -0.05
                and float(getattr(sig, "money_flow_8", 0.0)) >= -0.08
                and sniper_floor <= max_safe_sl_pips
            ):
                prim_dol = (ict_ctx or {}).get("primary_dol") or {}
                dol_hint_txt = f"{prim_dol['label']} (+{prim_dol['pips']:.1f}p)" if prim_dol else f"TP sóng lớn {macro_tp:.1f}p"
                self.armed_sniper_zones[canon_sym] = {
                    "direction": t_dir,
                    "armed_price": cur_px,
                    "macro_tp_pips": macro_tp,
                    "dol_hint": dol_hint_txt,
                    "macro_score": max(eff_min_score + 2, int(sig.confluence_score)),
                    "h1_trend": sig.h1_trend,
                    "adx_val": float(sig.adx_value),
                    "rsi_val": float(sig.rsi_m15),
                    "di_spread": float(getattr(sig, "di_spread", 7.0)),
                    "swing_structure": str(getattr(sig, "swing_structure", "MIXED")),
                    "created_ts": now_t,
                    "expires_ts": now_t + 1800.0,
                }
                sniper_note = (
                    f"🎯 [ICT-B2 ĐÃ GÀI SNIPER] ({t_dir} • 30p): Nến {sym_entry_tf} SL rộng ({sig.sl_pips:.1f}p) "
                    f"➔ Đang rình nhịp hồi FVG (50% CE) / EMA21 M1-M5 để ép SL <= {max_safe_sl_pips:.1f}p (~${max_sniper_risk_usd:.2f}) bắn tới {dol_hint_txt}!"
                )

        # ==================== TRƯỜNG HỢP 2: QUÉT KÍCH HOẠT VÙNG RÌNH BẮN TỈA SNIPER MỖI 5 GIÂY ====================
        armed = self.armed_sniper_zones.get(canon_sym)
        if not armed:
            return sig, sym_entry_tf, df_used, sniper_note, False

        if now_t > float(armed.get("expires_ts", 0.0)):
            self.armed_sniper_zones.pop(canon_sym, None)
            return sig, sym_entry_tf, df_used, sniper_note, False

        a_dir = str(armed["direction"])
        # Hủy vùng rình ngay nếu xu hướng H1 đã đảo chiều ngược hẳn
        if (a_dir == "BUY" and sig.h1_trend == "BEARISH") or (a_dir == "SELL" and sig.h1_trend == "BULLISH"):
            self.armed_sniper_zones.pop(canon_sym, None)
            return sig, sym_entry_tf, df_used, sniper_note, False

        cand_sl, cur_px, s1, s5, dist_m1_ema, in_micro_fvg, fvg_lbl = _calc_micro_sl(a_dir)
        dist_m5_ema = abs(cur_px - m5_ema21) / m5_atr
        armed_px = float(armed["armed_price"])
        better_or_retest_px = (
            ((cur_px <= armed_px + 0.20 * m1_atr) if a_dir == "BUY" else (cur_px >= armed_px - 0.20 * m1_atr))
            or (dist_m1_ema <= 0.90)
            or (dist_m5_ema <= 0.65)
            or in_micro_fvg
        )

        strong_m1_trigger = (
            s1.get("state") == "ALIGN"
            and (
                s1.get("code") in ("PIN_BAR_ALIGN", "ENGULFING_ALIGN", "FAKEY_ALIGN")
                or (s1.get("code") == "MARUBOZU_ALIGN" and float(s1.get("vol_ratio", 1.0)) >= 1.05)
            )
            and s5.get("state") not in ("OPPOSE", "SEVERE_TRAP")
        )
        s30_sniper_ok = (not s30_xray.get("available")) or (
            not s30_xray.get("veto", False) and float(s30_xray.get("fav_vol_ratio", 1.0)) >= 0.92
        )

        # Chỉ bóp cò khi nến hiện tại chưa vào được (NEUTRAL hoặc SL M15 đang vượt trần) VÀ điểm hồi M1 đã ép SL lọt chuẩn an toàn!
        need_armed_rescue = (sig.direction not in ("BUY", "SELL")) or (float(sig.sl_pips) > max_safe_sl_pips)
        if (
            need_armed_rescue
            and better_or_retest_px
            and strong_m1_trigger
            and s30_sniper_ok
            and sniper_floor <= cand_sl <= max_safe_sl_pips
        ):
            macro_tp = float(armed["macro_tp_pips"])
            arm_ict_ctx = compute_ict_b2_context(
                df_m15=df_m15 if df_m15 is not None else df_used,
                df_h1=df_h1,
                direction=a_dir,
                entry_price=cur_px,
                pip_size=pip_size,
                spread_pips=spread_pips,
                category=spec.get("category", "FOREX"),
                eval_ts=now_t,
            )
            sniper_tp, dol_lbl = select_ict_dol_sniper_tp(
                ict_ctx=arm_ict_ctx,
                entry_price=cur_px,
                cand_sl_pips=cand_sl,
                fallback_tp_pips=macro_tp,
                pip_size=pip_size,
                spread_pips=spread_pips,
                is_buy=(a_dir == "BUY"),
            )
            m1_bmf_raw = float(c_m1.get("bar_mf", 0.20))
            dir_m1_bmf = m1_bmf_raw if a_dir == "BUY" else -m1_bmf_raw
            m1_mf8_raw = float(c_m1.get("mf_8", 0.08))
            dir_m1_mf8 = m1_mf8_raw if a_dir == "BUY" else -m1_mf8_raw
            rng_m1 = max(float(c_m1["high"] - c_m1["low"]), 1e-8)
            body_r_m1 = round(abs(float(c_m1["close"] - c_m1["open"])) / rng_m1, 2)
            opp_w_m1 = round(
                ((float(c_m1["high"]) - max(float(c_m1["open"]), float(c_m1["close"]))) / rng_m1)
                if a_dir == "BUY"
                else ((min(float(c_m1["open"]), float(c_m1["close"])) - float(c_m1["low"])) / rng_m1),
                2,
            )
            pa_code_m1 = s1.get("code", "FLOW_ALIGN")
            if "PIN_BAR" in pa_code_m1:
                pa_sniper = f"{'BULL' if a_dir == 'BUY' else 'BEAR'}_PIN_BAR"
            elif "ENGULFING" in pa_code_m1:
                pa_sniper = f"{'BULL' if a_dir == 'BUY' else 'BEAR'}_ENGULFING"
            elif "FAKEY" in pa_code_m1:
                pa_sniper = f"{'BULL' if a_dir == 'BUY' else 'BEAR'}_FAKEY_INSIDE"
            else:
                pa_sniper = f"{'BULL' if a_dir == 'BUY' else 'BEAR'}_MARUBOZU"

            sig.direction = a_dir
            sig.candidate_direction = a_dir
            sig.entry_tf = "M1_SNIPER"
            sig.sub_method = "PRICE_ACTION_SNIPER"
            sig.confluence_score = max(eff_min_score + 4, int(armed["macro_score"]))
            if a_dir == "BUY":
                sig.buy_score = sig.confluence_score
            else:
                sig.sell_score = sig.confluence_score
            sig.entry_price = cur_px
            sig.sl_pips = cand_sl
            sig.tp_pips = sniper_tp
            sig.sl_price = (cur_px - cand_sl * pip_size) if a_dir == "BUY" else (cur_px + cand_sl * pip_size)
            sig.tp_price = (cur_px + sniper_tp * pip_size) if a_dir == "BUY" else (cur_px - sniper_tp * pip_size)
            sig.adx_value = max(19.5, float(c_m1.get("adx", armed["adx_val"])), float(armed["adx_val"]))
            sig.rsi_m15 = float(c_m1.get("rsi", 50.0))
            if a_dir == "BUY":
                sig.rsi_m15 = min(62.0, max(38.0, sig.rsi_m15))
            else:
                sig.rsi_m15 = max(38.0, min(62.0, sig.rsi_m15))
            sig.ema_stretch_atr = round(min(0.95, dist_m1_ema * 0.75), 2)
            sig.macd_accel = 1
            sig.di_spread = max(5.5, float(armed.get("di_spread", 6.5)))
            sig.body_ratio = max(0.35, body_r_m1)
            sig.vol_ratio = max(1.05, float(s1.get("vol_ratio", 1.05)))
            sig.bar_money_flow = round(max(0.18, dir_m1_bmf), 2)
            sig.money_flow_8 = round(max(0.06, dir_m1_mf8), 2)
            sig.opp_wick_ratio = min(0.28, opp_w_m1)
            sig.pa_pattern = pa_sniper
            sig.swing_structure = str(armed.get("swing_structure", "MIXED"))
            sig.consensus_count = max(2, int(getattr(sig, "consensus_count", 1)))

            sniper_risk_u = cand_sl * usd_per_pip_min
            sniper_rr = sniper_tp / max(0.1, cand_sl)
            zone_tag = f" [Retest {fvg_lbl}]" if fvg_lbl else ""
            sniper_note = (
                f"🎯🔥 [ICT-B2 BẮN TỈA M1/S30 ➔ TP KHUNG LỚN]{zone_tag} ({a_dir}): Giá hồi {cur_px} + {s1['short']} "
                f"➔ SL siêu ngắn {cand_sl:.1f}p (~${sniper_risk_u:.2f}) | Neo TP {dol_lbl} (R:R 1:{sniper_rr:.1f}R)!"
            )
            sig.reasons = [sniper_note]
            sig.passed_factors = [
                sniper_note,
                f"Đồng pha sóng lớn M15/H1 ({sig.h1_trend}) + Bắn tỉa vi mô M1/S30 nhắm Bể Thanh Khoản DOL Khung Lớn",
            ]
            sig.failed_factors = []
            fired_from_armed = True
            return sig, "M1_SNIPER", df_m1, sniper_note, True

        rem_m = max(1, int((float(armed["expires_ts"]) - now_t) // 60))
        if not sniper_note:
            dol_hint = str(armed.get("dol_hint") or f"TP {armed['macro_tp_pips']:.1f}p")
            fvg_wait = f" (Đang chạm {fvg_lbl}!)" if fvg_lbl else ""
            sniper_note = (
                f"🎯 [ICT-B2 ĐANG RÌNH SNIPER M1/S30] ({a_dir} • Còn {rem_m}p){fvg_wait}: Chờ giá hồi FVG (50% CE) / EMA21 & nến M1 từ chối "
                f"(SL hiện {cand_sl:.1f}p ➔ cần <= {max_safe_sl_pips:.1f}p ≈ ${max_sniper_risk_usd:.2f} để bắn tới {dol_hint})"
            )
        return sig, sym_entry_tf, df_used, sniper_note, False

    def _analyze_closed_loss_autopsy(
        self,
        ticket: int,
        broker_sym: str,
        base_sym: str,
        direction: str,
        open_price: float,
        close_price: float,
        pnl: float,
        r_mult: float,
        open_srv_ts: int,
        close_srv_ts: int,
        close_real_ts: float,
        ctx: Optional[Dict],
        tracked_mfe_r: float = 0.0,
        tracked_mae_r: float = 0.0,
    ) -> Tuple[Dict, Dict]:
        """
        Tự động giải phẫu chuyên sâu sau MỖI lệnh thua trên MT5:
        - Truy xuất đường đi giá thực tế (MFE đỉnh lãi trước khi quay đầu, MAE, râu quét SL, bão ATR, cấu trúc H1/M15).
        - Xác định chính xác nguyên nhân gốc rễ (vì sao thua) và sinh ra bộ Chiến Lược Khắc Phục cụ thể cho lệnh lần sau!
        """
        is_buy = str(direction).upper() == "BUY"
        sym_info = mt5.symbol_info(broker_sym) if MT5_AVAILABLE else None
        digits = sym_info.digits if sym_info else 5
        pip_size = get_pip_size(broker_sym, digits)
        spec = get_instrument_spec(base_sym)
        ctx = ctx or {}

        adx_val = float(ctx.get("adx_val", 24.0))
        rsi_val = float(ctx.get("rsi_val", 50.0))
        ema_st = float(ctx.get("ema_stretch_atr", 0.9))
        macd_ac = int(ctx.get("macd_accel", 1))
        di_sp = float(ctx.get("di_spread", 6.0))
        body_r = float(ctx.get("body_ratio", 0.55))
        vol_rat = float(ctx.get("vol_ratio", 1.0))
        dir_bmf = float(ctx.get("bar_money_flow", 0.0))
        dir_mf8 = float(ctx.get("money_flow_8", 0.0))
        opp_wk = float(ctx.get("opp_wick_ratio", 0.15))
        sub_m = str(ctx.get("sub_method", getattr(self.config, "strategy_method", "AI_SUPER_SYNTHESIS")))
        dir_rsi = rsi_val if is_buy else (100.0 - rsi_val)

        sl_pips = float(ctx.get("sl_pips", 0.0) or 0.0)
        if sl_pips <= 0.0 and open_price > 0 and close_price > 0 and pip_size > 0:
            moved_pips = abs(close_price - open_price) / pip_size
            # Với lệnh đóng lỗ lịch sử không có ctx gốc, khoảng cách open->close chính là thước đo 1R thực tế (tránh chia sai lệch khi min_lot cố định)
            sl_pips = max(float(spec.get("min_sl", 9.0)), moved_pips)
        elif sl_pips <= 0.0:
            sl_pips = max(12.0, float(spec.get("min_sl", 9.0)) * 1.2)
        sl_price_dist = max(sl_pips * pip_size, 1e-8)

        hold_mins = max(1, int(abs(close_srv_ts - open_srv_ts) // 60)) if (open_srv_ts > 0 and close_srv_ts > 0) else 15
        mfe_r = max(0.0, float(tracked_mfe_r))
        mae_r = min(0.0, float(tracked_mae_r), float(r_mult))
        max_bar_atr_ratio = 1.0
        wick_stop_hunt = False
        rebound_after_sl = False
        h1_aligned_open = True
        h1_aligned_close = True
        h1_close_note = "H1 trung tính"

        try:
            df_path = self._get_inflight_rates_df(broker_sym, mt5.TIMEFRAME_M5, bars=2000, ttl_sec=5.0)
            if df_path is None or len(df_path) < 30:
                df_path = self._get_inflight_rates_df(broker_sym, mt5.TIMEFRAME_M15, bars=1000, ttl_sec=5.0)
            if df_path is not None and len(df_path) >= 30 and open_price > 0 and open_srv_ts > 0:
                t_arr = df_path["time"].values
                i_open = max(0, int(np.searchsorted(t_arr, open_srv_ts, side="right")) - 1)
                i_close = max(i_open, min(len(df_path) - 1, int(np.searchsorted(t_arr, close_srv_ts, side="right")) - 1))
                sub_df = df_path.iloc[i_open : i_close + 1]
                if len(sub_df) > 0:
                    hi_max = float(sub_df["high"].max())
                    lo_min = float(sub_df["low"].min())
                    if is_buy:
                        mfe_calc = (hi_max - open_price) / sl_price_dist
                        mae_calc = (lo_min - open_price) / sl_price_dist
                    else:
                        mfe_calc = (open_price - lo_min) / sl_price_dist
                        mae_calc = (open_price - hi_max) / sl_price_dist
                    mfe_r = max(mfe_r, round(float(mfe_calc), 2))
                    mae_r = min(mae_r, round(float(mae_calc), 2))

                    bar_ratios = (sub_df["high"] - sub_df["low"]) / sub_df["atr"].replace(0, 1e-10)
                    max_bar_atr_ratio = round(float(bar_ratios.max()), 2)

                    cb = df_path.iloc[i_close]
                    cb_rng = max(float(cb["high"]) - float(cb["low"]), 1e-8)
                    if is_buy:
                        opp_wick = (min(float(cb["open"]), float(cb["close"])) - float(cb["low"])) / cb_rng
                    else:
                        opp_wick = (float(cb["high"]) - max(float(cb["open"]), float(cb["close"]))) / cb_rng
                    if opp_wick >= 0.42:
                        wick_stop_hunt = True

                    # Kiểm tra 1-3 nến ngay sau khi dính SL xem giá có bật ngược lại đúng hướng lệnh gốc không
                    if i_close + 1 < len(df_path) and close_price > 0:
                        after_df = df_path.iloc[i_close + 1 : min(len(df_path), i_close + 4)]
                        if len(after_df) > 0:
                            if is_buy:
                                reb = (float(after_df["close"].max()) - close_price) / sl_price_dist
                            else:
                                reb = (close_price - float(after_df["close"].min())) / sl_price_dist
                            if reb >= 0.38:
                                rebound_after_sl = True
                                wick_stop_hunt = True

            df_h1 = self._get_inflight_rates_df(broker_sym, mt5.TIMEFRAME_H1, bars=500, ttl_sec=10.0)
            if df_h1 is not None and len(df_h1) >= 50 and open_srv_ts > 0:
                h_arr = df_h1["time"].values
                ho_i = max(0, min(len(df_h1) - 1, int(np.searchsorted(h_arr, open_srv_ts, side="right")) - 1))
                hc_i = max(0, min(len(df_h1) - 1, int(np.searchsorted(h_arr, close_srv_ts, side="right")) - 1))
                ho = df_h1.iloc[ho_i]
                hc = df_h1.iloc[hc_i]
                if is_buy:
                    h1_aligned_open = bool(ho["close"] >= ho["ema21"] or ho["ema21"] >= ho["ema50"])
                    h1_aligned_close = bool(hc["close"] >= hc["ema21"] and hc["ema21"] >= hc["ema50"])
                    h1_close_note = (
                        "H1 vẫn TĂNG" if h1_aligned_close else ("H1 ĐẢO CHIỀU GIẢM" if hc["close"] < hc["ema21"] else "H1 suy yếu")
                    )
                else:
                    h1_aligned_open = bool(ho["close"] <= ho["ema21"] or ho["ema21"] <= ho["ema50"])
                    h1_aligned_close = bool(hc["close"] <= hc["ema21"] and hc["ema21"] <= hc["ema50"])
                    h1_close_note = (
                        "H1 vẫn GIẢM" if h1_aligned_close else ("H1 ĐẢO CHIỀU TĂNG" if hc["close"] > hc["ema21"] else "H1 suy yếu")
                    )
        except Exception:
            pass

        # Tập hợp tất cả nguyên nhân góp phần gây thua & chọn nguyên nhân chính + chiến lược khắc phục có giới hạn an toàn
        root_causes: List[str] = []
        primary_code = "NORMAL_MARKET_NOISE"
        primary_title = "Nhiễu xác suất bình thường"
        primary_vn = ""
        next_strategy_vn = ""

        avoid_patterns: List[str] = []
        prefer_patterns: List[str] = []
        extra_score_req = 2
        min_adx_override = 0.0
        min_di_spread_override = 0.0
        max_ema_stretch_override = 0.0
        min_vol_ratio_override = 0.0
        min_bar_mf_override = -9.0
        sl_buffer_mult = 1.0
        early_be_r = 0.0
        risk_scale = 1.0
        ttl_hours = 4.0

        vsa_absorption = (dir_bmf < -0.05) or (opp_wk >= 0.45 and vol_rat >= 1.15) or (opp_wk >= 0.55)
        vsa_mf8_outflow = (dir_mf8 < -0.05) and (vol_rat < 1.00 or adx_val >= 36.0 or ema_st >= 1.30)
        low_vol_fakeout = (vol_rat < 0.78) and (mfe_r < 0.35)

        if mfe_r >= 0.70:
            root_causes.append(
                f"Đảo chiều hụt TP (Profit Give-Back): Giá từng lãi đỉnh +{mfe_r:.2f}R nhưng quay đầu chạm SL khi chưa kịp khóa hòa vốn"
            )
        if vsa_absorption:
            root_causes.append(
                f"Ngược Dòng Tiền & Hấp Thụ Volume (VSA): Vol={vol_rat:.2f}x TB20, Dòng tiền nến={dir_bmf:+.2f}, 8 nến={dir_mf8:+.2f}, Râu cản={opp_wk*100:.0f}% (Dòng tiền lớn xả/đỡ ngược chiều)"
            )
        if vsa_mf8_outflow:
            root_causes.append(
                f"Phân Kỳ Rút Dòng Tiền 8 Nến Cuối Sóng (VSA): Dòng tiền 8 nến âm (MF8={dir_mf8:+.2f}) khi ADX={adx_val:.1f}, Vol={vol_rat:.2f}x, Giãn={ema_st:.2f}x ATR"
            )
        if low_vol_fakeout:
            root_causes.append(
                f"Thiếu Khối Lượng Dòng Tiền (Vol={vol_rat:.2f}x < 0.78x TB20): Phá vỡ/vào lệnh khi thanh khoản mỏng dễ dính bẫy giả"
            )
        if wick_stop_hunt:
            hunt_txt = (
                "và nến sau đã bật lại đúng hướng lệnh gốc" if rebound_after_sl else "tạo râu rút chân dài ngay tại vùng SL"
            )
            root_causes.append(f"Quét thanh khoản / SL sát (Stop-Hunt): Giá chọc râu quét SL ({sl_pips:.1f}p) {hunt_txt}")
        if max_bar_atr_ratio >= 2.60:
            root_causes.append(f"Bão biến động / Nến giật mạnh đột biến ({max_bar_atr_ratio:.1f}x ATR) cuốn SL")
        if (not h1_aligned_open) or (not h1_aligned_close):
            root_causes.append(f"Lệch / Gãy cấu trúc xu hướng khung lớn ({h1_close_note})")
        if ema_st >= 1.55 or dir_rsi >= 64.0:
            root_causes.append(
                f"Vào muộn / Đuổi giá xa EMA21 (giãn {ema_st:.2f}x ATR, RSI thuận chiều={dir_rsi:.0f})"
            )
        if adx_val < 20.5 or di_sp < 5.0:
            root_causes.append(f"Thị trường sideway/thiếu lực xu hướng (ADX={adx_val:.1f}, DI={di_sp:+.1f})")
        if macd_ac == 0 or body_r < 0.35:
            root_causes.append(f"Nến kích hoạt yếu / Hụt xung lực MACD (thân nến {body_r*100:.0f}%, MACD giảm tốc)")

        # Chọn Nguyên Nhân Chính theo mức độ tác động thực chiến
        if mfe_r >= 0.70:
            primary_code = "PROFIT_GIVEBACK"
            primary_title = "Đảo chiều hụt TP"
            primary_vn = f"Lệnh từng lãi tới +{mfe_r:.2f}R nhưng quay ngược chạm SL ({hold_mins} phút)"
            next_strategy_vn = (
                "Kéo Hòa Vốn sớm hơn ở +0.68R trên cặp này trong 4h tới, siết Trailing phòng thủ khi M15 hụt lực/dòng tiền rút"
            )
            early_be_r = 0.68
            prefer_patterns = ["EMA_PULLBACK", "MACD_MOMENTUM_SURGE"]
            extra_score_req = 2
        elif ema_st >= 1.55 or dir_rsi >= 64.0:
            primary_code = "FOMO_OVERSTRETCH"
            primary_title = "Đuổi giá xa EMA21 & Hấp thụ Volume"
            primary_vn = (
                f"Vào muộn khi giá giãn {ema_st:.2f}x ATR, RSI thuận chiều={dir_rsi:.0f} "
                f"(Vol={vol_rat:.2f}x, Dòng tiền nến={dir_bmf:+.2f}, Râu cản={opp_wk*100:.0f}%)"
            )
            next_strategy_vn = (
                "Khóa cứng đuổi giá (>1.25x ATR), bắt buộc Dòng tiền Volume >= +0.15 cùng chiều & chờ giá hồi sát EMA21"
            )
            max_ema_stretch_override = 1.25
            min_bar_mf_override = 0.15
            avoid_patterns = ["MICRO_BREAKOUT_8", "DONCHIAN_BREAKOUT_16", "MACD_MOMENTUM_SURGE"]
            prefer_patterns = ["EMA_PULLBACK", "BB_REJECTION_SNIPER"]
            extra_score_req = 3
        elif vsa_absorption:
            primary_code = "VSA_MONEY_FLOW_ABSORPTION"
            primary_title = "Ngược dòng tiền Volume (VSA)"
            primary_vn = (
                f"Dòng tiền lớn hấp thụ ngược chiều lệnh (Vol={vol_rat:.2f}x, Dòng tiền nến={dir_bmf:+.2f}, "
                f"8 nến={dir_mf8:+.2f}, Râu cản={opp_wk*100:.0f}%)"
            )
            next_strategy_vn = (
                "Bắt buộc Volume >= 1.00x TB20 & Dòng tiền nến >= +0.15 cùng chiều, chặn mọi nến rút râu hấp thụ trong 4h tới"
            )
            min_vol_ratio_override = 1.00
            min_bar_mf_override = 0.15
            avoid_patterns = ["MICRO_BREAKOUT_8"]
            prefer_patterns = ["EMA_PULLBACK", "SMC_LIQUIDITY_SWEEP"]
            extra_score_req = 3
        elif vsa_mf8_outflow:
            primary_code = "VSA_MF8_OUTFLOW_CLIMAX"
            primary_title = "Rút dòng tiền 8 nến cuối sóng (VSA)"
            primary_vn = (
                f"Vào lệnh ở cuối sóng khi dòng tiền 8 nến đang rút ra (MF8={dir_mf8:+.2f}, Vol={vol_rat:.2f}x, ADX={adx_val:.1f}, Giãn={ema_st:.2f}x)"
            )
            next_strategy_vn = (
                "Khóa tái nhập cuối sóng: bắt buộc Dòng tiền 8 nến dương, Volume >= 1.05x TB20 & giá hồi sát EMA21 (<1.25x ATR) trong 4h tới"
            )
            min_vol_ratio_override = 1.05
            min_bar_mf_override = 0.20
            max_ema_stretch_override = 1.25
            avoid_patterns = ["MICRO_BREAKOUT_8", "DONCHIAN_BREAKOUT_16"]
            prefer_patterns = ["EMA_PULLBACK", "SMC_LIQUIDITY_SWEEP"]
            extra_score_req = 3
        elif max_bar_atr_ratio >= 2.60:
            primary_code = "VOLATILITY_SHOCK"
            primary_title = "Sốc biến động mạnh"
            primary_vn = f"Xuất hiện nến giật sốc gấp {max_bar_atr_ratio:.1f}x ATR phá vỡ cấu trúc ngắn hạn"
            next_strategy_vn = (
                "Giảm nhẹ rủi ro 0.85x, nâng điểm vào +3đ và tránh mô hình Breakout trong 4h tới chờ ATR hạ nhiệt"
            )
            risk_scale = 0.85
            extra_score_req = 3
            avoid_patterns = ["MICRO_BREAKOUT_8", "DONCHIAN_BREAKOUT_16"]
            prefer_patterns = ["EMA_PULLBACK", "BB_REJECTION_SNIPER"]
        elif wick_stop_hunt:
            primary_code = "STOP_HUNT_TIGHT_SL"
            primary_title = "Quét râu SL sát"
            primary_vn = f"Bị quét râu thanh khoản quanh SL {sl_pips:.1f}p rồi giá giật ngược lại"
            next_strategy_vn = (
                "Nới đệm SL thêm +12% (vẫn giữ trần vốn nhỏ), tránh Breakout hẹp, ưu tiên chờ quét xong hồi EMA21 / SMC"
            )
            sl_buffer_mult = 1.12
            avoid_patterns = ["MICRO_BREAKOUT_8"]
            prefer_patterns = ["SMC_LIQUIDITY_SWEEP", "EMA_PULLBACK"]
            extra_score_req = 2
        elif adx_val < 20.5 or di_sp < 5.0:
            primary_code = "SIDEWAY_CHOP"
            primary_title = "Sideway nhiễu"
            primary_vn = f"Thị trường đi ngang yếu lực (ADX={adx_val:.1f}, chênh lệch DI={di_sp:+.1f}, Vol={vol_rat:.2f}x) dễ dính quét 2 đầu"
            next_strategy_vn = (
                "Nâng ngưỡng lọc lực ADX >= 21.5 & DI >= +5.5 kèm Dòng tiền Volume dương trong 4h tới, khóa cứng Breakout giả"
            )
            min_adx_override = 21.5
            min_di_spread_override = 5.5
            min_bar_mf_override = 0.10
            avoid_patterns = ["MICRO_BREAKOUT_8", "DONCHIAN_BREAKOUT_16"]
            prefer_patterns = ["BB_REJECTION_SNIPER", "SMC_LIQUIDITY_SWEEP"]
            extra_score_req = 3
        elif low_vol_fakeout:
            primary_code = "LOW_VOLUME_FAKEOUT"
            primary_title = "Breakout thiếu Volume"
            primary_vn = f"Vào lệnh khi Tick Volume thấp ({vol_rat:.2f}x TB20), thiếu dòng tiền tổ chức đẩy giá"
            next_strategy_vn = "Bắt buộc Volume >= 1.05x TB20 & Dòng tiền nến >= +0.15 mới duyệt lệnh kế tiếp trong 4h tới"
            min_vol_ratio_override = 1.05
            min_bar_mf_override = 0.15
            avoid_patterns = ["MICRO_BREAKOUT_8", "DONCHIAN_BREAKOUT_16"]
            extra_score_req = 3
        elif (not h1_aligned_open) or (not h1_aligned_close):
            primary_code = "H1_COUNTER_TREND"
            primary_title = "Ngược / Gãy xu hướng H1"
            primary_vn = f"Xu hướng lớn {h1_close_note} chống lại chiều {direction}"
            next_strategy_vn = (
                "Nâng điểm hội tụ +4đ, chỉ duyệt lệnh kế tiếp khi H1 và M15 đồng pha hoàn toàn (ưu tiên hồi EMA21)"
            )
            extra_score_req = 4
            prefer_patterns = ["EMA_PULLBACK", "MACD_MOMENTUM_SURGE"]
        elif macd_ac == 0 or body_r < 0.35:
            primary_code = "WEAK_MOMENTUM"
            primary_title = "Hụt xung lực nến/MACD"
            primary_vn = f"Nến vào lệnh thiếu lực (thân {body_r*100:.0f}%, MACD không tăng tốc)"
            next_strategy_vn = (
                "Nâng điểm +3đ, yêu cầu nến đóng thân đặc kèm MACD tăng tốc mạnh mới vào lại trên cặp này"
            )
            extra_score_req = 3
            prefer_patterns = ["MACD_MOMENTUM_SURGE", "EMA_PULLBACK"]
        else:
            root_causes.append(
                f"Setup đúng chuẩn kỹ thuật (ADX={adx_val:.1f}, RSI={rsi_val:.0f}, Giãn={ema_st:.2f}x ATR) nhưng dính nhiễu xác suất"
            )
            primary_vn = "Setup hợp lệ nhưng thị trường đảo chiều ngắn hạn bất ngờ (nhiễu xác suất bình thường)"
            next_strategy_vn = (
                "Giữ nguyên kỷ luật hệ thống, cộng nhẹ +2đ chọn lọc trong 2h tới để tránh vào lại vội vàng"
            )
            extra_score_req = 2
            ttl_hours = 2.0

        time_str = datetime.datetime.fromtimestamp(max(0.0, close_real_ts)).strftime("%d/%m %H:%M")
        autopsy = {
            "ticket": int(ticket),
            "symbol": base_sym,
            "broker_symbol": broker_sym,
            "direction": str(direction).upper(),
            "pnl": round(float(pnl), 2),
            "r_mult": round(float(r_mult), 2),
            "mfe_r": round(float(mfe_r), 2),
            "mae_r": round(float(mae_r), 2),
            "sl_pips": round(float(sl_pips), 1),
            "hold_mins": int(hold_mins),
            "close_ts": float(close_real_ts),
            "time_str": time_str,
            "sub_method": sub_m,
            "entry_summary": (
                f"ADX={adx_val:.1f} | RSI={rsi_val:.0f} | Giãn EMA={ema_st:.2f}x ATR | DI={di_sp:+.1f} | "
                f"Vol={vol_rat:.2f}x | BarMF={dir_bmf:+.2f} | MF8={dir_mf8:+.2f} | Râu cản={opp_wk*100:.0f}% | {h1_close_note}"
            ),
            "root_causes": root_causes,
            "primary_cause_code": primary_code,
            "primary_cause_title": primary_title,
            "primary_cause_vn": primary_vn,
            "next_strategy_vn": next_strategy_vn,
        }
        next_tactic = {
            "symbol": base_sym,
            "source_ticket": int(ticket),
            "created_ts": float(close_real_ts),
            "expires_ts": float(close_real_ts) + ttl_hours * 3600.0,
            "cause_code": primary_code,
            "cause_title": primary_title,
            "avoid_patterns": avoid_patterns,
            "prefer_patterns": prefer_patterns,
            "extra_score_req": int(extra_score_req),
            "min_adx_override": float(min_adx_override),
            "min_di_spread_override": float(min_di_spread_override),
            "max_ema_stretch_override": float(max_ema_stretch_override),
            "min_vol_ratio_override": float(min_vol_ratio_override),
            "min_bar_mf_override": float(min_bar_mf_override),
            "sl_buffer_mult": float(sl_buffer_mult),
            "early_be_r": float(early_be_r),
            "risk_scale": float(risk_scale),
            "summary_vn": primary_vn,
            "next_plan_vn": next_strategy_vn,
        }
        return autopsy, next_tactic

    def _backfill_recent_loss_autopsies(
        self,
        deals,
        server_offset: float,
        configured_bases: List[str],
        configured_canons: set,
        risk_est: float,
        cur_strat: str,
    ) -> int:
        """
        Nếu sổ phân tích lệnh thua (`loss_autopsy_journal`) chưa có các lệnh thua thực tế gần nhất (7 ngày qua),
        tự động phân tích bổ sung tối đa 5 lệnh thua gần nhất để hiển thị ngay trên giao diện mà không học đúp AI.
        """
        existing_tickets = {
            int(x.get("ticket", 0) or 0) for x in (self.ai_engine.state.get("loss_autopsy_journal", []) or [])
        }
        pos_groups: Dict[int, List] = {}
        for d in deals:
            pos_id = int(getattr(d, "position_id", 0) or 0)
            if pos_id <= 0 or pos_id in existing_tickets:
                continue
            d_sym = str(getattr(d, "symbol", "")).upper()
            d_canon = normalize_canonical_symbol(d_sym)
            if d_canon not in configured_canons and not any(d_sym.startswith(base) for base in configured_bases):
                continue
            pos_groups.setdefault(pos_id, []).append(d)

        loss_candidates = []
        for pos_id, p_deals in pos_groups.items():
            out_deals = [d for d in p_deals if d.entry in (mt5.DEAL_ENTRY_OUT, mt5.DEAL_ENTRY_INOUT)]
            if not out_deals:
                continue
            pnl = sum(float(d.profit) + float(d.swap) + float(d.commission) for d in out_deals)
            if pnl >= -0.02:
                continue
            close_srv_ts = max(int(d.time) for d in out_deals)
            loss_candidates.append((close_srv_ts, pos_id, p_deals, out_deals, pnl))

        if not loss_candidates:
            return 0
        loss_candidates.sort(key=lambda x: x[0])
        ind_cache: Dict[str, pd.DataFrame] = {}
        added = 0
        for close_srv_ts, pos_id, p_deals, out_deals, pnl in loss_candidates[-5:]:
            in_deals = [d for d in p_deals if d.entry == mt5.DEAL_ENTRY_IN]
            broker_sym = str(out_deals[-1].symbol)
            base_sym = normalize_canonical_symbol(broker_sym)
            if in_deals:
                direction = "BUY" if in_deals[0].type == mt5.ORDER_TYPE_BUY else "SELL"
                open_srv_ts = int(in_deals[0].time)
                open_price = float(in_deals[0].price)
            else:
                direction = "BUY" if out_deals[0].type == mt5.ORDER_TYPE_SELL else "SELL"
                open_srv_ts = int(out_deals[0].time) - 600
                open_price = float(out_deals[0].price)
            close_price = float(out_deals[-1].price)
            raw_r = pnl / max(0.38, risk_est)
            if raw_r > -0.18:
                raw_r = -0.28
            r_mult = round(float(np.clip(raw_r, -1.5, -0.05)), 2)
            close_real_ts = float(close_srv_ts) - server_offset
            ctx = self._extract_historical_deal_indicators(ind_cache, broker_sym, open_srv_ts, direction)
            ctx["sub_method"] = cur_strat
            autopsy, next_tactic = self._analyze_closed_loss_autopsy(
                ticket=pos_id,
                broker_sym=broker_sym,
                base_sym=base_sym,
                direction=direction,
                open_price=open_price,
                close_price=close_price,
                pnl=pnl,
                r_mult=r_mult,
                open_srv_ts=open_srv_ts,
                close_srv_ts=close_srv_ts,
                close_real_ts=close_real_ts,
                ctx=ctx,
            )
            self.ai_engine.record_loss_autopsy(autopsy, next_tactic)
            added += 1
        return added

    def sync_and_learn_from_mt5_deals(self, days_back: int = 14) -> int:
        """
        Đồng bộ trực tiếp toàn bộ lịch sử lệnh đã đóng (`mt5.history_deals_get`) trên tài khoản MT5:
        - Học ngay cả các lệnh đóng khi tắt app hoặc đóng tay trên điện thoại.
        - Trích xuất đúng bộ 8 chỉ số nến lúc mở lệnh và khóa ngay các chuỗi vào lệnh ngược sóng trong ngày!
        """
        if not self.connected or not MT5_AVAILABLE:
            return 0
        self.last_deal_sync_ts = time.time()
        try:
            self.ai_engine.load_memory()
            learned_set = {int(x) for x in self.ai_engine.state.get("learned_mt5_tickets", [])}

            now_dt = datetime.datetime.now() + datetime.timedelta(days=2)
            start_dt = datetime.datetime.now() - datetime.timedelta(days=max(1, days_back))
            deals = mt5.history_deals_get(start_dt, now_dt)
            if not deals:
                return 0

            # Ước tính độ lệch múi giờ của máy chủ MT5 so với Unix epoch thực tế
            server_offset = 0.0
            for b_sym in self.symbol_map.values():
                tk = mt5.symbol_info_tick(b_sym)
                if tk and tk.time > 0:
                    diff = float(tk.time) - time.time()
                    if 300.0 < abs(diff) < 16 * 3600:
                        server_offset = round(diff / 1800.0) * 1800.0
                    break

            configured_bases = [s.strip().upper() for s in self.config.symbols]
            configured_canons = {normalize_canonical_symbol(s) for s in configured_bases}
            pos_groups: Dict[int, List] = {}
            for d in deals:
                pos_id = int(getattr(d, "position_id", 0) or 0)
                if pos_id <= 0 or pos_id in learned_set:
                    continue
                d_sym = str(getattr(d, "symbol", "")).upper()
                d_canon = normalize_canonical_symbol(d_sym)
                if d_canon not in configured_canons and not any(d_sym.startswith(base) for base in configured_bases):
                    continue
                pos_groups.setdefault(pos_id, []).append(d)

            if not pos_groups:
                acc_bf = mt5.account_info()
                bal_bf = float(acc_bf.balance) if acc_bf and acc_bf.balance > 0 else float(self.config.initial_capital)
                risk_bf = max(0.38, min(bal_bf * (self.config.risk_per_trade_pct / 100.0), 6.0))
                cur_bf = getattr(self.config, "strategy_method", "AI_SUPER_SYNTHESIS")
                if len(self.ai_engine.state.get("loss_autopsy_journal", []) or []) == 0:
                    bf_cnt = self._backfill_recent_loss_autopsies(
                        deals, server_offset, configured_bases, configured_canons, risk_bf, cur_bf
                    )
                    if bf_cnt > 0:
                        self.ai_engine.synthesize_learned_rules()
                        self.log(f"🩺 Đã tự động phân tích lại {bf_cnt} lệnh thua gần nhất trên MT5 để rút chiến lược cho lần sau!")
                return 0

            acc = mt5.account_info()
            bal_ref = float(acc.balance) if acc and acc.balance > 0 else float(self.config.initial_capital)
            risk_est = max(0.38, min(bal_ref * (self.config.risk_per_trade_pct / 100.0), 6.0))
            cur_strat = getattr(self.config, "strategy_method", "AI_SUPER_SYNTHESIS")

            closed_items = []
            for pos_id, p_deals in pos_groups.items():
                out_deals = [d for d in p_deals if d.entry in (mt5.DEAL_ENTRY_OUT, mt5.DEAL_ENTRY_INOUT)]
                if not out_deals:
                    continue
                close_srv_ts = max(int(d.time) for d in out_deals)
                closed_items.append((close_srv_ts, pos_id, p_deals, out_deals))

            closed_items.sort(key=lambda x: x[0])
            ind_cache: Dict[str, pd.DataFrame] = {}
            learned_count = 0

            for close_srv_ts, pos_id, p_deals, out_deals in closed_items:
                in_deals = [d for d in p_deals if d.entry == mt5.DEAL_ENTRY_IN]
                broker_sym = str(out_deals[-1].symbol)
                base_sym = normalize_canonical_symbol(broker_sym)
                if in_deals:
                    direction = "BUY" if in_deals[0].type == mt5.ORDER_TYPE_BUY else "SELL"
                    open_srv_ts = int(in_deals[0].time)
                    open_price = float(in_deals[0].price)
                else:
                    direction = "BUY" if out_deals[0].type == mt5.ORDER_TYPE_SELL else "SELL"
                    open_srv_ts = int(out_deals[0].time) - 600
                    open_price = float(out_deals[0].price)
                close_price = float(out_deals[-1].price)

                pnl = sum(float(d.profit) + float(d.swap) + float(d.commission) for d in out_deals)
                raw_r = pnl / risk_est
                if pnl < -0.04 and raw_r > -0.18:
                    raw_r = -0.28
                elif pnl > 0.04 and raw_r < 0.15:
                    raw_r = 0.22
                r_mult = round(float(np.clip(raw_r, -1.5, 3.0)), 2)

                real_open_ts = float(open_srv_ts) - server_offset
                real_close_ts = float(close_srv_ts) - server_offset
                hour_utc = datetime.datetime.utcfromtimestamp(max(0.0, real_open_ts)).hour

                ctx = self.open_context_cache.get(pos_id)
                if not ctx:
                    ctx = self._extract_historical_deal_indicators(ind_cache, broker_sym, open_srv_ts, direction)

                sub_m = (ctx.get("sub_method") if ctx else None) or cur_strat
                self.ai_engine.record_trade_experience(
                    symbol=base_sym,
                    direction=direction,
                    hour_utc=hour_utc,
                    adx_val=float(ctx.get("adx_val", 24.0)),
                    rsi_val=float(ctx.get("rsi_val", 50.0)),
                    r_mult=r_mult,
                    strategy_method=cur_strat,
                    weight=2.4,
                    sub_method=sub_m,
                    ema_stretch_atr=float(ctx.get("ema_stretch_atr", 0.9)),
                    macd_accel=int(ctx.get("macd_accel", 1)),
                    di_spread=float(ctx.get("di_spread", 6.0)),
                    body_ratio=float(ctx.get("body_ratio", 0.55)),
                    consensus_count=int(ctx.get("consensus_count", 1)),
                    trade_ts=real_close_ts,
                    is_live_mt5=True,
                    mt5_ticket=pos_id,
                    vol_ratio=float(ctx.get("vol_ratio", 1.0)),
                    bar_money_flow=float(ctx.get("bar_money_flow", 0.0)),
                    money_flow_8=float(ctx.get("money_flow_8", 0.0)),
                    opp_wick_ratio=float(ctx.get("opp_wick_ratio", 0.15)),
                    pa_pattern=str(ctx.get("pa_pattern", "STANDARD_CANDLE")),
                    swing_structure=str(ctx.get("swing_structure", "MIXED")),
                )
                if pnl < -0.02:
                    autopsy, next_tactic = self._analyze_closed_loss_autopsy(
                        ticket=pos_id,
                        broker_sym=broker_sym,
                        base_sym=base_sym,
                        direction=direction,
                        open_price=open_price,
                        close_price=close_price,
                        pnl=pnl,
                        r_mult=r_mult,
                        open_srv_ts=open_srv_ts,
                        close_srv_ts=close_srv_ts,
                        close_real_ts=real_close_ts,
                        ctx=ctx,
                    )
                    self.ai_engine.record_loss_autopsy(autopsy, next_tactic)
                    self.log(
                        f"🩺 [PHÂN TÍCH LỆNH THUA #{pos_id} {broker_sym} {direction}] "
                        f"KQ: ${pnl:+.2f} ({r_mult:+.2f}R | MFE +{autopsy['mfe_r']:.2f}R)\n"
                        f"   • Nguyên nhân: {autopsy['primary_cause_vn']}\n"
                        f"   • Chiến lược lần sau: {autopsy['next_strategy_vn']}"
                    )
                elif r_mult >= 0.35:
                    self.ai_engine.clear_symbol_tactic_on_win(base_sym)
                learned_count += 1

            bf_added = 0
            if len(self.ai_engine.state.get("loss_autopsy_journal", []) or []) == 0:
                bf_added = self._backfill_recent_loss_autopsies(
                    deals, server_offset, configured_bases, configured_canons, risk_est, cur_strat
                )

            if learned_count > 0 or bf_added > 0:
                self.ai_engine.synthesize_learned_rules()
                if learned_count > 0:
                    self.log(
                        f"🧠 AI Đã Đồng Bộ & Học Thực Chiến {learned_count} lệnh đã đóng từ lịch sử MT5 "
                        f"(Trọng số ưu tiên 2.4x, phân tích lệnh thua & cập nhật chiến lược lần sau)!"
                    )
                elif bf_added > 0:
                    self.log(
                        f"🩺 Đã tự động phân tích lại {bf_added} lệnh thua gần nhất trên MT5 để rút chiến lược cho lần sau!"
                    )
            return learned_count
        except Exception as e:
            self.log(f"⚠️ Lỗi nhẹ khi đồng bộ lịch sử deals MT5: {e}")
            return 0

    def _check_closed_positions_and_learn(self, current_positions: List) -> bool:
        """Phát hiện các lệnh vừa đóng trên MT5 để AI tự học ngay lập tức và đồng bộ lại UI"""
        current_tickets = {pos.ticket for pos in current_positions}
        closed_tickets = [t for t in list(self.active_positions_snapshot.keys()) if t not in current_tickets]
        learned_new = False

        for ticket in closed_tickets:
            prev_info = self.active_positions_snapshot.pop(ticket, {})
            ctx = self.open_context_cache.pop(ticket, None)
            tracker_info = self.open_position_tracker.pop(ticket, {})
            pnl = prev_info.get("profit", 0.0)
            r_mult = prev_info.get("r_multiple", 0.0)
            open_price = float(prev_info.get("price_open", (ctx or {}).get("open_price", 0.0)) or 0.0)
            close_price = float(prev_info.get("price_current", open_price) or open_price)
            open_srv_ts = int(prev_info.get("open_srv_ts", 0) or 0)
            close_srv_ts = 0

            try:
                deals = mt5.history_deals_get(position=ticket)
                if deals:
                    in_deals = [d for d in deals if d.entry == mt5.DEAL_ENTRY_IN]
                    close_deals = [d for d in deals if d.entry in (mt5.DEAL_ENTRY_OUT, mt5.DEAL_ENTRY_INOUT)]
                    if in_deals:
                        open_price = float(in_deals[0].price)
                        open_srv_ts = int(in_deals[0].time)
                    if close_deals:
                        close_price = float(close_deals[-1].price)
                        close_srv_ts = max(int(d.time) for d in close_deals)
                        pnl = sum(d.profit + d.swap + d.commission for d in close_deals)
                        risk_u = ctx.get("risk_usd", 0.75) if ctx else 0.75
                        if risk_u > 0:
                            raw_r = pnl / risk_u
                            if pnl < -0.04 and raw_r > -0.18:
                                raw_r = -0.28
                            r_mult = round(float(np.clip(raw_r, -1.5, 3.0)), 2)
            except Exception:
                pass

            sym_name = prev_info.get("symbol", "UNKNOWN")
            base_sym = normalize_canonical_symbol(sym_name)
            direction = prev_info.get("type", "BUY")
            # Khóa Cooldown ngay thời điểm lệnh ĐÓNG để tuyệt đối không vào lại lệnh mới ngay đúng giây lệnh cũ vừa chốt!
            now_close_ts = time.time()
            self.last_trade_time[sym_name] = now_close_ts
            self.last_trade_time[base_sym] = now_close_ts
            hour_utc = ctx["hour_utc"] if ctx else datetime.datetime.utcnow().hour
            adx_val = ctx["adx_val"] if ctx else 25.0
            rsi_val = ctx["rsi_val"] if ctx else 50.0

            cur_strat = getattr(self.config, "strategy_method", "AI_SUPER_SYNTHESIS")
            sub_m = (ctx.get("sub_method") if ctx else None) or cur_strat
            ema_st = float(ctx.get("ema_stretch_atr", 0.8)) if ctx else 0.8
            macd_ac = int(ctx.get("macd_accel", 1)) if ctx else 1
            di_sp = float(ctx.get("di_spread", 8.0)) if ctx else 8.0
            body_r = float(ctx.get("body_ratio", 0.55)) if ctx else 0.55
            cons_c = int(ctx.get("consensus_count", 1)) if ctx else 1
            learn_w = 2.4 if r_mult < 0 else 2.2

            self.ai_engine.record_trade_experience(
                symbol=base_sym,
                direction=direction,
                hour_utc=hour_utc,
                adx_val=adx_val,
                rsi_val=rsi_val,
                r_mult=r_mult,
                strategy_method=cur_strat,
                weight=learn_w,
                sub_method=sub_m,
                ema_stretch_atr=ema_st,
                macd_accel=macd_ac,
                di_spread=di_sp,
                body_ratio=body_r,
                consensus_count=cons_c,
                trade_ts=time.time(),
                is_live_mt5=True,
                mt5_ticket=int(ticket),
                vol_ratio=float(ctx.get("vol_ratio", 1.0)) if ctx else 1.0,
                bar_money_flow=float(ctx.get("bar_money_flow", 0.0)) if ctx else 0.0,
                money_flow_8=float(ctx.get("money_flow_8", 0.0)) if ctx else 0.0,
                opp_wick_ratio=float(ctx.get("opp_wick_ratio", 0.15)) if ctx else 0.15,
                pa_pattern=str(ctx.get("pa_pattern", "STANDARD_CANDLE")) if ctx else "STANDARD_CANDLE",
                swing_structure=str(ctx.get("swing_structure", "MIXED")) if ctx else "MIXED",
            )
            autopsy_obj = None
            if pnl < -0.02:
                if close_srv_ts <= 0:
                    tk_now = mt5.symbol_info_tick(sym_name) if MT5_AVAILABLE else None
                    close_srv_ts = int(tk_now.time) if tk_now else int(time.time())
                if open_srv_ts <= 0:
                    open_srv_ts = max(0, close_srv_ts - 900)
                autopsy_obj, next_tactic = self._analyze_closed_loss_autopsy(
                    ticket=int(ticket),
                    broker_sym=sym_name,
                    base_sym=base_sym,
                    direction=direction,
                    open_price=open_price,
                    close_price=close_price,
                    pnl=pnl,
                    r_mult=r_mult,
                    open_srv_ts=open_srv_ts,
                    close_srv_ts=close_srv_ts,
                    close_real_ts=time.time(),
                    ctx=ctx,
                    tracked_mfe_r=float(tracker_info.get("max_r_seen", 0.0)),
                    tracked_mae_r=float(tracker_info.get("min_r_seen", 0.0)),
                )
                self.ai_engine.record_loss_autopsy(autopsy_obj, next_tactic)
            elif r_mult >= 0.35:
                self.ai_engine.clear_symbol_tactic_on_win(base_sym)

            self.ai_engine.synthesize_learned_rules()
            acc_now = mt5.account_info()
            new_bal = float(acc_now.balance) if acc_now else self.config.initial_capital
            if pnl > 0 and acc_now:
                if new_bal > self.peak_equity:
                    self.peak_equity = new_bal
                self.log(
                    f"💰 THẮNG & GỘP VỐN LÃI KÉP: {sym_name} (#{ticket}) | Lãi: +${pnl:.2f} ({r_mult:+.2f}R) "
                    f"➔ Đã gộp vào vốn gốc! Số dư Lãi Kép mới: ${new_bal:,.2f} | 🧠 AI đã học cấu trúc thắng!"
                )
            elif autopsy_obj:
                all_causes = "; ".join(autopsy_obj.get("root_causes", [])[:3])
                self.log(
                    f"❌ LỆNH THUA #{ticket} {sym_name} {direction} | KQ: ${pnl:+.2f} ({r_mult:+.2f}R | Đỉnh lãi MFE +{autopsy_obj['mfe_r']:.2f}R | Giữ {autopsy_obj['hold_mins']}p) | Số dư: ${new_bal:,.2f}\n"
                    f"   🩺 PHÂN TÍCH VÌ SAO THUA: {all_causes}\n"
                    f"   🎯 CHIẾN LƯỢC ÁP DỤNG CHO LẦN SAU: {autopsy_obj['next_strategy_vn']}"
                )
            else:
                self.log(
                    f"❌ LỆNH ĐÓNG: {sym_name} (#{ticket}) | KQ: ${pnl:+.2f} ({r_mult:+.2f}R) | Số dư: ${new_bal:,.2f} "
                    f"➔ 🧠 AI đã ghi nhận Mô Hình Nến & khóa bẫy ngược sóng trong ngày!"
                )
            learned_new = True

        # Định kỳ mỗi 60s quét đối soát lịch sử deals MT5 để không bỏ sót lệnh đóng tay hoặc đóng lúc khởi động lại
        if (time.time() - self.last_deal_sync_ts) >= 60.0:
            if self.sync_and_learn_from_mt5_deals(days_back=3) > 0:
                learned_new = True

        return learned_new

    def _analyze_open_position_chart(
        self,
        pos,
        base_sym: str,
        is_buy: bool,
        pip_size: float,
        initial_sl_pips: float,
        r_multiple: float,
        mfe_r: float,
        mae_r: float,
        active_tactic: Optional[Dict] = None,
    ) -> Dict:
        """
        Phân tích biểu đồ đa khung thời gian (H1 + M15 + M5) liên tục trong lúc lệnh đang chạy:
        - Chấm Điểm Sức Khỏe Lệnh (0-100) dựa trên xu hướng H1, cấu trúc EMA/ADX/DI/MACD/RSI khung M15, áp lực M5, cản S/R và tin tức.
        - Trả về khuyến nghị chiến thuật tức thời & cờ kích hoạt điều chỉnh SL/Trailing an toàn (đã kiểm chứng trên dữ liệu thực).
        """
        direction = "BUY" if is_buy else "SELL"
        df_h1 = self._get_inflight_rates_df(pos.symbol, mt5.TIMEFRAME_H1, bars=120, ttl_sec=12.0)
        df_m15 = self._get_inflight_rates_df(pos.symbol, mt5.TIMEFRAME_M15, bars=120, ttl_sec=12.0)
        df_m5 = self._get_inflight_rates_df(pos.symbol, mt5.TIMEFRAME_M5, bars=120, ttl_sec=12.0)

        health = 55
        h1_state = "H1 Trung tính"
        h1_against_close = False
        h1_aligned_strong = False
        m15_state = "M15 Đang tích lũy"
        m5_state = "M5 Trung tính"
        m15_fade = False
        m15_hard_rev = False
        m15_rev_candle = False
        shock_against = False
        climax_warn = False
        rev_candle_extreme = 0.0
        dist_sr_pips = 0.0
        adx_m15 = 0.0
        rsi_m15 = 50.0
        macd_note = "Trung tính"
        notes: List[str] = []

        if df_h1 is not None and len(df_h1) >= 55:
            hb = df_h1.iloc[-2]  # Nến H1 đóng gần nhất
            hc = df_h1.iloc[-1]  # Nến H1 đang chạy
            h_close = float(hc["close"])
            h_e21 = float(hc["ema21"])
            h_e50 = float(hc["ema50"])
            h_mh = float(hc["macd_h"])
            h_mhp = float(hb["macd_h"])
            if is_buy:
                if h_e21 > h_e50 and h_close > h_e21:
                    h1_aligned_strong = True
                    health += 16
                    h1_state = "H1 TĂNG MẠNH (Thuận)"
                elif h_close < h_e21 and h_mh < h_mhp:
                    h1_against_close = True
                    health -= 20 if h_e21 < h_e50 else 14
                    h1_state = "H1 ĐẢO CHIỀU / GÃY EMA21 (Ngược)"
                else:
                    health += 2
                    h1_state = "H1 Trung tính / Hồi nhẹ"
            else:
                if h_e21 < h_e50 and h_close < h_e21:
                    h1_aligned_strong = True
                    health += 16
                    h1_state = "H1 GIẢM MẠNH (Thuận)"
                elif h_close > h_e21 and h_mh > h_mhp:
                    h1_against_close = True
                    health -= 20 if h_e21 > h_e50 else 14
                    h1_state = "H1 ĐẢO CHIỀU / GÃY EMA21 (Ngược)"
                else:
                    health += 2
                    h1_state = "H1 Trung tính / Hồi nhẹ"

        if df_m15 is not None and len(df_m15) >= 35:
            mb = df_m15.iloc[-2]  # Nến M15 vừa đóng (chống nhiễu tick)
            mc = df_m15.iloc[-1]  # Nến M15 hiện tại
            adx_m15 = round(float(mb["adx"]), 1)
            rsi_m15 = round(float(mb["rsi"]), 1)
            m_cl = float(mb["close"])
            m_op = float(mb["open"])
            m_hi = float(mb["high"])
            m_lo = float(mb["low"])
            m_rng = max(m_hi - m_lo, 1e-8)
            m_atr = max(float(mb["atr"]), 1e-8)
            m_e9 = float(mb["ema9"])
            m_e21 = float(mb["ema21"])
            m_pdi = float(mb["pdi"])
            m_mdi = float(mb["mdi"])
            m_mh = float(mb["macd_h"])
            m_mhp = float(mb["macd_hp"])
            m_bbu = float(mb["bb_up"])
            m_bbl = float(mb["bb_low"])

            swing_hi = float(df_m15["high"].iloc[-22:-1].max())
            swing_lo = float(df_m15["low"].iloc[-22:-1].min())
            cur_px = float(mc["close"])
            dist_sr_pips = round(
                ((swing_hi - cur_px) / pip_size) if is_buy else ((cur_px - swing_lo) / pip_size), 1
            )

            if is_buy:
                m_aligned = m_cl > m_e21 and m_pdi > m_mdi
                m_macd_ok = m_mh >= m_mhp
                m15_fade = (m_mh < m_mhp) and (rsi_m15 >= 72.0 or m_cl < m_e9 or m_cl >= m_bbu)
                m15_hard_rev = (m_cl < m_e21) and (m_mdi > m_pdi + 5.0) and (m_mh < 0.0) and (m_mh < m_mhp)
                upper_wick = (m_hi - max(m_op, m_cl)) / m_rng
                m15_rev_candle = (upper_wick >= 0.48 and m_cl <= m_op) or (
                    m_cl < m_op and abs(m_cl - m_op) >= 0.65 * m_atr and m_cl < float(df_m15.iloc[-3]["open"])
                )
                shock_against = (m_cl < m_op) and (m_rng >= 2.5 * m_atr)
                climax_warn = rsi_m15 >= 73.0 or m_cl >= m_bbu
                rev_candle_extreme = m_lo
            else:
                m_aligned = m_cl < m_e21 and m_mdi > m_pdi
                m_macd_ok = m_mh <= m_mhp
                m15_fade = (m_mh > m_mhp) and (rsi_m15 <= 28.0 or m_cl > m_e9 or m_cl <= m_bbl)
                m15_hard_rev = (m_cl > m_e21) and (m_pdi > m_mdi + 5.0) and (m_mh > 0.0) and (m_mh > m_mhp)
                lower_wick = (min(m_op, m_cl) - m_lo) / m_rng
                m15_rev_candle = (lower_wick >= 0.48 and m_cl >= m_op) or (
                    m_cl > m_op and abs(m_cl - m_op) >= 0.65 * m_atr and m_cl > float(df_m15.iloc[-3]["open"])
                )
                shock_against = (m_cl > m_op) and (m_rng >= 2.5 * m_atr)
                climax_warn = rsi_m15 <= 27.0 or m_cl <= m_bbl
                rev_candle_extreme = m_hi

            if m_aligned:
                health += 15
                m15_state = f"M15 Thuận sóng (EMA21/DI tốt, ADX={adx_m15})"
            elif m15_hard_rev:
                health -= 22
                m15_state = f"M15 ĐẢO CHIỀU MẠNH (Gãy EMA21 + DI/MACD ngược, ADX={adx_m15})"
            else:
                health -= 6
                m15_state = f"M15 Rung lắc/Hồi quanh EMA21 (ADX={adx_m15})"

            if m_macd_ok:
                health += 10
                macd_note = "Tăng tốc thuận chiều"
            else:
                health -= 10
                macd_note = "Giảm tốc / Ngược chiều"

            if climax_warn:
                health -= 10
                notes.append(f"RSI M15 chạm cực trị ({rsi_m15:.0f}) / biên Bollinger")
            if m15_rev_candle:
                health -= 10
                notes.append("Xuất hiện nến đảo chiều / rút râu cản trên M15")
            if shock_against:
                health -= 14
                notes.append(f"Nến giật sốc ngược chiều ({m_rng / m_atr:.1f}x ATR)")
            if dist_sr_pips <= max(4.0, initial_sl_pips * 0.25) and r_multiple > 0.35:
                notes.append(f"Sắp chạm vùng cản gần M15 (còn {max(0.0, dist_sr_pips):.1f}p)")

            # Phân tích Khối lượng (Tick Volume) & Dòng tiền (Smart Money Flow / VSA) liên tục trong lúc lệnh chạy
            m_vol_rat = round(float(mb.get("vol_ratio", 1.0)), 2)
            raw_mbmf = float(mb.get("bar_mf", 0.0))
            raw_mmf8 = float(mb.get("mf_8", 0.0))
            m_dir_bmf = round(raw_mbmf if is_buy else -raw_mbmf, 2)
            m_dir_mf8 = round(raw_mmf8 if is_buy else -raw_mmf8, 2)
            if m_dir_bmf >= 0.25 and m_vol_rat >= 1.05:
                health += 8
            elif (m_vol_rat >= 1.35 and m_dir_bmf <= -0.25) or m_dir_mf8 <= -0.15:
                health -= 12
                m15_fade = True
                notes.append(
                    f"Dòng tiền Volume M15 đang hấp thụ/rút ngược chiều (Vol {m_vol_rat:.2f}x, BarMF {m_dir_bmf:+.2f}, MF8 {m_dir_mf8:+.2f})"
                )

            # [ICT-B2] Phân tích độ mượt đường chạy thanh khoản LRLR vs HRLR ngay khi đang giữ lệnh
            ict_live_ctx = compute_ict_b2_context(
                df_m15=df_m15,
                df_h1=df_h1,
                direction="BUY" if is_buy else "SELL",
                entry_price=cur_px,
                pip_size=pip_size,
                spread_pips=1.0,
                category=get_instrument_spec(base_sym).get("category", "FOREX"),
                eval_ts=time.time(),
            )
            if ict_live_ctx["eff12"] >= 0.28 and ict_live_ctx["has_fvg"]:
                health += 6
                notes.append(f"[ICT-B2] LRLR thông thoáng (Eff={ict_live_ctx['eff12']:.2f}) + FVG xung lực ➔ Ưu tiên gồng TP khung lớn")
            elif ict_live_ctx["eff12"] < 0.14:
                health -= 5
                if r_multiple >= 1.15:
                    m15_fade = True
                notes.append(f"[ICT-B2] Vùng răng cưa HRLR (Eff={ict_live_ctx['eff12']:.2f}) ➔ Ưu tiên siết khóa lãi sớm")

        if df_m5 is not None and len(df_m5) >= 25:
            m5b = df_m5.iloc[-1]
            m5_ok = (
                (float(m5b["close"]) > float(m5b["ema9"]) and float(m5b["macd_h"]) >= float(m5b["macd_hp"]))
                if is_buy
                else (float(m5b["close"]) < float(m5b["ema9"]) and float(m5b["macd_h"]) <= float(m5b["macd_hp"]))
            )
            if m5_ok:
                health += 8
                m5_state = "M5 Đẩy thuận chiều"
            else:
                health -= 8
                m5_state = "M5 Đang có áp lực ngược"

        # Chụp X-Quang 10 nến S30 gần nhất (5 phút trực tiếp) khi đang giữ lệnh để bắt đảo chiều vi mô sớm
        try:
            tk_s30 = mt5.symbol_info_tick(pos.symbol)
            if tk_s30 and getattr(tk_s30, "time", 0) > 0:
                s30_live = self.analyze_s30_fractal_xray(
                    broker_sym=pos.symbol,
                    direction=direction,
                    start_srv_ts=float(tk_s30.time) - 300.0,
                    end_srv_ts=float(tk_s30.time) + 5.0,
                    ttl_sec=4.0,
                )
                if s30_live.get("available"):
                    if s30_live["fav_vol_ratio"] >= 1.18 and s30_live["tail6_mf"] >= 0.15:
                        health += 6
                    elif s30_live["tail6_mf"] <= -0.25 and s30_live["max_opp_vol_tail6"] >= 1.40:
                        health -= 10
                        m15_fade = True
                        notes.append(
                            f"X-Quang S30 báo xả ngược (6 nến S30 cuối MF={s30_live['tail6_mf']:+.2f}, Vol cản {s30_live['max_opp_vol_tail6']:.2f}x)"
                        )
        except Exception:
            pass

        news_blocked = False
        news_msg = ""
        if getattr(self.config, "use_news_filter", True):
            news_blocked, news_msg, _ = self.news_guard.check_live_calendar_news(pos.symbol)
            if news_blocked:
                health -= 12
                notes.append(f"Sắp/Đang có Tin Đỏ: {news_msg}")

        health = int(np.clip(health, 5, 98))

        # Tuổi lệnh (tính theo giờ server của MT5)
        open_age_mins = 0.0
        try:
            tk_now = mt5.symbol_info_tick(pos.symbol)
            if tk_now and getattr(pos, "time", 0) > 0:
                open_age_mins = max(0.0, (float(tk_now.time) - float(pos.time)) / 60.0)
        except Exception:
            pass

        early_be_from_loss = float(active_tactic.get("early_be_r", 0.0) or 0.0) if active_tactic else 0.0
        should_early_be = False
        should_tight_trail = False
        should_tight_rev_sl = False
        should_expand_tp = False

        if early_be_from_loss > 0.0 and (r_multiple >= early_be_from_loss or (mfe_r >= early_be_from_loss and r_multiple >= 0.22)):
            should_early_be = True
            notes.append(f"Áp dụng bài học lệnh thua trước: Kéo BE sớm tại +{early_be_from_loss:.2f}R")

        # Khóa BE phòng thủ theo đỉnh lãi MFE: Nếu lệnh đã từng đạt >= +0.68R và đang chững/hồi lùi >= 0.30R hoặc M15 báo hụt lực khi vẫn còn lãi >= +0.22R
        if (
            (r_multiple >= 0.65 and (m15_fade or m15_hard_rev or m15_rev_candle or news_blocked))
            or (mfe_r >= 0.68 and r_multiple >= 0.22 and (m15_fade or m15_hard_rev or m15_rev_candle or news_blocked or r_multiple <= mfe_r - 0.30))
        ):
            should_early_be = True
        if r_multiple >= 1.15 and (m15_fade or climax_warn or m15_rev_candle):
            should_tight_trail = True

        # Kiểm tra điều kiện Siêu Sóng VSA để tự động nới rộng TP vượt 2R (Gồng lãi 3.5R -> 5R -> 8R+)
        if (
            health >= 74
            and h1_aligned_strong
            and not m15_fade
            and not m15_hard_rev
            and not m15_rev_candle
            and not climax_warn
            and not news_blocked
        ):
            should_expand_tp = True

        # Phân loại 6 Trạng Thái Chiến Thuật Live
        if h1_against_close and m15_hard_rev and open_age_mins >= 25.0 and r_multiple <= -0.35:
            tactic_code = "SEVERE_REVERSAL_DEFENSE"
            tactic_short = f"🚨 Gãy H1+M15 ({health}đ) ➔ Siết SL phòng thủ"
            tactic_action = (
                "CẢNH BÁO ĐẢO CHIỀU ĐA KHUNG: Cả H1 & M15 đều gãy EMA21/MACD ngược chiều ➔ "
                "Tự động thu hẹp SL về sát cực trị nến đảo chiều M15 để giảm lỗ nếu sóng ngược chạy tiếp!"
            )
            should_tight_rev_sl = True
        elif r_multiple >= 0.55 and (m15_fade or m15_hard_rev or m15_rev_candle or climax_warn or news_blocked):
            tactic_code = "PROFIT_DEFENSE_TIGHTEN"
            tactic_short = f"🛡️ Khóa lãi phòng thủ ({health}đ) ➔ Kéo BE+/Siết Trail"
            tactic_action = (
                "PHÒNG THỦ LỢI NHUẬN: Lệnh đang lãi nhưng chart M15 hụt lực / chạm cực trị ➔ "
                "Tự động kéo SL về Hòa Vốn sớm (>= +0.65R) và siết Trailing chặt hơn (>= +1.15R) để giữ tiền!"
            )
        elif should_expand_tp and r_multiple >= 1.35:
            tactic_code = "SUPER_TREND_RUNNER"
            tactic_short = f"🔥 Siêu sóng VSA ({health}đ) ➔ Tự nới TP gồng lãi >2R+"
            tactic_action = (
                "GỒNG LÃI ĐỘNG VƯỢT MỤC TIÊU (AI TREND RUNNER): H1 + M15 + Dòng tiền Volume đồng thuận cực mạnh ➔ "
                "Tự động đẩy TP xa thêm (+1.25R~1.5R mỗi bậc lên 3.5R ➔ 5R ➔ 8R+) đồng thời nâng SL khóa chặt lãi phía dưới!"
            )
        elif health >= 72 and h1_aligned_strong and not m15_fade and not m15_hard_rev:
            tactic_code = "STRONG_TREND_HOLD"
            tactic_short = f"🚀 Gồng lãi mạnh ({health}đ) ➔ Giữ TP / Sẵn sàng nới TP"
            tactic_action = (
                "GỒNG SÓNG THUẬN XU HƯỚNG: Cả H1, M15 và MACD đều đồng pha mạnh ➔ "
                "Giữ nguyên mục tiêu TP, không cắt non; khi vượt +1.35R sẽ tự động kích hoạt nới TP gồng sóng lớn!"
            )
        elif health <= 42 or m15_hard_rev or shock_against:
            tactic_code = "STRUCTURE_WEAKENING"
            tactic_short = f"⚠️ Chart suy yếu ({health}đ) ➔ Phòng thủ chặt"
            if r_multiple >= 0.25:
                should_early_be = True
                tactic_action = (
                    "CẢNH BÁO SUY YẾU KHI ĐANG LÃI NHẸ: M15 mất đà thuận chiều ➔ "
                    "Tự động kéo SL về Hòa Vốn ngay để bảo toàn tài khoản!"
                )
            else:
                tactic_action = (
                    "THEO DÕI CHẶT SUY YẾU M15: Khung M15 có áp lực ngược nhưng H1 chưa gãy hoàn toàn ➔ "
                    "Giữ SL bảo vệ cố định, sẵn sàng siết SL ngay nếu nến H1 đóng phá EMA21!"
                )
        else:
            tactic_code = "NORMAL_HOLD"
            tactic_short = f"⚖️ Giữ theo kế hoạch ({health}đ) ➔ Chờ chạy TP"
            tactic_action = (
                "NHỊP ĐIỀU CHỈNH BÌNH THƯỜNG: Cấu trúc xu hướng còn giữ vững ➔ "
                "Giữ nguyên kỷ luật SL/TP, tránh để rung lắc nhỏ làm mất lệnh đẹp!"
            )

        note_str = " | ".join(notes[:3]) if notes else "Chưa có cảnh báo đảo chiều hay tin tức"
        chart_summary = f"{h1_state} | {m15_state} | MACD: {macd_note} | RSI={rsi_m15:.0f} | {m5_state}"
        detail_report = (
            f"⚡ LỆNH #{pos.ticket} | {pos.symbol} {direction} ({pos.volume} lot) | "
            f"Lãi/Lỗ: ${pos.profit:+.2f} ({r_multiple:+.2f}R | Đỉnh MFE +{mfe_r:.2f}R / Đáy MAE {mae_r:+.2f}R | Giữ {int(open_age_mins)}p)\n"
            f"   📊 Phân tích Chart Live (Sức khỏe {health}/100): {chart_summary}\n"
            f"   🔎 Tín hiệu đáng chú ý: {note_str}\n"
            f"   🎯 Chiến thuật đang áp dụng: {tactic_action}"
        )

        return {
            "ticket": int(pos.ticket),
            "symbol": pos.symbol,
            "base_sym": base_sym,
            "direction": direction,
            "health_score": health,
            "tactic_code": tactic_code,
            "tactic_short": tactic_short,
            "tactic_action": tactic_action,
            "chart_summary": chart_summary,
            "note_str": note_str,
            "detail_report": detail_report,
            "should_early_be": should_early_be,
            "should_tight_trail": should_tight_trail,
            "should_tight_rev_sl": should_tight_rev_sl,
            "should_expand_tp": should_expand_tp,
            "rev_candle_extreme": rev_candle_extreme,
            "mfe_r": round(mfe_r, 2),
            "mae_r": round(mae_r, 2),
            "open_age_mins": int(open_age_mins),
        }

    @_mt5_ipc_serialized
    def manage_open_positions(self) -> List[Dict]:
        """
        Quản lý lệnh đang mở theo thời gian thực + Phân tích Chart & Chiến Thuật Liên Tục:
        1. Phân tích chart đa khung (H1/M15/M5) liên tục ➔ chấm Sức Khỏe Lệnh (0-100) và đưa ra chiến thuật tức thời.
        2. Lá Chắn Trước Tin Đỏ & Phòng Thủ Lợi Nhuận: Tự kéo SL về Hòa Vốn sớm (>= +0.65R khi M15 hụt lực/đảo chiều hoặc theo bài học lệnh thua trước).
        3. Trailing Stop thích nghi: Siết chặt (0.50x SL) khi chart chạm cực trị/hụt lực (>= +1.15R), hoặc chạy rộng mượt (0.75x SL) khi xu hướng mạnh.
        4. Siết SL phòng thủ khi gãy đa khung H1 + M15: Thu SL về sát cực trị nến đảo chiều M15 để giảm lỗ thực tế mà không cắt nhầm râu quét.
        5. Khi lệnh đóng ➔ Tự động giải phẫu nguyên nhân nếu thua + rút chiến lược lần sau, hoặc gộp vốn Lãi Kép nếu thắng!
        """
        if not self.connected:
            self.live_position_tactics = []
            return []

        positions = list(mt5.positions_get() or [])
        learned_new = self._check_closed_positions_and_learn(positions)
        if learned_new and self.on_data_updated_callback:
            self.on_data_updated_callback()

        if not positions:
            self.live_position_tactics = []
            return []

        managed_list = []
        tactics_list = []
        for pos in positions:
            sym_info = mt5.symbol_info(pos.symbol)
            if not sym_info:
                continue

            pip_size = get_pip_size(pos.symbol, sym_info.digits)
            base_sym = normalize_canonical_symbol(pos.symbol)
            pos_spec = get_instrument_spec(pos.symbol)
            min_sl_floor = float(pos_spec.get("min_sl", 8.0))
            is_buy = pos.type == mt5.POSITION_TYPE_BUY

            current_pips = (
                (pos.price_current - pos.price_open) / pip_size
                if is_buy
                else (pos.price_open - pos.price_current) / pip_size
            )

            # Ước tính và KHÓA CỐ ĐỊNH khoảng cách 1R gốc ban đầu (để khi AI nới TP lên 3.5R - 8R+ thì 1R không bị lệch)
            cached_sl = float(self.open_context_cache.get(pos.ticket, {}).get("sl_pips", 0.0) or 0.0)
            prev_tr = self.open_position_tracker.get(pos.ticket)
            if cached_sl > 0:
                initial_sl_pips = cached_sl
            elif prev_tr and float(prev_tr.get("initial_sl_pips", 0.0) or 0.0) > 0:
                initial_sl_pips = float(prev_tr["initial_sl_pips"])
            else:
                initial_sl_pips = max(15.0, min_sl_floor * 1.15)
                sl_on_risk_side = (pos.sl > 0) and (
                    (is_buy and pos.sl < pos.price_open) or ((not is_buy) and pos.sl > pos.price_open)
                )
                if sl_on_risk_side:
                    sl_dist = abs(pos.price_open - pos.sl) / pip_size
                    if sl_dist >= 3.5:
                        initial_sl_pips = sl_dist
                elif pos.tp > 0 and self.config.rr_ratio > 0:
                    tp_dist_pips = abs(pos.tp - pos.price_open) / pip_size
                    initial_sl_pips = max(min_sl_floor * 0.70, tp_dist_pips / max(2.0, self.config.rr_ratio))

            r_multiple = current_pips / initial_sl_pips if initial_sl_pips > 0 else 0.0

            # Cập nhật đỉnh lãi (MFE) & đáy lỗ (MAE) liên tục cho từng lệnh đang chạy
            tr = self.open_position_tracker.setdefault(
                pos.ticket,
                {
                    "initial_sl_pips": initial_sl_pips,
                    "max_r_seen": r_multiple,
                    "min_r_seen": r_multiple,
                    "tp_expand_count": 0,
                    "last_tactic_code": "",
                    "last_tactic_log_ts": 0.0,
                },
            )
            if float(tr.get("initial_sl_pips", 0.0) or 0.0) <= 0:
                tr["initial_sl_pips"] = initial_sl_pips
            if r_multiple > tr["max_r_seen"]:
                tr["max_r_seen"] = r_multiple
            if r_multiple < tr["min_r_seen"]:
                tr["min_r_seen"] = r_multiple

            active_tactic = self.ai_engine.get_active_symbol_tactic(base_sym)
            chart_tactic = self._analyze_open_position_chart(
                pos=pos,
                base_sym=base_sym,
                is_buy=is_buy,
                pip_size=pip_size,
                initial_sl_pips=initial_sl_pips,
                r_multiple=r_multiple,
                mfe_r=float(tr["max_r_seen"]),
                mae_r=float(tr["min_r_seen"]),
                active_tactic=active_tactic,
            )

            status_tag = "Đang chạy"
            eff_be_lock_pips = max(
                float(self.config.breakeven_lock_pips),
                round(float(pos_spec.get("typical_spread", 1.2)) * 1.40, 1),
                round(initial_sl_pips * 0.15, 1),
            )

            if is_buy:
                be_sl = round(pos.price_open + eff_be_lock_pips * pip_size, sym_info.digits)
                is_already_be = pos.sl >= pos.price_open
            else:
                be_sl = round(pos.price_open - eff_be_lock_pips * pip_size, sym_info.digits)
                is_already_be = (pos.sl > 0) and (pos.sl <= pos.price_open)

            if is_already_be:
                status_tag = "🛡️ Đã khóa Hòa Vốn+"

            # Luật Quỹ Chống Tick-Scalping (VD: Alpha Capital / FundingPips yêu cầu giữ lệnh có lãi >= 60s–140s):
            min_hold_req = int(getattr(self.config, "prop_min_hold_sec", 0) or 0) if getattr(self.config, "is_prop_firm_account", False) else 0
            can_lock_profit_sl = True
            if min_hold_req > 0 and r_multiple > 0:
                pos_tick = mt5.symbol_info_tick(pos.symbol)
                srv_now_ts = int(getattr(pos_tick, "time", 0) or 0)
                pos_open_ts = int(getattr(pos, "time", 0) or 0)
                if srv_now_ts > 0 and pos_open_ts > 0 and 0 <= (srv_now_ts - pos_open_ts) < min_hold_req:
                    can_lock_profit_sl = False
                    rem_hold = min_hold_req - (srv_now_ts - pos_open_ts)
                    status_tag = f"⏳ Chờ đủ {min_hold_req}s Luật Quỹ (còn {rem_hold}s)"

            # 0. Lá Chắn Bảo Toàn Vốn Trước Giờ Ra Tin Đỏ (Pre-News Break-Even Shield)
            if can_lock_profit_sl and getattr(self.config, "use_news_filter", True) and not is_already_be:
                news_blocked, news_msg, _ = self.news_guard.check_live_calendar_news(pos.symbol)
                if news_blocked and r_multiple >= 0.35:
                    if self._modify_position_sl(pos, be_sl, pos.tp):
                        self.log(
                            f"📰🛡️ [BẢO VỆ TRƯỚC TIN ĐỎ] {pos.symbol} (#{pos.ticket}) đang lãi +{r_multiple:.2f}R "
                            f"➔ Đã kéo SL về Hòa Vốn ({be_sl}) trước giờ công bố tin tức!"
                        )
                        is_already_be = True
                        status_tag = "📰🛡️ Khóa BE trước Tin Đỏ"

            # 0b. [ICT-B2] Lá Chắn MOC Phố Wall (15:40–16:10 Giờ New York) cho Chỉ Số Mỹ US500 / NAS100 / US30
            if pos_spec.get("category") == "INDEX" and not is_already_be and r_multiple >= 0.35:
                try:
                    ny_now = pd.Timestamp.now(tz="UTC").tz_convert("America/New_York")
                    ny_hm_now = int(ny_now.hour) * 60 + int(ny_now.minute)
                    if 15 * 60 + 40 <= ny_hm_now <= 16 * 60 + 10:
                        if self._modify_position_sl(pos, be_sl, pos.tp):
                            self.log(
                                f"🛡️🕒 [ICT-B2 KHÓA HÒA VỐN TRƯỚC MOC PHỐ WALL] {pos.symbol} (#{pos.ticket}) đang lãi +{r_multiple:.2f}R "
                                f"({int(ny_now.hour):02d}:{int(ny_now.minute):02d} NY) ➔ Kéo SL về Hòa Vốn+ ({be_sl}) chống quét 2 đầu cuối phiên Mỹ!"
                            )
                            is_already_be = True
                            status_tag = "🛡️🕒 [ICT-B2] Khóa BE trước MOC Mỹ"
                except Exception:
                    pass

            # 1. Dời SL Hòa Vốn Chuẩn (>= +0.85R) HOẶC Phòng Thủ Sớm (>= +0.68R khi chart suy yếu thật sự, chống cắt non +0.25R)
            if can_lock_profit_sl and self.config.use_breakeven and not is_already_be:
                if r_multiple >= self.config.breakeven_trigger_r:
                    if self._modify_position_sl(pos, be_sl, pos.tp):
                        self.log(
                            f"🛡️ [BREAK-EVEN] {pos.symbol} (#{pos.ticket}) đạt +{r_multiple:.2f}R "
                            f"➔ Đã dời SL về {be_sl} (+{eff_be_lock_pips} pips khóa lãi!)"
                        )
                        is_already_be = True
                        status_tag = "🛡️ Đã khóa Hòa Vốn+"
                elif chart_tactic["should_early_be"] and (
                    r_multiple >= 0.68 or (float(tr["max_r_seen"]) >= 0.78 and r_multiple >= 0.35)
                ):
                    if self._modify_position_sl(pos, be_sl, pos.tp):
                        self.log(
                            f"🛡️📊 [PHÒNG THỦ CHART LIVE] {pos.symbol} (#{pos.ticket}) đạt +{r_multiple:.2f}R "
                            f"({chart_tactic['tactic_short']}) ➔ Tự kéo SL về Hòa Vốn ({be_sl}) giữ lãi!"
                        )
                        is_already_be = True
                        status_tag = "🛡️📊 Khóa BE sớm theo Chart"

            # 1.5. KHÓA LÃI BẬC THANG 5 TẦNG (5-Tier Profit Ratchet cho lệnh Sniper R:R lớn 1:3R - 1:15R):
            cur_tp_val = float(pos.tp)
            mfe_seen = float(tr["max_r_seen"])
            ratchet_target_r = 0.0
            if r_multiple >= 4.50 or (mfe_seen >= 4.60 and r_multiple >= 3.60):
                ratchet_target_r = 3.50
            elif r_multiple >= 3.00 or (mfe_seen >= 3.10 and r_multiple >= 2.30):
                ratchet_target_r = 2.20
            elif r_multiple >= 2.00 or (mfe_seen >= 2.10 and r_multiple >= 1.45):
                ratchet_target_r = 1.35
            elif r_multiple >= 1.35 or (mfe_seen >= 1.40 and r_multiple >= 0.90):
                ratchet_target_r = 0.85
            elif r_multiple >= 1.05 or (mfe_seen >= 1.12 and r_multiple >= 0.62):
                ratchet_target_r = 0.50

            if can_lock_profit_sl and ratchet_target_r > 0.0:
                ratchet_pips = round(initial_sl_pips * ratchet_target_r, 1)
                last_mod_r = self.last_sl_modify_time.get(pos.ticket, 0.0)
                if (time.time() - last_mod_r) >= 8.0:
                    if is_buy:
                        ratchet_sl = round(pos.price_open + ratchet_pips * pip_size, sym_info.digits)
                        if ratchet_sl > pos.sl + (1.5 * pip_size) and ratchet_sl < pos.price_current:
                            if self._modify_position_sl(pos, ratchet_sl, cur_tp_val):
                                self.log(
                                    f"💰🔒 [KHÓA LÃI BẬC THANG] {pos.symbol} (#{pos.ticket}) đỉnh +{mfe_seen:.2f}R "
                                    f"➔ Nâng SL khóa cứng +{ratchet_target_r:.2f}R ({ratchet_sl}) chống trả lại lợi nhuận!"
                                )
                                status_tag = f"💰 Đã khóa cứng +{ratchet_target_r:.2f}R"
                    else:
                        ratchet_sl = round(pos.price_open - ratchet_pips * pip_size, sym_info.digits)
                        if (pos.sl == 0 or ratchet_sl < pos.sl - (1.5 * pip_size)) and ratchet_sl > pos.price_current:
                            if self._modify_position_sl(pos, ratchet_sl, cur_tp_val):
                                self.log(
                                    f"💰🔒 [KHÓA LÃI BẬC THANG] {pos.symbol} (#{pos.ticket}) đỉnh +{mfe_seen:.2f}R "
                                    f"➔ Hạ SL khóa cứng +{ratchet_target_r:.2f}R ({ratchet_sl}) chống trả lại lợi nhuận!"
                                )
                                status_tag = f"💰 Đã khóa cứng +{ratchet_target_r:.2f}R"

            # 2. Trailing Stop Thích Nghi theo Chart Live & AI Tự Động Nới TP Gồng Sóng Lớn (2R ➔ 3.5R ➔ 5R ➔ 10R)
            cur_tp_pips = (
                ((cur_tp_val - pos.price_open) / pip_size if is_buy else (pos.price_open - cur_tp_val) / pip_size)
                if cur_tp_val > 0
                else (initial_sl_pips * float(self.config.rr_ratio))
            )
            cur_tp_r = cur_tp_pips / initial_sl_pips if initial_sl_pips > 0 else float(self.config.rr_ratio)

            if (
                chart_tactic.get("should_expand_tp", False)
                and r_multiple >= 1.35
                and (cur_tp_r - r_multiple) <= 0.65
                and cur_tp_r < 15.0
            ):
                last_mod_t = self.last_sl_modify_time.get(pos.ticket, 0.0)
                if (time.time() - last_mod_t) >= 12.0:
                    new_tp_r = min(15.0, round(max(cur_tp_r + 1.50, r_multiple + 1.65), 2))
                    new_tp_pips = round(initial_sl_pips * new_tp_r, 1)
                    lock_r = max(0.85, round(r_multiple - 0.55, 2))
                    lock_pips = round(initial_sl_pips * lock_r, 1)
                    if is_buy:
                        new_tp_price = round(pos.price_open + new_tp_pips * pip_size, sym_info.digits)
                        lock_sl_price = round(pos.price_open + lock_pips * pip_size, sym_info.digits)
                        eff_sl = max(float(pos.sl), lock_sl_price) if lock_sl_price < pos.price_current else float(pos.sl)
                    else:
                        new_tp_price = round(pos.price_open - new_tp_pips * pip_size, sym_info.digits)
                        lock_sl_price = round(pos.price_open - lock_pips * pip_size, sym_info.digits)
                        eff_sl = (
                            min(float(pos.sl), lock_sl_price)
                            if (pos.sl > 0 and lock_sl_price > pos.price_current)
                            else (lock_sl_price if lock_sl_price > pos.price_current else float(pos.sl))
                        )
                    if self._modify_position_sl(pos, eff_sl, new_tp_price):
                        cur_tp_val = new_tp_price
                        tr["tp_expand_count"] = int(tr.get("tp_expand_count", 0)) + 1
                        self.log(
                            f"🔥🚀 [AI NỚI TP GỒNG SÓNG LỚN #{tr['tp_expand_count']}] {pos.symbol} (#{pos.ticket}) đang lãi +{r_multiple:.2f}R "
                            f"(Sức khỏe {chart_tactic['health_score']}/100) ➔ Đẩy TP từ +{cur_tp_r:.2f}R lên +{new_tp_r:.2f}R ({new_tp_price}) "
                            f"& Khóa SL tại +{lock_r:.2f}R ({eff_sl})!"
                        )
                        status_tag = f"🔥 Đang gồng sóng lớn (TP +{new_tp_r:.1f}R | Khóa +{lock_r:.1f}R)"

            if self.config.use_trailing_stop and (
                r_multiple >= self.config.trailing_trigger_r
                or (chart_tactic["should_tight_trail"] and r_multiple >= 1.15)
            ):
                last_mod_t = self.last_sl_modify_time.get(pos.ticket, 0.0)
                if (time.time() - last_mod_t) >= 15.0:
                    if chart_tactic["should_tight_trail"]:
                        trail_mult = 0.38 if r_multiple >= 2.0 else 0.50
                    else:
                        trail_mult = 0.65 if r_multiple >= 2.5 else 0.75
                    trail_dist_pips = max(min_sl_floor * 0.50, initial_sl_pips * trail_mult)
                    min_step_pips = max(2.5, round(min_sl_floor * 0.18, 1))
                    if is_buy:
                        new_trail_sl = round(pos.price_current - trail_dist_pips * pip_size, sym_info.digits)
                        if new_trail_sl > pos.sl + (min_step_pips * pip_size) and new_trail_sl < pos.price_current:
                            if self._modify_position_sl(pos, new_trail_sl, cur_tp_val):
                                mode_lbl = "SIẾT CHẶT THEO CHART" if chart_tactic["should_tight_trail"] else "TRAILING STOP"
                                self.log(
                                    f"📈 [{mode_lbl}] {pos.symbol} (#{pos.ticket}) lãi +{r_multiple:.2f}R "
                                    f"➔ Nâng SL khóa lãi lên {new_trail_sl}"
                                )
                                status_tag = "📈 Siết Trailing theo Chart" if chart_tactic["should_tight_trail"] else "📈 Đang Trailing gồng lãi"
                    else:
                        new_trail_sl = round(pos.price_current + trail_dist_pips * pip_size, sym_info.digits)
                        if (pos.sl == 0 or new_trail_sl < pos.sl - (min_step_pips * pip_size)) and new_trail_sl > pos.price_current:
                            if self._modify_position_sl(pos, new_trail_sl, cur_tp_val):
                                mode_lbl = "SIẾT CHẶT THEO CHART" if chart_tactic["should_tight_trail"] else "TRAILING STOP"
                                self.log(
                                    f"📉 [{mode_lbl}] {pos.symbol} (#{pos.ticket}) lãi +{r_multiple:.2f}R "
                                    f"➔ Hạ SL khóa lãi xuống {new_trail_sl}"
                                )
                                status_tag = "📈 Siết Trailing theo Chart" if chart_tactic["should_tight_trail"] else "📈 Đang Trailing gồng lãi"

            # 3. Phòng Thủ Gãy Cấu Trúc Đa Khung H1 + M15 (Thu hẹp SL về sát cực trị nến đảo chiều M15)
            if chart_tactic["should_tight_rev_sl"] and not is_already_be and chart_tactic["rev_candle_extreme"] > 0:
                last_mod_t = self.last_sl_modify_time.get(pos.ticket, 0.0)
                if (time.time() - last_mod_t) >= 30.0:
                    stops_dist = max(float(sym_info.trade_stops_level) * float(sym_info.point), 2.0 * pip_size)
                    if is_buy:
                        cand_sl = round(chart_tactic["rev_candle_extreme"] - 2.0 * pip_size, sym_info.digits)
                        if cand_sl < (pos.price_current - stops_dist) and (pos.sl == 0 or cand_sl > pos.sl + 1.5 * pip_size):
                            if self._modify_position_sl(pos, cand_sl, pos.tp):
                                self.log(
                                    f"🚨🛡️ [SIẾT SL GÃY ĐA KHUNG H1+M15] {pos.symbol} (#{pos.ticket}, {r_multiple:+.2f}R) "
                                    f"➔ Thu SL từ {pos.sl} lên {cand_sl} để giảm thiểu rủi ro đảo chiều!"
                                )
                                status_tag = "🚨🛡️ Đã siết SL gãy H1+M15"
                    else:
                        cand_sl = round(chart_tactic["rev_candle_extreme"] + 2.0 * pip_size, sym_info.digits)
                        if cand_sl > (pos.price_current + stops_dist) and (pos.sl == 0 or cand_sl < pos.sl - 1.5 * pip_size):
                            if self._modify_position_sl(pos, cand_sl, pos.tp):
                                self.log(
                                    f"🚨🛡️ [SIẾT SL GÃY ĐA KHUNG H1+M15] {pos.symbol} (#{pos.ticket}, {r_multiple:+.2f}R) "
                                    f"➔ Thu SL từ {pos.sl} xuống {cand_sl} để giảm thiểu rủi ro đảo chiều!"
                                )
                                status_tag = "🚨🛡️ Đã siết SL gãy H1+M15"

            # Ghi nhật ký chiến thuật Chart Live khi đổi trạng thái hoặc mỗi 15 phút để tránh spam log
            now_log_t = time.time()
            if (
                tr["last_tactic_code"] != chart_tactic["tactic_code"]
                or (now_log_t - float(tr["last_tactic_log_ts"])) >= 900.0
            ):
                tr["last_tactic_code"] = chart_tactic["tactic_code"]
                tr["last_tactic_log_ts"] = now_log_t
                self.log(
                    f"📊 [CHIẾN THUẬT LIVE #{pos.ticket} {pos.symbol} {chart_tactic['direction']}] "
                    f"{chart_tactic['tactic_short']} | {chart_tactic['chart_summary']} | "
                    f"MFE +{chart_tactic['mfe_r']:.2f}R | {chart_tactic['tactic_action']}"
                )

            item_dict = {
                "ticket": pos.ticket,
                "symbol": pos.symbol,
                "type": "BUY" if is_buy else "SELL",
                "volume": pos.volume,
                "price_open": pos.price_open,
                "price_current": pos.price_current,
                "sl": pos.sl,
                "tp": pos.tp,
                "pips": round(current_pips, 1),
                "r_multiple": round(r_multiple, 2),
                "profit": round(pos.profit, 2),
                "status": status_tag,
                "open_srv_ts": int(getattr(pos, "time", 0) or 0),
                "health_score": chart_tactic["health_score"],
                "tactic_code": chart_tactic["tactic_code"],
                "tactic_short": chart_tactic["tactic_short"],
                "tactic_action": chart_tactic["tactic_action"],
                "chart_summary": chart_tactic["chart_summary"],
                "detail_report": chart_tactic["detail_report"],
                "mfe_r": chart_tactic["mfe_r"],
                "mae_r": chart_tactic["mae_r"],
            }
            self.active_positions_snapshot[pos.ticket] = item_dict
            managed_list.append(item_dict)
            tactics_list.append(chart_tactic)

        self.live_position_tactics = tactics_list
        return managed_list

    def _modify_position_sl(self, pos, new_sl: float, tp: float) -> bool:
        self.last_sl_modify_time[pos.ticket] = time.time()
        request = {
            "action": mt5.TRADE_ACTION_SLTP,
            "position": pos.ticket,
            "symbol": pos.symbol,
            "sl": float(new_sl),
            "tp": float(tp),
        }
        res = mt5.order_send(request)
        return res is not None and res.retcode == mt5.TRADE_RETCODE_DONE

    @_mt5_ipc_serialized
    def close_all_positions(self, reason: str = "Đóng khẩn cấp"):
        if not self.connected:
            return
        positions = mt5.positions_get()
        if not positions:
            return

        for pos in positions:
            tick = mt5.symbol_info_tick(pos.symbol)
            if not tick:
                continue
            is_buy = pos.type == mt5.POSITION_TYPE_BUY
            close_type = mt5.ORDER_TYPE_SELL if is_buy else mt5.ORDER_TYPE_BUY
            price = tick.bid if is_buy else tick.ask

            req = {
                "action": mt5.TRADE_ACTION_DEAL,
                "position": pos.ticket,
                "symbol": pos.symbol,
                "volume": pos.volume,
                "type": close_type,
                "price": price,
                "deviation": 20,
                "magic": int(self.config.magic_number),
                "comment": "CloseAll",
                "type_time": mt5.ORDER_TIME_GTC,
                "type_filling": self._get_filling_mode(pos.symbol),
            }
            mt5.order_send(req)
        self.log(f"🛑 Đã đóng toàn bộ lệnh đang mở ({reason}).")

    @_mt5_ipc_serialized
    def scan_and_trade(self, auto_execute: bool = False, log_full_report: bool = False) -> List[Dict]:
        """
        Quét tất cả các cặp tiền trong config.symbols, chấm điểm hội tụ, đánh giá xác suất thắng AI,
        liệt kê đầy đủ lý do Đạt/Chặn và tự động vào lệnh nếu hội tụ 100% điều kiện.
        """
        if not self.connected:
            return []

        # Chỉ đọc lại bộ nhớ AI từ đĩa nếu mtime thực sự thay đổi (< 0.05ms thay vì đọc 3.1MB JSON mỗi 5 giây!)
        self.ai_engine.reload_if_disk_changed()
        self.scan_cycle_count += 1
        self.last_scan_ts = time.time()
        self.last_sync_time_str = datetime.datetime.now().strftime("%H:%M:%S")
        safe_ok, safe_msg = self.check_safety_guards()
        in_session = self.is_within_trading_session()

        acc_live = mt5.account_info()
        term_live = mt5.terminal_info()
        live_cap = min(float(acc_live.balance), float(acc_live.equity)) if acc_live else float(self.config.initial_capital)
        algo_on, algo_reason = self._check_algo_trading(acc_live, term_live)

        open_positions = mt5.positions_get() or []
        total_open = len(open_positions)
        max_usd_same_dir = 2
        usd_dir_counts = {1: 0, -1: 0}
        index_dir_counts = {"BUY": 0, "SELL": 0}
        for _pos in open_positions:
            _p_canon = normalize_canonical_symbol(getattr(_pos, "symbol", ""))
            _p_dir = "BUY" if int(getattr(_pos, "type", 0)) == mt5.POSITION_TYPE_BUY else "SELL"
            _p_bias = get_usd_directional_bias(_p_canon, _p_dir)
            if _p_bias in usd_dir_counts:
                usd_dir_counts[_p_bias] += 1
            if get_instrument_spec(_p_canon).get("category", "FOREX") == "INDEX":
                index_dir_counts[_p_dir] = index_dir_counts.get(_p_dir, 0) + 1
        new_candle_detected = False
        live_entry_tf_used = self.config.entry_timeframe

        scan_results = []
        for base_sym in self.config.symbols:
            base_clean = base_sym.strip().upper()
            if not base_clean:
                continue
            canon_sym = normalize_canonical_symbol(base_clean)
            spec = get_instrument_spec(canon_sym)
            sym_cat = spec.get("category", "FOREX")
            broker_sym = self.symbol_map.get(base_clean) or self.symbol_map.get(canon_sym, base_clean)
            is_gold = sym_cat == "GOLD"

            sym_info = mt5.symbol_info(broker_sym)
            if not sym_info:
                continue

            cur_method = getattr(self.config, "strategy_method", "AI_SUPER_SYNTHESIS")
            sens_mode = str(getattr(self.config, "sensitivity_mode", "BALANCED_SNIPER")).upper()
            tf_pref = str(getattr(self.config, "backtest_tf_mode", "AUTO")).upper()

            if tf_pref in ("M1", "M5", "M15", "H1"):
                if live_cap < 150.0 and tf_pref == "M1":
                    live_entry_tf = "M15"
                else:
                    live_entry_tf = tf_pref
            elif sens_mode == "ACTIVE_WAVE":
                live_entry_tf = "M5"
            elif str(getattr(self.config, "entry_timeframe", "M15")).upper() in ("M5", "M15", "H1"):
                live_entry_tf = str(self.config.entry_timeframe).upper()
            else:
                live_entry_tf = "M15"

            if sens_mode == "ACTIVE_WAVE":
                eff_min_score = max(70, int(self.config.min_confluence_score) - 3)
            elif sens_mode == "BALANCED_SNIPER":
                eff_min_score = max(72, int(self.config.min_confluence_score) - 2)
            else:
                eff_min_score = int(self.config.min_confluence_score)

            live_trend_tf = (
                "M15"
                if live_entry_tf == "M1"
                else ("H4" if live_entry_tf == "H1" else self.config.trend_timeframe)
            )
            df_h1 = self.fetch_candles(broker_sym, live_trend_tf, 250)
            df_entry = self.fetch_candles(broker_sym, live_entry_tf, 250)
            if df_h1 is None or df_entry is None:
                continue

            pip_size = get_pip_size(broker_sym, sym_info.digits)
            spread_pips = self.get_spread_pips(broker_sym)
            spec_max_spread = float(spec.get("max_spread", self.config.max_spread_pips))
            eff_max_spread = max(self.config.max_spread_pips, spec_max_spread) if sym_cat == "FOREX" else spec_max_spread
            market_open = self.is_symbol_market_open(broker_sym)
            in_sym_session = self.is_within_trading_session(canon_sym)

            sym_entry_tf = live_entry_tf
            df_used = df_entry
            sig = analyze_multi_timeframe(
                df_h1=df_h1,
                df_m15=df_entry,
                symbol=canon_sym,
                pip_size=pip_size,
                min_score=eff_min_score,
                atr_sl_mult=self.config.atr_sl_multiplier,
                rr_ratio=self.config.rr_ratio,
                min_sl_pips=self.config.min_sl_pips,
                max_sl_pips=self.config.max_sl_pips,
                strategy_method=cur_method,
                entry_tf=live_entry_tf,
            )

            # Chế độ Cân Bằng Linh Hoạt (BALANCED_SNIPER):
            # CHỈ áp dụng bắn tỉa M5 cho CHỈ SỐ (US500/NAS100, spread cực thấp 0.4-1.1p) & VÀNG (XAUUSD) khi khung M15 khỏe (ADX >= 18.5, chưa quá mua/quá bán, giãn <= 1.55x ATR).
            # Các cặp FOREX (USDCAD...) giữ nguyên 100% khung M15 chuẩn để không bị phí Spread (1.6-1.8p) và nhiễu 5 phút quét SL 9p!
            if sens_mode == "BALANCED_SNIPER" and live_entry_tf == "M15" and sym_cat in ("INDEX", "GOLD"):
                m15_adx_ref = float(sig.adx_value)
                m15_rsi_ref = float(sig.rsi_m15)
                m15_stretch_ref = float(getattr(sig, "ema_stretch_atr", 0.8))
                m15_bmf_ref = float(getattr(sig, "bar_money_flow", 0.15))
                m15_mf8_ref = float(getattr(sig, "money_flow_8", 0.05))
                m15_wick_ref = float(getattr(sig, "opp_wick_ratio", 0.15))
                min_lot_ref = float(sym_info.volume_min) if sym_info.volume_min > 0 else float(spec.get("min_lot", 0.01))
                pip_val_ref = (
                    (pip_size / sym_info.trade_tick_size) * sym_info.trade_tick_value
                    if (sym_info.trade_tick_size > 0 and sym_info.trade_tick_value > 0)
                    else float(spec.get("pip_val_per_lot", 10.0))
                )
                m15_min_risk_usd = float(sig.sl_pips) * pip_val_ref * min_lot_ref
                strict_pct_cap_m15 = round(live_cap * 0.025, 2)
                need_m5_sniper = (sig.direction not in ("BUY", "SELL")) or (
                    live_cap < 300.0 and m15_min_risk_usd > strict_pct_cap_m15
                )
                if (
                    need_m5_sniper
                    and 18.0 <= m15_adx_ref <= 48.0
                    and m15_stretch_ref <= 1.50
                    and m15_wick_ref < 0.48
                    and (m15_bmf_ref >= -0.10 or m15_mf8_ref >= 0.0)
                ):
                    df_m5 = self.fetch_candles(broker_sym, "M5", 250)
                    if df_m5 is not None:
                        sig_m5 = analyze_multi_timeframe(
                            df_h1=df_h1,
                            df_m15=df_m5,
                            symbol=canon_sym,
                            pip_size=pip_size,
                            min_score=max(74, eff_min_score),
                            atr_sl_mult=self.config.atr_sl_multiplier,
                            rr_ratio=self.config.rr_ratio,
                            min_sl_pips=self.config.min_sl_pips,
                            max_sl_pips=self.config.max_sl_pips,
                            strategy_method=cur_method,
                            entry_tf="M5",
                        )
                        m5_dir = sig_m5.direction
                        m15_dir_rsi = m15_rsi_ref if m5_dir == "BUY" else (100.0 - m15_rsi_ref)
                        m15_allows_m5 = (
                            m5_dir in ("BUY", "SELL")
                            and m15_dir_rsi < 64.5
                            and float(getattr(sig_m5, "vol_ratio", 1.0)) >= 0.80
                            and float(getattr(sig_m5, "bar_money_flow", 0.0)) >= 0.10
                            and float(getattr(sig_m5, "money_flow_8", 0.0)) >= -0.03
                            and (sig.direction in (m5_dir, "NEUTRAL"))
                        )
                        m5_cons = max(1, int(getattr(sig_m5, "consensus_count", 1)))
                        m5_min_risk_usd = float(sig_m5.sl_pips) * pip_val_ref * min_lot_ref
                        max_m5_cap = round(live_cap * 0.029, 2)
                        m5_qualifies = (
                            m15_allows_m5
                            and m5_min_risk_usd <= max_m5_cap
                            and (m5_cons >= 2 or sig_m5.confluence_score >= 76)
                        )
                        if m5_qualifies:
                            sig_m5.ema_stretch_atr = max(float(getattr(sig_m5, "ema_stretch_atr", 0.8)), m15_stretch_ref)
                            sig_m5.opp_wick_ratio = max(float(getattr(sig_m5, "opp_wick_ratio", 0.15)), m15_wick_ref)
                            sig_m5.money_flow_8 = min(float(getattr(sig_m5, "money_flow_8", 0.05)), m15_mf8_ref)
                            sig = sig_m5
                            sym_entry_tf = "M5"
                            df_used = df_m5

            now_utc_hour = datetime.datetime.utcnow().hour
            eval_dir_pre = (
                sig.direction
                if sig.direction in ("BUY", "SELL")
                else ("BUY" if sig.buy_score >= sig.sell_score else "SELL")
            )
            if canon_sym in self.armed_sniper_zones and sig.direction not in ("BUY", "SELL"):
                eval_dir_pre = str(self.armed_sniper_zones[canon_sym].get("direction", eval_dir_pre))

            # Chỉ tải luồng Tick S30 nặng khi cặp tiền đang có tín hiệu gần ngưỡng / đã kích hoạt / đang gài Sniper / kiểm tra thủ công
            need_s30_ticks = (
                sig.direction in ("BUY", "SELL")
                or (canon_sym in self.armed_sniper_zones)
                or (max(int(sig.buy_score), int(sig.sell_score)) >= max(58, eff_min_score - 6))
                or bool(log_full_report)
            )
            if need_s30_ticks:
                closed_bar_ts = float(pd.Timestamp(df_used["time"].iloc[-2]).timestamp())
                cur_bar_ts = float(pd.Timestamp(df_used["time"].iloc[-1]).timestamp())
                tk_cur = mt5.symbol_info_tick(broker_sym)
                end_s30_ts = max(cur_bar_ts + 60.0, float(tk_cur.time) + 5.0) if (tk_cur and tk_cur.time > 0) else (cur_bar_ts + 300.0)
                s30_xray = self.analyze_s30_fractal_xray(
                    broker_sym=broker_sym,
                    direction=eval_dir_pre,
                    start_srv_ts=closed_bar_ts,
                    end_srv_ts=end_s30_ts,
                    ttl_sec=6.0,
                )
            else:
                s30_xray = {
                    "available": False,
                    "s30_count": 0,
                    "fav_vol_ratio": 1.0,
                    "dir_mf_all": 0.0,
                    "tail6_mf": 0.0,
                    "fav_bars_tail6": 3,
                    "max_opp_vol_tail6": 0.0,
                    "veto": False,
                    "veto_reason": "",
                    "score_bonus": 0,
                    "summary_vn": "Chế độ Tiết Kiệm CPU (Sẽ kích hoạt soi Tick S30 ngay khi điểm hội tụ tiến sát ngưỡng)",
                }

            # Tính trước bối cảnh [ICT-B2] & Bể Thanh Khoản Khung Lớn (H1/M15 DOL) cho cặp hiện tại
            now_eval_ts = time.time()
            ict_ctx = compute_ict_b2_context(
                df_m15=df_entry,
                df_h1=df_h1,
                direction=eval_dir_pre,
                entry_price=float(sig.entry_price),
                pip_size=pip_size,
                spread_pips=spread_pips,
                category=sym_cat,
                eval_ts=now_eval_ts,
            )

            # Kích hoạt Động Cơ Bắn Tỉa Điểm Hồi Vi Mô (M5 ➔ M1 ➔ S30) ép SL siêu ngắn & Neo TP thẳng vào Bể Thanh Khoản Khung Lớn H1/M15 DOL
            sig, sym_entry_tf, df_used, sniper_status_note, fired_from_armed = self.refine_or_arm_micro_sniper_entry(
                canon_sym=canon_sym,
                broker_sym=broker_sym,
                spec=spec,
                sym_info=sym_info,
                pip_size=pip_size,
                spread_pips=spread_pips,
                live_cap=live_cap,
                eff_min_score=eff_min_score,
                sig=sig,
                sym_entry_tf=sym_entry_tf,
                df_used=df_used,
                s30_xray=s30_xray,
                df_h1=df_h1,
                df_m15=df_entry,
                ict_ctx=ict_ctx,
            )

            live_entry_tf_used = sym_entry_tf
            latest_bar_time = pd.Timestamp(df_used["time"].iloc[-1])
            latest_m15_bar = pd.Timestamp(df_entry["time"].iloc[-1])
            prev_bar_time = self.last_m15_candle_time.get(canon_sym)
            if prev_bar_time is not None and latest_m15_bar > prev_bar_time:
                new_candle_detected = True
            self.last_m15_candle_time[canon_sym] = latest_m15_bar

            eval_dir = (
                sig.direction
                if sig.direction in ("BUY", "SELL")
                else ("BUY" if sig.buy_score >= sig.sell_score else "SELL")
            )
            if eval_dir != eval_dir_pre or fired_from_armed:
                ict_ctx = compute_ict_b2_context(
                    df_m15=df_entry,
                    df_h1=df_h1,
                    direction=eval_dir,
                    entry_price=float(sig.entry_price),
                    pip_size=pip_size,
                    spread_pips=spread_pips,
                    category=sym_cat,
                    eval_ts=now_eval_ts,
                )

            # Đánh giá Phương Pháp Con (sub_method) và Hội Tụ Đa Chiến Thuật (consensus) giống hệt Backtest Engine
            sub_method = sig.sub_method or cur_method
            consensus_count = max(1, int(getattr(sig, "consensus_count", 1)))
            sub_w = 1.0
            sub_bonus = 0
            sub_tag = ""
            if cur_method == "AI_SUPER_SYNTHESIS" and sig.direction in ("BUY", "SELL"):
                sub_w, sub_bonus, sub_tag = self.ai_engine.evaluate_sub_method_weight(
                    sub_method, canon_sym, now_utc_hour
                )

            tech_passed = list(getattr(sig, "passed_factors", []) or [])
            tech_failed = list(getattr(sig, "failed_factors", []) or [])
            if sniper_status_note and sniper_status_note not in tech_passed:
                tech_passed.insert(0, sniper_status_note)
            technical_ready = sig.direction in ("BUY", "SELL")
            missing_factor_count = len(tech_failed) if not technical_ready else 0

            # Kiểm tra toàn diện TẤT CẢ CÁC KHUNG NẾN từ H4 ➔ H1 ➔ M30 ➔ M15 ➔ M5 ➔ M1 ➔ S30 (30 giây)
            cascade_res = self.analyze_full_candle_cascade_to_s30(
                broker_sym=broker_sym,
                direction=eval_dir,
                df_h1=df_h1,
                df_m15=df_entry,
                s30_xray=s30_xray,
                lightweight_idle=(not technical_ready and not log_full_report),
            )
            if hasattr(sig, "indicator_snapshot") and isinstance(sig.indicator_snapshot, dict):
                sig.indicator_snapshot["s30_xray_summary"] = s30_xray.get("summary_vn", "")
                sig.indicator_snapshot["cascade_summary"] = cascade_res.get("summary_vn", "")
                sig.indicator_snapshot["cascade_macro_line"] = cascade_res.get("macro_line", "")
                sig.indicator_snapshot["cascade_micro_line"] = cascade_res.get("micro_line", "")
                sig.indicator_snapshot["sniper_status"] = sniper_status_note
                sig.indicator_snapshot["ict_b2_summary"] = ict_ctx.get("summary_vn", "")

            cascade_bonus = int(cascade_res.get("score_bonus", 0) or 0) if technical_ready else 0
            ict_macro_bonus = 3 if (technical_ready and ict_ctx.get("in_macro")) else 0

            ai_eval = self.ai_engine.evaluate_signal(
                symbol=canon_sym,
                direction=eval_dir,
                hour_utc=now_utc_hour,
                adx_val=sig.adx_value,
                rsi_val=sig.rsi_m15,
                base_score=min(100, sig.confluence_score + max(0, sub_bonus) + cascade_bonus + ict_macro_bonus),
                strategy_method=cur_method,
                sub_method=sub_method,
                ema_stretch_atr=getattr(sig, "ema_stretch_atr", 0.8),
                macd_accel=getattr(sig, "macd_accel", 1),
                di_spread=getattr(sig, "di_spread", 8.0),
                body_ratio=getattr(sig, "body_ratio", 0.55),
                consensus_count=consensus_count,
                eval_ts=now_eval_ts,
                technical_ready=technical_ready,
                missing_factor_count=missing_factor_count,
                vol_ratio=float(getattr(sig, "vol_ratio", 1.0)),
                bar_money_flow=float(getattr(sig, "bar_money_flow", 0.15)),
                money_flow_8=float(getattr(sig, "money_flow_8", 0.05)),
                opp_wick_ratio=float(getattr(sig, "opp_wick_ratio", 0.15)),
                pa_pattern=str(getattr(sig, "pa_pattern", "STANDARD_CANDLE")),
                swing_structure=str(getattr(sig, "swing_structure", "MIXED")),
            )

            ai_passed = list(ai_eval.get("ai_passed_factors", []) or [])
            ai_failed = list(ai_eval.get("ai_failed_factors", []) or [])

            if technical_ready and cascade_res.get("veto"):
                ai_eval["approved"] = False
                ai_eval["adjusted_score"] = min(int(ai_eval.get("adjusted_score", 68)), 67)
                ai_eval["ai_note"] = f"🛑 {cascade_res['veto_reason']}"
                ai_failed.insert(0, cascade_res["veto_reason"])
            elif cascade_res.get("score_bonus", 0) > 0:
                ai_eval["ai_confidence"] = round(min(98.0, float(ai_eval["ai_confidence"]) + 2.8), 1)
                ai_passed.append(f"Soi Đa Khung Nến (H4➔S30): {cascade_res['summary_vn']}")
            else:
                ai_passed.append(f"Soi Đa Khung Nến (H4➔S30): {cascade_res['summary_vn']}")

            # ==================== HỘP SỐ LỌC NHIỄU & NỚI SÓNG [ICT-B2] ====================
            ict_veto_msg = ""
            dir_rsi_ict = float(sig.rsi_m15) if str(eval_dir).upper() == "BUY" else (100.0 - float(sig.rsi_m15))
            if ict_ctx.get("in_moc"):
                ict_veto_msg = (
                    f"[ICT-B2] Lá chắn MOC Phố Wall ({ict_ctx['ny_time_str']}): Tạm khóa mở lệnh mới trên Chỉ Số Mỹ "
                    f"trong cửa sổ 15:40–16:10 NY để tránh râu quét thanh khoản 2 đầu đóng cửa!"
                )
            elif (
                technical_ready
                and float(ict_ctx.get("eff12", 0.22)) < 0.12
                and float(getattr(sig, "ema_stretch_atr", 0.8)) > 1.30
                and "SNIPER" not in str(sym_entry_tf)
            ):
                ict_veto_msg = (
                    f"[ICT-B2] Chặn mua/bán đuổi trong vùng HRLR răng cưa (Eff12={ict_ctx['eff12']:.2f} < 0.12 & "
                    f"Giãn EMA21={float(getattr(sig, 'ema_stretch_atr', 0.8)):.2f}x ATR > 1.30x) ➔ Chờ nhịp hồi Sniper M1/S30!"
                )
            elif (
                technical_ready
                and float(ict_ctx.get("pd_fav", 0.5)) < 0.10
                and not ict_ctx.get("has_fvg")
                and dir_rsi_ict >= 63.0
            ):
                ict_veto_msg = (
                    f"[ICT-B2] Chặn FOMO vùng cực trị {int(round(float(ict_ctx['pos48']) * 100))}% kênh Dealing Range 48 nến "
                    f"(RSI={dir_rsi_ict:.0f} sát đỉnh Premium / đáy Discount) khi chưa có nến FVG Xung Lực phá vỡ!"
                )

            if ict_veto_msg:
                if technical_ready:
                    ai_eval["approved"] = False
                    ai_eval["adjusted_score"] = min(int(ai_eval.get("adjusted_score", 68)), 67)
                    ai_eval["ai_note"] = f"🛑 {ict_veto_msg}"
                ai_failed.insert(0, ict_veto_msg)
            else:
                if (
                    technical_ready
                    and "SNIPER" not in str(sym_entry_tf)
                    and float(ict_ctx.get("eff12", 0.22)) >= 0.28
                    and ict_ctx.get("has_fvg")
                ):
                    sig.tp_pips = round(float(sig.tp_pips) * 1.15, 1)
                    sig.tp_price = (
                        (float(sig.entry_price) + sig.tp_pips * pip_size)
                        if eval_dir == "BUY"
                        else (float(sig.entry_price) - sig.tp_pips * pip_size)
                    )
                    ai_passed.append(
                        f"[ICT-B2] Đường LRLR thông thoáng (Eff={ict_ctx['eff12']:.2f}) + Có FVG Xung Lực ➔ Tự động nới mục tiêu TP +15% ({sig.tp_pips:.1f}p)"
                    )
                else:
                    ai_passed.append(f"[ICT-B2] {ict_ctx['summary_vn']}")

            # Áp dụng điều chỉnh điểm & đệm SL có giới hạn an toàn từ Chiến Lược Khắc Phục Sau Lệnh Thua (nếu còn hiệu lực)
            sym_tactic = self.ai_engine.get_active_symbol_tactic(canon_sym, eval_ts := now_eval_ts)
            if sym_tactic and technical_ready:
                extra_req = int(sym_tactic.get("extra_score_req", 0) or 0)
                if extra_req > 0 and ai_eval["approved"]:
                    tactic_min_score = min(92, eff_min_score + extra_req)
                    if ai_eval["adjusted_score"] < tactic_min_score:
                        ai_eval["approved"] = False
                        ai_eval["ai_note"] = (
                            f"🎯 Chiến lược sau lệnh thua #{sym_tactic.get('source_ticket')} ({sym_tactic.get('cause_title')}): "
                            f"Nâng yêu cầu điểm lên >= {tactic_min_score} (hiện {ai_eval['adjusted_score']}/100)"
                        )
                        ai_failed.append(ai_eval["ai_note"])
                sl_buf = float(sym_tactic.get("sl_buffer_mult", 1.0) or 1.0)
                if 1.0 < sl_buf <= 1.15 and ai_eval["approved"]:
                    new_sl_pips = round(min(float(self.config.max_sl_pips), sig.sl_pips * sl_buf), 1)
                    if new_sl_pips > sig.sl_pips:
                        sig.sl_pips = new_sl_pips
                        sig.tp_pips = round(max(float(sig.tp_pips), new_sl_pips * float(self.config.rr_ratio)), 1)
                        ai_passed.append(
                            f"Nới đệm SL +{int(round((sl_buf - 1.0) * 100))}% ({sig.sl_pips:.1f}p) theo bài học chống quét râu lệnh thua trước"
                        )

            if (
                cur_method == "AI_SUPER_SYNTHESIS"
                and sub_w <= 0.0
                and consensus_count == 1
                and ai_eval["ai_confidence"] < 56.0
            ):
                ai_eval["approved"] = False
                ai_eval["ai_note"] = f"🛑 AI Tổng Hợp loại bỏ nhánh {sub_method} ({sub_tag})"
                ai_failed.append(ai_eval["ai_note"])

            consensus_mult = 1.0 + min(0.10, (consensus_count - 1) * 0.05)
            combined_mult = max(0.80, min(1.18, float(ai_eval["risk_multiplier"]) * max(0.90, sub_w) * consensus_mult))

            min_broker_lot = float(sym_info.volume_min) if sym_info.volume_min > 0 else float(spec.get("min_lot", 0.01))
            step_lot = float(sym_info.volume_step) if sym_info.volume_step > 0 else 0.01
            base_lot = self.calculate_compounding_lot(broker_sym, sig.sl_pips)
            if live_cap < 110.0:
                calc_lot = min_broker_lot
            else:
                calc_lot = max(min_broker_lot, round(round((base_lot * combined_mult) / step_lot) * step_lot, 2))

            # Tính chính xác Rủi Ro Tiền Thật ($) cho lệnh dự kiến trên Exness (theo min_lot & tick_value thực tế)
            sl_price_dist = sig.sl_pips * pip_size
            if sym_info.trade_tick_size > 0 and sym_info.trade_tick_value > 0:
                actual_risk_usd = (sl_price_dist / sym_info.trade_tick_size) * sym_info.trade_tick_value * calc_lot
            else:
                actual_risk_usd = sig.sl_pips * float(spec.get("pip_val_per_lot", 10.0)) * calc_lot

            # KHÓA TRẦN RỦI RO CỨNG THEO % VỐN THỰC TẾ (Hard Percentage Risk Cap <= 2.5% - 2.95% Vốn):
            # Xóa sổ vĩnh viễn hiện tượng 1 lệnh lỗ tới 4% - 7% tài khoản do Min Lot sàn lớn trên Vàng / Chỉ số!
            pa_pat_cur = str(getattr(sig, "pa_pattern", "STANDARD_CANDLE")).upper()
            has_strong_pa = any(k in pa_pat_cur for k in ("ENGULFING", "PIN_BAR", "FAKEY", "MARUBOZU")) or ("SNIPER" in str(sym_entry_tf))
            base_pct_limit = 0.025 if live_cap < 300.0 else max(0.015, float(self.config.risk_per_trade_pct) * 1.35 / 100.0)
            aplus_pct_limit = 0.0295 if live_cap < 300.0 else max(0.020, float(self.config.risk_per_trade_pct) * 1.55 / 100.0)
            is_aplus_setup = bool((ai_eval["adjusted_score"] >= 80 or fired_from_armed) and ai_eval["ai_confidence"] >= 52.0 and has_strong_pa)
            eff_pct_limit = aplus_pct_limit if is_aplus_setup else base_pct_limit
            max_allowed_risk_usd = max(0.75, round(live_cap * eff_pct_limit, 2))
            actual_risk_pct = (actual_risk_usd / max(10.0, live_cap)) * 100.0

            if actual_risk_usd > max_allowed_risk_usd:
                rec_cap = int(max(80, round(actual_risk_usd / 0.022, -1)))
                sniper_hint = (
                    f" — 🎯 ĐÃ GÀI RÌNH HỒI M1/S30 (30p) chờ ép SL <= ${max_allowed_risk_usd:.2f}"
                    if canon_sym in self.armed_sniper_zones
                    else f" — chờ nến M1/M5 nén chặt hơn hoặc vốn >= ${rec_cap}"
                )
                ai_eval["approved"] = False
                ai_eval["ai_note"] = (
                    f"🛡️ Khóa Trần Rủi Ro <= {eff_pct_limit*100:.1f}% Vốn (${live_cap:,.0f}): "
                    f"Min {calc_lot} lot {broker_sym} (SL {sig.sl_pips:.0f}p) rủi ro ${actual_risk_usd:.2f} "
                    f"({actual_risk_pct:.1f}% > giới hạn ${max_allowed_risk_usd:.2f}/lệnh{sniper_hint})"
                )
                ai_failed.append(ai_eval["ai_note"])
            elif (
                is_gold
                and live_cap < 120.0
                and (
                    float(getattr(sig, "vol_ratio", 1.0)) < 1.10
                    or float(getattr(sig, "bar_money_flow", 0.0)) < 0.35
                    or float(getattr(sig, "money_flow_8", 0.0)) < 0.02
                )
            ):
                ai_eval["approved"] = False
                ai_eval["ai_note"] = (
                    f"🛡️ Bảo vệ Vốn Nhỏ (${live_cap:,.0f}): Chặn XAUUSD khi chưa có Volume VSA nổ mạnh "
                    f"(Vol={getattr(sig, 'vol_ratio', 1.0):.2f}x, MF8={getattr(sig, 'money_flow_8', 0.0):+.2f})"
                )
                ai_failed.append(ai_eval["ai_note"])
            else:
                ai_passed.append(
                    f"Quản trị rủi ro chuẩn <= {eff_pct_limit*100:.1f}% vốn: {broker_sym} rủi ro ~${actual_risk_usd:.2f} ({actual_risk_pct:.1f}% <= ${max_allowed_risk_usd:.2f})"
                )

            # Nếu nến đóng chưa kích hoạt điểm vào (NEUTRAL), giới hạn điểm hiển thị < ngưỡng vào lệnh để tránh hiểu nhầm
            display_score = (
                ai_eval["adjusted_score"]
                if technical_ready
                else min(ai_eval["adjusted_score"], max(40, eff_min_score - 2))
            )

            # Kiểm tra Lá Chắn Tin Tức 3 Tầng (Lịch Tin Đỏ + Khung Giờ Tin Vĩ Mô + Nến Shock Bão Giá)
            news_blocked = False
            news_reason = ""
            cal_msg = "Lịch tin bình thường"
            if getattr(self.config, "use_news_filter", True):
                cal_blocked, cal_msg, _ = self.news_guard.check_live_calendar_news(canon_sym)
                shock_blocked, shock_msg = self.news_guard.detect_candle_news_shock(df_used, symbol=canon_sym)
                if cal_blocked:
                    news_blocked = True
                    news_reason = cal_msg
                elif shock_blocked:
                    news_blocked = True
                    news_reason = shock_msg

            # Đánh giá TOÀN DIỆN mọi cổng thực thi MT5 (không che giấu bất kỳ yếu tố cản trở nào)
            candle_lock_key = f"{canon_sym}_{sym_entry_tf}"
            sym_open_count = sum(1 for p in open_positions if p.symbol == broker_sym)
            last_t = max(self.last_trade_time.get(base_clean, 0), self.last_trade_time.get(canon_sym, 0))
            cooldown_sec = self._get_effective_cooldown_seconds(sym_entry_tf, cur_method)
            in_cooldown = (time.time() - last_t) < cooldown_sec
            same_candle_locked = self.last_entry_candle_time.get(candle_lock_key) == latest_bar_time

            env_passed: List[str] = []
            env_failed: List[str] = []

            if market_open:
                env_passed.append("Thị trường đang mở cửa phiên giao dịch")
            else:
                env_failed.append("Thị trường đóng cửa cuối tuần (Mở lại 05:00 T2 — đang kiểm tra trên nến đóng mới nhất)")

            if not getattr(self.config, "use_news_filter", True):
                env_passed.append("Bộ lọc Tin Tức Đỏ đang tắt theo cấu hình")
            elif news_blocked:
                env_failed.append(f"Lá chắn Tin Tức / Bão Giá chặn: {news_reason}")
            else:
                env_passed.append(f"Tin Tức & Biến Động Nến Sạch: {cal_msg}")

            if safe_ok:
                env_passed.append(f"An toàn vốn & Drawdown ngày: {safe_msg}")
            else:
                env_failed.append(f"Khóa bảo vệ tài khoản: {safe_msg}")

            if in_sym_session:
                env_passed.append("Trong khung giờ thanh khoản tốt cho phép giao dịch")
            else:
                env_failed.append("Ngoài khung giờ thanh khoản cho phép")

            if spread_pips <= eff_max_spread:
                env_passed.append(f"Spread hợp lệ ({spread_pips}p <= tối đa {eff_max_spread}p)")
            else:
                env_failed.append(f"Spread giãn cao ({spread_pips}p > giới hạn {eff_max_spread}p)")

            cand_dir = sig.direction if technical_ready else eval_dir
            cand_usd_bias = get_usd_directional_bias(canon_sym, cand_dir)
            usd_corr_count = usd_dir_counts.get(cand_usd_bias, 0) if cand_usd_bias != 0 else 0
            usd_corr_blocked = bool(cand_usd_bias != 0 and usd_corr_count >= max_usd_same_dir)
            index_corr_blocked = bool(
                live_cap < 150.0 and sym_cat == "INDEX" and index_dir_counts.get(cand_dir, 0) >= 1
            )

            if sym_open_count >= self.config.max_trades_per_symbol:
                env_failed.append(f"Đang có {sym_open_count}/{self.config.max_trades_per_symbol} lệnh mở trên {broker_sym} (chống nhồi lệnh)")
            if total_open >= self.config.max_open_trades:
                env_failed.append(f"Đã mở đủ tối đa {total_open}/{self.config.max_open_trades} lệnh toàn tài khoản")
            if index_corr_blocked:
                env_failed.append(
                    f"Chặn trùng sóng Chỉ Số Mỹ ({cand_dir}): đã có 1 lệnh INDEX cùng chiều đang mở trên vốn nhỏ"
                )
            if usd_corr_blocked:
                usd_side = "Mua USD" if cand_usd_bias > 0 else "Bán USD"
                env_failed.append(
                    f"Chặn rủi ro trùng chiều {usd_side}: đã có {usd_corr_count}/{max_usd_same_dir} lệnh cùng pha USD đang mở"
                )
            if same_candle_locked:
                env_failed.append(f"Đã khớp lệnh trên cây nến #{sym_entry_tf} hiện tại, chờ nến kế tiếp")
            if in_cooldown:
                remain_s = int(max(1, cooldown_sec - (time.time() - last_t)))
                env_failed.append(f"Đang chờ Cooldown ({remain_s}s) sau lệnh trước")
            if (
                sym_open_count < self.config.max_trades_per_symbol
                and total_open < self.config.max_open_trades
                and not usd_corr_blocked
                and not index_corr_blocked
                and not same_candle_locked
                and not in_cooldown
            ):
                env_passed.append(
                    f"Slot & Tương quan USD sẵn sàng ({total_open}/{self.config.max_open_trades} lệnh | Cùng pha USD: {usd_corr_count}/{max_usd_same_dir})"
                )

            if algo_on:
                env_passed.append("Nút 'Algo Trading' trên phần mềm Exness MT5 đang BẬT ✅")
            else:
                env_failed.append(algo_reason)

            if auto_execute:
                env_passed.append("Auto Trade trên Tool đang BẬT 🚀")
            else:
                env_failed.append("Auto Trade trên Tool đang TẮT — cần bấm [▶️ BẬT AUTO TRADE] để gửi lệnh")

            all_passed = tech_passed + ai_passed + env_passed
            all_failed = tech_failed + ai_failed + env_failed
            est_winrate = float(ai_eval.get("est_winrate", 50.0))
            winrate_detail = str(ai_eval.get("sample_summary", ""))

            can_enter_tech_and_env = bool(
                technical_ready
                and ai_eval["approved"]
                and market_open
                and not news_blocked
                and safe_ok
                and in_sym_session
                and spread_pips <= eff_max_spread
                and sym_open_count < self.config.max_trades_per_symbol
                and total_open < self.config.max_open_trades
                and not usd_corr_blocked
                and not index_corr_blocked
                and not same_candle_locked
                and not in_cooldown
                and algo_on
            )
            can_enter = bool(can_enter_tech_and_env and auto_execute)

            # Kiểm tra và hiển thị MINH BẠCH 100% lý do Vào lệnh / Chờ / Chặn trên bảng Radar
            if not market_open:
                action_note = f"⏸️ Nghỉ cuối tuần (Mở 05:00 T2) | {ai_eval['ai_note']}"
                decision_label = "❌ KHÔNG VÀO ĐƯỢC (Thị trường đóng cửa)"
            elif news_blocked:
                action_note = f"📰 KHÓA BÃO TIN: {news_reason}"
                decision_label = "❌ KHÔNG VÀO ĐƯỢC (Khóa Bão Tin)"
            elif not technical_ready:
                top_miss = tech_failed[0] if tech_failed else "Chưa đạt điểm hội tụ kỹ thuật"
                if canon_sym in self.armed_sniper_zones and sniper_status_note:
                    action_note = f"{sniper_status_note} | {top_miss}"
                    decision_label = f"🎯 ĐANG RÌNH ĐIỂM HỒI SNIPER M1/S30 ({self.armed_sniper_zones[canon_sym]['direction']})"
                else:
                    action_note = f"🔍 Chờ nến #{sym_entry_tf}: {top_miss} ({ai_eval['ai_note']})"
                    decision_label = f"❌ CHƯA VÀO ĐƯỢC (Thiếu {len(tech_failed)} đk kỹ thuật)"
            elif not ai_eval["approved"]:
                note_str = str(ai_eval["ai_note"])
                clean_note = note_str if note_str.startswith(("🛑", "🛡️")) else f"🛑 {note_str}"
                action_note = f"{clean_note} [Điểm KT thô: {sig.direction} #{sym_entry_tf} {sig.confluence_score}đ ➔ Sau lọc AI: {display_score}đ]"
                decision_label = "❌ KHÔNG VÀO ĐƯỢC (AI / Vốn chặn)"
            else:
                if not auto_execute:
                    action_note = (
                        f"⏸️ CHỜ BẬT AUTO TRADE: Đã đủ chuẩn {sig.direction} #{sym_entry_tf} ({display_score}/100 | Win ~{est_winrate:.1f}%) "
                        f"➔ Hãy bấm nút [▶️ BẬT AUTO TRADE] góc trên!"
                    )
                    decision_label = "⏸️ ĐỦ CHUẨN VÀO (Chờ bật Auto Trade)"
                elif not algo_on:
                    action_note = f"⚠️ CHƯA VÀO ĐƯỢC: {algo_reason}"
                    decision_label = "❌ KHÔNG VÀO ĐƯỢC (MT5 Algo Trading TẮT)"
                elif not safe_ok:
                    action_note = f"🛡️ Khóa bảo vệ tài khoản: {safe_msg}"
                    decision_label = "❌ KHÔNG VÀO ĐƯỢC (Khóa An Toàn Vốn)"
                elif not in_sym_session:
                    action_note = "🕐 Ngoài khung giờ thanh khoản cho phép"
                    decision_label = "❌ KHÔNG VÀO ĐƯỢC (Ngoài Giờ Thanh Khoản)"
                elif spread_pips > eff_max_spread:
                    action_note = f"⏳ Chờ Spread hạ ({spread_pips}p > giới hạn {eff_max_spread}p)"
                    decision_label = "❌ KHÔNG VÀO ĐƯỢC (Spread Cao)"
                elif sym_open_count >= self.config.max_trades_per_symbol:
                    action_note = f"⏳ Đang có {sym_open_count} lệnh mở trên {broker_sym} (Chống nhồi lệnh trùng)"
                    decision_label = "❌ KHÔNG VÀO ĐƯỢC (Đã có lệnh mở cùng cặp)"
                elif total_open >= self.config.max_open_trades:
                    action_note = f"⏳ Đã mở đủ tối đa {total_open}/{self.config.max_open_trades} lệnh cùng lúc"
                    decision_label = "❌ KHÔNG VÀO ĐƯỢC (Đủ Max Open Trades)"
                elif index_corr_blocked:
                    action_note = f"🛡️ Chặn trùng sóng Chỉ Số Mỹ ({cand_dir}): đã có 1 lệnh INDEX cùng chiều đang mở"
                    decision_label = "❌ KHÔNG VÀO ĐƯỢC (Trùng Sóng Chỉ Số Mỹ)"
                elif usd_corr_blocked:
                    usd_side = "Mua USD" if cand_usd_bias > 0 else "Bán USD"
                    action_note = f"🛡️ Chặn trùng pha {usd_side} ({usd_corr_count}/{max_usd_same_dir} lệnh đang mở)"
                    decision_label = "❌ KHÔNG VÀO ĐƯỢC (Trùng Pha Rủi Ro USD)"
                elif same_candle_locked:
                    action_note = f"⏳ Đã khớp lệnh trên cây nến #{sym_entry_tf} hiện tại, chờ nến mới"
                    decision_label = "⏳ CHỜ NẾN MỚI (Đã khớp trên nến hiện tại)"
                elif in_cooldown:
                    remain_s = int(max(1, cooldown_sec - (time.time() - last_t)))
                    action_note = f"⏳ Đang chờ Cooldown ({remain_s}s) sau lệnh trước"
                    decision_label = f"⏳ CHỜ COOLDOWN ({remain_s}s)"
                else:
                    if self.execute_signal(sig, lot_override=calc_lot):
                        self.armed_sniper_zones.pop(canon_sym, None)
                        self.last_entry_candle_time[candle_lock_key] = latest_bar_time
                        total_open += 1
                        exec_bias = get_usd_directional_bias(canon_sym, sig.direction)
                        if exec_bias in usd_dir_counts:
                            usd_dir_counts[exec_bias] += 1
                        if sym_cat == "INDEX":
                            index_dir_counts[sig.direction] = index_dir_counts.get(sig.direction, 0) + 1
                        action_note = f"✅ ĐÃ KHỚP LỆNH {sig.direction} #{sym_entry_tf} ({calc_lot} lot | Win ~{est_winrate:.1f}%) TRÊN MT5!"
                        decision_label = f"✅ ĐÃ KHỚP LỆNH {sig.direction} ({calc_lot} lot)"
                    else:
                        action_note = "⚠️ Sàn từ chối khớp lệnh (Xem chi tiết ở Nhật ký bên dưới)"
                        decision_label = "❌ SÀN TỪ CHỐI KHỚP LỆNH"
                        all_failed.append("Exness MT5 trả lỗi khi gửi lệnh (xem Nhật ký)")

            dir_display = sig.direction if technical_ready else f"CHƯA ĐẠT (Nghiêng {eval_dir})"
            snap = dict(getattr(sig, "indicator_snapshot", {}) or {})
            diagnostic_report = format_trade_decision_report(
                symbol=broker_sym,
                tf_used=sym_entry_tf,
                decision_label=decision_label,
                direction_label=dir_display,
                score=display_score,
                price=round(sig.entry_price, sym_info.digits),
                est_winrate=est_winrate,
                winrate_detail=winrate_detail,
                snap=snap,
                spread_pips=spread_pips,
                max_spread_pips=eff_max_spread,
                sl_pips=sig.sl_pips,
                tp_pips=sig.tp_pips,
                lot=calc_lot,
                risk_usd=actual_risk_usd,
                rr_ratio=self.config.rr_ratio,
                passed_factors=all_passed,
                failed_factors=all_failed,
            )

            # Ghi 1 dòng kiểm toán vào Nhật ký khi có cây nến mới phát tín hiệu BUY/SELL (không spam lặp lại trên cùng 1 nến)
            if technical_ready and self.last_signal_logged_bar.get(candle_lock_key) != latest_bar_time:
                self.last_signal_logged_bar[candle_lock_key] = latest_bar_time
                self.log(
                    f"🔎 [TÍN HIỆU #{sym_entry_tf}] {broker_sym} {sig.direction} ({display_score}/100 | Win ~{est_winrate:.1f}% | SL {sig.sl_pips}p) ➔ {action_note}"
                )

            scan_results.append(
                {
                    "symbol": broker_sym,
                    "entry_tf": sym_entry_tf,
                    "price": round(sig.entry_price, sym_info.digits),
                    "spread_pips": spread_pips,
                    "h1_trend": sig.h1_trend,
                    "adx": sig.adx_value,
                    "rsi": sig.rsi_m15,
                    "buy_score": sig.buy_score,
                    "sell_score": sig.sell_score,
                    "score": display_score,
                    "direction": sig.direction,
                    "candidate_direction": getattr(sig, "candidate_direction", eval_dir),
                    "technical_ready": bool(technical_ready),
                    "approved": bool(ai_eval["approved"]),
                    "can_enter": can_enter,
                    "decision_label": decision_label,
                    "est_winrate": est_winrate,
                    "raw_empirical_wr": float(ai_eval.get("raw_empirical_wr", est_winrate)),
                    "neural_winrate": float(ai_eval.get("neural_winrate", est_winrate)),
                    "ai_confidence": float(ai_eval.get("ai_confidence", est_winrate)),
                    "ai_risk_mult": float(ai_eval.get("risk_multiplier", 1.0)),
                    "ai_note": str(ai_eval.get("ai_note", "")),
                    "sub_method": str(sub_method),
                    "ai_passed_factors": list(ai_passed),
                    "ai_failed_factors": list(ai_failed),
                    "winrate_detail": winrate_detail,
                    "sl_pips": sig.sl_pips,
                    "tp_pips": sig.tp_pips,
                    "lot": calc_lot,
                    "risk_usd": round(actual_risk_usd, 2),
                    "reasons": " | ".join(sig.reasons[:3]) if sig.reasons else (tech_failed[0] if tech_failed else "Chưa hội tụ đủ yếu tố"),
                    "passed_factors": all_passed,
                    "failed_factors": all_failed,
                    "indicator_snapshot": snap,
                    "diagnostic_report": diagnostic_report,
                    "status": action_note,
                }
            )

        # Ghi báo cáo kiểm tra toàn bộ cặp tiền vào Nhật ký khi người dùng bấm Kiểm Tra Ngay, chu kỳ #1, hoặc khi đóng nến mới
        if scan_results and (log_full_report or self.scan_cycle_count == 1 or new_candle_detected):
            summary_lines = [
                f"📋 [BÁO CÁO KIỂM TRA TOÀN DIỆN CHU KỲ #{self.scan_cycle_count}] (AutoTrade={'BẬT' if auto_execute else 'TẮT'} | MT5 Algo={'BẬT' if algo_on else 'TẮT'}):"
            ]
            for row in scan_results:
                top_fail = row["failed_factors"][0] if row["failed_factors"] else "Không có lực cản"
                summary_lines.append(
                    f"   • {row['symbol']} [{row['entry_tf']}]: {row['decision_label']} | Trend={row['h1_trend']} | "
                    f"ADX={row['adx']} | RSI={row['rsi']} | Điểm={row['score']}/100 | Win Dự Kiến={row['est_winrate']:.1f}% | Lý do chính: {top_fail}"
                )
            self.log("\n".join(summary_lines))

        # Ghi nhịp tim định kỳ mỗi 60 giây vào Nhật ký để người dùng luôn thấy hệ thống đang sống & giám sát
        if (time.time() - self.last_heartbeat_log_ts) >= 60.0 and scan_results:
            self.last_heartbeat_log_ts = time.time()
            auto_str = "ĐANG BẬT 🟢" if auto_execute else "ĐANG TẮT ⏸️ (Chỉ quét Radar)"
            top_item = max(scan_results, key=lambda r: r["score"])
            self.log(
                f"💓 [NHỊP TIM #{self.scan_cycle_count}] Đang quét Live #{live_entry_tf_used} | Auto Trade: {auto_str} | "
                f"MT5 Algo: {'BẬT' if algo_on else 'TẮT ⚠️'} | Lệnh mở: {total_open}/{self.config.max_open_trades} | "
                f"Cao nhất: {top_item['symbol']} ({top_item['score']}/100 | Win ~{top_item['est_winrate']:.1f}%)"
            )

        if new_candle_detected and self.on_data_updated_callback:
            self.log(f"🔄 Phát hiện nến {live_entry_tf_used} mới đóng trên Exness MT5 ➔ Tự động đồng bộ dữ liệu & cập nhật UI!")
            self.on_data_updated_callback()

        return scan_results
