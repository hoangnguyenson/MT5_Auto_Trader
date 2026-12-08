import json
import os
from dataclasses import dataclass, field, asdict
from typing import List, Dict

CONFIG_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "bot_config.json")


# ==================== DANH SÁCH PHƯƠNG PHÁP GIAO DỊCH ĐỊNH LƯỢNG & SIÊU PHƯƠNG PHÁP TỔNG HỢP AI ====================
STRATEGY_METHODS: Dict[str, str] = {
    "AI_SUPER_SYNTHESIS": "👑 0. SIÊU PHƯƠNG PHÁP TỔNG HỢP AI (Học Mô Hình Nến & Chỉ Số Kỹ Thuật Chuẩn Acc Real)",
    "TURBO_MULTI_WAVE_SCALPER": "🚀 1. Turbo Multi-Wave Scalper M1/M5/M15 (Đa Sóng Cao Tần — Nhiều Lệnh)",
    "SCALP_EMA_RIBBON_M5": "🔥 2. Fast EMA 9/21/50 Ribbon Scalper (Bắt Sóng Hồi Nhanh M1/M5/M15)",
    "MICRO_BREAKOUT_M1_M5": "⚡ 3. Micro-Channel Breakout 8 Nến (Đột Phá Vi Mô Có Xác Nhận Xung Lực)",
    "BB_RSI_SNIPER_SCALP": "🎯 4. Bollinger & RSI Sniper Scalper (Bắn Tỉa Biên BB & Quá Mua/Bán)",
    "HYBRID_AI_ENSEMBLE": "🧠 5. Hybrid AI Quant Ensemble (Tổng Hợp Chuyên Biệt Theo Cặp Tiền)",
    "SMC_ICT_LIQUIDITY": "💎 6. SMC / ICT Liquidity Sweep (Quét Thanh Khoản & Rút Chân Đảo Chiều)",
    "TREND_PULLBACK_EMA": "🌊 7. Multi-TF EMA Trend Pullback (Thuận Xu Hướng Đợi Sóng Hồi EMA 21/50)",
    "VOLATILITY_BREAKOUT": "💥 8. Volatility Breakout & Donchian 16 (Đột Phá Kênh Giá 16 Nến & Nén BB)",
    "MACD_RSI_MOMENTUM": "📈 9. Momentum Matrix MACD + RSI + ADX (Xung Lực Đa Tầng Tăng Tốc)",
    "MEAN_REVERSION_BB": "🔄 10. Extreme Mean Reversion BB + RSI (Đảo Chiều Quá Mua / Quá Bán Cực Đại)",
    "PRICE_ACTION_SNIPER": "🕯️ 11. Pure Price Action & Structure Sniper (Pin Bar / Engulfing / Fakey + Cản Swing)",
}

# Các phương pháp chuyên đánh khung nhỏ / tần suất cao (M1, M5, M15)
HIGH_FREQ_METHODS = {
    "AI_SUPER_SYNTHESIS",
    "TURBO_MULTI_WAVE_SCALPER",
    "SCALP_EMA_RIBBON_M5",
    "MICRO_BREAKOUT_M1_M5",
    "BB_RSI_SNIPER_SCALP",
    "PRICE_ACTION_SNIPER",
}

# ==================== DANH SÁCH MỐC THỜI GIAN BACKTEST (ĐẦY ĐỦ TỪ 1 NGÀY ĐẾN 10 NĂM) ====================
BACKTEST_HORIZONS = [
    (1, "1 Ngày (24 Giờ — Kiểm tra mô hình ngắn hạn)"),
    (3, "3 Ngày (72 Giờ — Ngắn hạn)"),
    (7, "1 Tuần (7 Ngày — Chu kỳ 1 Tuần)"),
    (14, "2 Tuần (14 Ngày — Chu kỳ 2 Tuần)"),
    (21, "3 Tuần (21 Ngày — Chu kỳ 3 Tuần)"),
    (30, "1 Tháng (30 Ngày — Chu kỳ 1 Tháng Chuẩn)"),
    (60, "2 Tháng (60 Ngày — Chu kỳ 2 Tháng)"),
    (90, "3 Tháng (90 Ngày — 1 Quý)"),
    (120, "4 Tháng (120 Ngày — Chu kỳ 4 Tháng)"),
    (180, "6 Tháng (180 Ngày — Nửa Năm)"),
    (270, "9 Tháng (270 Ngày — 3 Quý)"),
    (365, "1 Năm (365 Ngày — Chu kỳ 1 Năm Chuẩn)"),
    (545, "1.5 Năm (545 Ngày — 18 Tháng)"),
    (730, "2 Năm (730 Ngày — Chu kỳ 2 Năm)"),
    (1095, "3 Năm (1095 Ngày — Chu kỳ 3 Năm)"),
    (1460, "4 Năm (1460 Ngày — Chu kỳ 4 Năm)"),
    (1825, "5 Năm (1825 Ngày — Chu kỳ 5 Năm Dài Hạn)"),
    (2555, "7 Năm (2555 Ngày — Chu kỳ 7 Năm Dài Hạn)"),
    (3650, "10 Năm (3650 Ngày — Chu kỳ Thập Kỷ 10 Năm)"),
]

# ==================== LỰA CHỌN KHUNG NẾN VÀO LỆNH KHI BACKTEST ====================
BACKTEST_TIMEFRAMES: Dict[str, str] = {
    "AUTO": "⚡ Tự Động Theo Vốn Acc Real (M15/H1 Chống Nhiễu Spread, Nhiều Năm dùng H1)",
    "M1": "🔥 Nến M1 (1 Phút — Rất Nhiều Lệnh, Chỉ nên dùng huấn luyện mô hình nến)",
    "M5": "⚡ Nến M5 (5 Phút — Scalping Cao Tần, Lịch sử ~10 Tháng / 60k nến)",
    "M15": "📊 Nến M15 (15 Phút — Khuyên Dùng Cho Acc Real, Lịch sử ~2 Năm / 50k nến)",
    "H1": "🏛️ Nến H1 (1 Giờ — Swing Bền Vững 1 Năm ➔ 10 Năm / 60k nến)",
}

# ==================== ĐỘ NHẠY TÍN HIỆU THỰC CHIẾN LIVE MT5 ====================
SENSITIVITY_MODES: Dict[str, str] = {
    "BALANCED_SNIPER": "⚖️ Cân Bằng Linh Hoạt (M15 + Đón Sóng Sớm M5 — Đề xuất)",
    "STRICT_SHIELD": "🛡️ Khắt Khe Giữ Vốn (M15 Chuẩn — Ít lệnh, Siêu chắc)",
    "ACTIVE_WAVE": "⚡ Năng Động Cao Tần (Ưu Tiên Nến M5 — Nhiều cơ hội)",
}


# ==================== DANH MỤC CẶP TIỀN, VÀNG, CHỈ SỐ MỸ (NAS100, US500, US30) & CRYPTO ====================
# Thông số chuẩn hóa khớp thực tế với hợp đồng sàn Exness / IC Markets / FivePercentOnline (Không dùng hợp đồng _x100 rủi ro cao)
INSTRUMENT_CATALOG: Dict[str, Dict] = {
    "EURUSD": {
        "label": "EURUSD (Euro)",
        "category": "FOREX",
        "mt5_aliases": ["EURUSDm", "EURUSD", "EURUSDc", "EURUSD.a", "EURUSD.pro"],
        "yahoo": "EURUSD=X",
        "pip_size": 0.0001,
        "pip_val_per_lot": 10.0,
        "min_lot": 0.01,
        "typical_spread": 0.8,
        "max_spread": 2.2,
        "min_sl": 7.5,
        "sniper_min_sl": 5.2,
        "max_sl": 26.0,
        "min_capital": 30.0,
    },
    "GBPUSD": {
        "label": "GBPUSD (Bảng Anh)",
        "category": "FOREX",
        "mt5_aliases": ["GBPUSDm", "GBPUSD", "GBPUSDc", "GBPUSD.a", "GBPUSD.pro"],
        "yahoo": "GBPUSD=X",
        "pip_size": 0.0001,
        "pip_val_per_lot": 10.0,
        "min_lot": 0.01,
        "typical_spread": 1.0,
        "max_spread": 2.4,
        "min_sl": 7.5,
        "sniper_min_sl": 5.2,
        "max_sl": 28.0,
        "min_capital": 30.0,
    },
    "USDJPY": {
        "label": "USDJPY (Yên Nhật)",
        "category": "FOREX",
        "mt5_aliases": ["USDJPYm", "USDJPY", "USDJPYc", "USDJPY.a", "USDJPY.pro"],
        "yahoo": "JPY=X",
        "pip_size": 0.01,
        "pip_val_per_lot": 6.5,
        "min_lot": 0.01,
        "typical_spread": 1.0,
        "max_spread": 2.4,
        "min_sl": 8.0,
        "sniper_min_sl": 5.5,
        "max_sl": 28.0,
        "min_capital": 30.0,
    },
    "AUDUSD": {
        "label": "AUDUSD (Đô Úc)",
        "category": "FOREX",
        "mt5_aliases": ["AUDUSDm", "AUDUSD", "AUDUSDc", "AUDUSD.a", "AUDUSD.pro"],
        "yahoo": "AUDUSD=X",
        "pip_size": 0.0001,
        "pip_val_per_lot": 10.0,
        "min_lot": 0.01,
        "typical_spread": 0.9,
        "max_spread": 2.2,
        "min_sl": 7.5,
        "sniper_min_sl": 5.2,
        "max_sl": 24.0,
        "min_capital": 30.0,
    },
    "USDCAD": {
        "label": "USDCAD (Đô Canada)",
        "category": "FOREX",
        "mt5_aliases": ["USDCADm", "USDCAD", "USDCADc", "USDCAD.a", "USDCAD.pro"],
        "yahoo": "CAD=X",
        "pip_size": 0.0001,
        "pip_val_per_lot": 7.2,
        "min_lot": 0.01,
        "typical_spread": 1.1,
        "max_spread": 2.5,
        "min_sl": 7.5,
        "sniper_min_sl": 5.4,
        "max_sl": 26.0,
        "min_capital": 30.0,
    },
    "EURJPY": {
        "label": "EURJPY (Chéo Âu-Nhật)",
        "category": "FOREX",
        "mt5_aliases": ["EURJPYm", "EURJPY", "EURJPYc", "EURJPY.a"],
        "yahoo": "EURJPY=X",
        "pip_size": 0.01,
        "pip_val_per_lot": 6.5,
        "min_lot": 0.01,
        "typical_spread": 1.5,
        "max_spread": 3.0,
        "min_sl": 11.0,
        "sniper_min_sl": 7.8,
        "max_sl": 32.0,
        "min_capital": 50.0,
    },
    "GBPJPY": {
        "label": "GBPJPY (Sóng Mạnh)",
        "category": "FOREX",
        "mt5_aliases": ["GBPJPYm", "GBPJPY", "GBPJPYc", "GBPJPY.a"],
        "yahoo": "GBPJPY=X",
        "pip_size": 0.01,
        "pip_val_per_lot": 6.5,
        "min_lot": 0.01,
        "typical_spread": 1.8,
        "max_spread": 3.5,
        "min_sl": 12.5,
        "sniper_min_sl": 8.5,
        "max_sl": 36.0,
        "min_capital": 60.0,
    },
    "XAUUSD": {
        "label": "XAUUSD (Vàng)",
        "category": "GOLD",
        "mt5_aliases": ["XAUUSDm", "XAUUSD", "XAUUSDc", "XAUUSD.a", "GOLDm", "GOLD"],
        "yahoo": "GC=F",
        "pip_size": 0.1,
        "pip_val_per_lot": 10.0,
        "min_lot": 0.01,
        "typical_spread": 2.0,
        "max_spread": 3.5,
        "min_sl": 16.0,
        "sniper_min_sl": 9.5,
        "max_sl": 55.0,
        "min_capital": 50.0,
    },
    "US500": {
        "label": "US500 (S&P 500 — Êm)",
        "category": "INDEX",
        "mt5_aliases": ["US500m", "US500", "SPX500m", "SPX500", "SP500m", "SP500", "US500.cash"],
        "yahoo": "ES=F",
        "pip_size": 1.0,
        "pip_val_per_lot": 1.0,
        "min_lot": 0.14,
        "typical_spread": 0.45,
        "max_spread": 1.5,
        "min_sl": 6.0,
        "sniper_min_sl": 5.2,
        "max_sl": 28.0,
        "min_capital": 80.0,
    },
    "NAS100": {
        "label": "NAS100 (USTEC Tech 100)",
        "category": "INDEX",
        "mt5_aliases": ["USTECm", "USTEC", "NAS100m", "NAS100", "US100m", "US100", "NDX100", "USTEC.cash"],
        "yahoo": "NQ=F",
        "pip_size": 1.0,
        "pip_val_per_lot": 1.0,
        "min_lot": 0.05,
        "typical_spread": 1.2,
        "max_spread": 3.5,
        "min_sl": 22.0,
        "sniper_min_sl": 16.5,
        "max_sl": 115.0,
        "min_capital": 120.0,
    },
    "US30": {
        "label": "US30 (Dow Jones 30)",
        "category": "INDEX",
        "mt5_aliases": ["US30m", "US30", "DJ30m", "DJ30", "WS30m", "WS30", "US30.cash"],
        "yahoo": "YM=F",
        "pip_size": 1.0,
        "pip_val_per_lot": 1.0,
        "min_lot": 0.05,
        "typical_spread": 1.2,
        "max_spread": 4.0,
        "min_sl": 24.0,
        "sniper_min_sl": 17.5,
        "max_sl": 155.0,
        "min_capital": 180.0,
    },
    "USOIL": {
        "label": "USOIL (Dầu Thô WTI)",
        "category": "ENERGY",
        "mt5_aliases": ["USOILm", "USOIL", "XTIUSDm", "XTIUSD", "WTIm", "WTI"],
        "yahoo": "CL=F",
        "pip_size": 0.01,
        "pip_val_per_lot": 10.0,
        "min_lot": 0.01,
        "typical_spread": 1.6,
        "max_spread": 3.5,
        "min_sl": 18.0,
        "max_sl": 65.0,
        "min_capital": 120.0,
    },
    "BTCUSD": {
        "label": "BTCUSD (Bitcoin 24/7)",
        "category": "CRYPTO",
        "mt5_aliases": ["BTCUSDm", "BTCUSD", "BTCUSDc", "BTCUSD.a"],
        "yahoo": "BTC-USD",
        "pip_size": 1.0,
        "pip_val_per_lot": 1.0,
        "min_lot": 0.01,
        "typical_spread": 6.5,
        "max_spread": 22.0,
        "min_sl": 130.0,
        "max_sl": 680.0,
        "min_capital": 100.0,
    },
}


def normalize_canonical_symbol(raw_symbol: str) -> str:
    """Ánh xạ mọi tên mã sàn (VD: USTECm, SPX500m, EURUSDm) về mã chuẩn thống nhất (NAS100, US500, EURUSD...)"""
    s = (raw_symbol or "").strip().upper()
    if not s:
        return "EURUSD"
    if s in INSTRUMENT_CATALOG:
        return s
    for canon_key, spec in INSTRUMENT_CATALOG.items():
        for alias in spec["mt5_aliases"]:
            if s == alias.upper():
                return canon_key
    if "USTEC" in s or "NAS" in s or "US100" in s or "NDX" in s:
        return "NAS100"
    if "US500" in s or "SPX" in s or "SP500" in s:
        return "US500"
    if "US30" in s or "DJ30" in s or "WS30" in s:
        return "US30"
    if "OIL" in s or "XTI" in s or "WTI" in s:
        return "USOIL"
    if "XAU" in s or "GOLD" in s:
        return "XAUUSD"
    if "BTC" in s:
        return "BTCUSD"
    stripped = s.rstrip("MC.")
    if stripped in INSTRUMENT_CATALOG:
        return stripped
    return stripped


def get_instrument_spec(symbol: str) -> Dict:
    """Lấy đầy đủ thông số chuẩn hóa của tài sản (Pip size, Min Lot sàn, SL floor/cap, Giá trị $/pip/lot)"""
    canon = normalize_canonical_symbol(symbol)
    if canon in INSTRUMENT_CATALOG:
        return INSTRUMENT_CATALOG[canon]
    is_jpy = "JPY" in canon
    return {
        "label": canon,
        "category": "FOREX",
        "mt5_aliases": [f"{canon}m", canon, f"{canon}c", f"{canon}.a"],
        "yahoo": f"{canon}=X",
        "pip_size": 0.01 if is_jpy else 0.0001,
        "pip_val_per_lot": 6.5 if is_jpy else 10.0,
        "min_lot": 0.01,
        "typical_spread": 1.2,
        "max_spread": 2.8,
        "min_sl": 10.0,
        "max_sl": 30.0,
        "min_capital": 40.0,
    }


@dataclass
class BotConfig:
    # 1. Thông tin kết nối MT5 (Để trống nếu muốn tự động bắt MT5 đang mở sẵn trên máy)
    mt5_login: int = 0
    mt5_password: str = ""
    mt5_server: str = ""
    mt5_Path: str = ""
    mt5_terminal_path: str = ""

    # 2. Chế độ vận hành & Chiến thuật thích ứng theo vốn cho Tài Khoản Thật (Real Account Capital-Adaptive Profile)
    account_mode: str = "REAL_MICRO_SNIPER"
    strategy_profile_name: str = (
        "🛡️ Acc Real Vốn Nhỏ ($50 - Micro Survival Sniper): Khung M15 Chống Spread, Đi 0.01 Lot An Toàn, Khóa BE Sớm +0.9R"
    )
    strategy_method: str = "AI_SUPER_SYNTHESIS"
    sensitivity_mode: str = "BALANCED_SNIPER"
    auto_trade_enabled: bool = False
    backtest_days: int = 30
    backtest_tf_mode: str = "M15"
    initial_capital: float = 50.0
    target_capital: float = 500.0

    # 3. Danh mục cặp tiền & chỉ số có Edge dương thực chiến cho tài khoản thật
    symbols: List[str] = field(
        default_factory=lambda: ["US500", "NAS100", "EURUSD", "USDCAD", "XAUUSD"]
    )
    magic_number: int = 20260711

    # 4. Quản lý vốn Thực Chiến Acc Real (Realistic Compounding) & Cầu chì bảo vệ
    risk_per_trade_pct: float = 1.5
    max_daily_dd_pct: float = 6.0
    max_total_dd_pct: float = 15.0
    max_overall_dd_pct: float = 15.0
    close_all_on_daily_dd: bool = True
    max_open_trades: int = 2
    max_trades_per_symbol: int = 1
    max_spread_pips: float = 2.2

    # 5. Thông số Chiến thuật Đa Khung Thời Gian (H1 Trend + M15/H1 Entry Chuẩn Acc Real)
    trend_timeframe: str = "H1"
    entry_timeframe: str = "M15"
    ema_fast: int = 21
    ema_mid: int = 50
    ema_slow: int = 200
    rsi_period: int = 14
    adx_period: int = 14
    adx_min_threshold: float = 20.0
    atr_period: int = 14
    atr_sl_multiplier: float = 1.45
    rr_ratio: int | float = 2.0
    min_sl_pips: float = 7.5
    max_sl_pips: float = 25.0
    min_confluence_score: int = 74

    # 6. Quản lý lệnh thông minh (Auto Break-Even & Trailing Stop khóa lợi nhuận)
    use_breakeven: bool = True
    breakeven_trigger_r: float = 0.95
    breakeven_lock_pips: float = 2.0
    use_trailing_stop: bool = True
    trailing_trigger_r: float = 1.45
    trailing_step_pips: float = 4.0

    # 7. Bộ lọc Khung giờ Vàng & Lá Chắn Tin Tức Mạnh (London & New York Session + News Guard)
    use_session_filter: bool = True
    use_news_filter: bool = True
    news_pause_before_mins: int = 30
    news_pause_after_mins: int = 30
    session_start_hour_vn: int = 13
    session_end_hour_vn: int = 23
    session_start_utc_hour: int = 6
    session_end_utc_hour: int = 21
    cooldown_minutes: int = 15
    scan_interval_sec: int = 5

    def adapt_strategy_to_capital(self, capital: float, account_currency: str = "USD") -> str:
        """
        Tự động thiết lập Chiến Thuật Thực Chiến Cho Tài Khoản Thật (Real Account Prescription)
        dựa trên số vốn thực tế đọc từ MT5 (hỗ trợ cả USD chuẩn và USC Cent):
        - Tự động chọn Khung Nến (M15/H1) không bị phí Spread sàn ăn mòn.
        - Tự động tính Rủi ro %/lệnh thực tế, Giới hạn số lệnh mở, Điểm hội tụ AI, SL/TP và mức Khóa Hòa Vốn.
        """
        raw_cap = max(10.0, float(capital))
        cur_u = str(account_currency or "USD").strip().upper()
        cap = raw_cap / 100.0 if cur_u == "USC" else raw_cap
        self.initial_capital = round(raw_cap, 2)
        cap_lbl = f"{raw_cap:,.0f} USC (~${cap:,.0f})" if cur_u == "USC" else f"${cap:,.0f}"

        if cap < 150.0:
            # BẬC 1: VỐN NHỎ ($10 - $149) -> Ưu tiên sống sót, khung M15 chuẩn, chống spread & rủi ro sàn
            self.account_mode = "REAL_MICRO_SNIPER"
            self.strategy_profile_name = (
                f"🛡️ Acc Real Vốn Nhỏ ({cap_lbl} — Micro Survival): Khung M15 Chống Spread | "
                f"Đi Lot Min/Lãi Kép (Risk 1.5%) | Tối đa 2 Lệnh | Lọc AI >= 74 | R:R 1:2.0 & Khóa BE Sớm +0.95R"
            )
            self.target_capital = round(raw_cap * 3.0, 2)
            self.sensitivity_mode = "BALANCED_SNIPER"
            self.entry_timeframe = "M15"
            self.backtest_tf_mode = "M15"
            self.risk_per_trade_pct = 1.5
            self.max_daily_dd_pct = 6.0
            self.max_overall_dd_pct = 15.0
            self.max_total_dd_pct = 15.0
            self.max_open_trades = 2
            self.min_confluence_score = 74
            self.atr_sl_multiplier = 1.45
            self.rr_ratio = 2.0
            self.min_sl_pips = 9.0
            self.max_sl_pips = 24.0
            self.breakeven_trigger_r = 0.85
            self.trailing_trigger_r = 1.15
            self.max_spread_pips = 2.2

        elif cap < 500.0:
            # BẬC 2: VỐN VỪA ($150 - $499) -> Tăng trưởng Intraday chuẩn trên M15, mở tối đa 3 lệnh
            self.account_mode = "REAL_INTRADAY_GROWTH"
            self.strategy_profile_name = (
                f"⚡ Acc Real Vốn Vừa ({cap_lbl} — Intraday Precision): Khung M15 + H1 Trend | "
                f"Lãi Kép An Toàn 1.4%/Lệnh | Tối đa 3 Lệnh | Lọc AI >= 73 | R:R 1:2.05 & BE +1.0R"
            )
            self.target_capital = round(raw_cap * 2.5, 2)
            self.sensitivity_mode = "BALANCED_SNIPER"
            self.entry_timeframe = "M15"
            self.backtest_tf_mode = "M15"
            self.risk_per_trade_pct = 1.4
            self.max_daily_dd_pct = 5.5
            self.max_overall_dd_pct = 12.0
            self.max_total_dd_pct = 12.0
            self.max_open_trades = 3
            self.min_confluence_score = 73
            self.atr_sl_multiplier = 1.50
            self.rr_ratio = 2.05
            self.min_sl_pips = 9.0
            self.max_sl_pips = 28.0
            self.breakeven_trigger_r = 1.00
            self.trailing_trigger_r = 1.35
            self.max_spread_pips = 2.5

        elif cap < 2000.0:
            # BẬC 3: VỐN TIÊU CHUẨN ($500 - $1,999, VD $1,000) -> Đa chiến thuật lãi kép bền vững M15/H1
            self.account_mode = "REAL_STANDARD_QUANT"
            self.strategy_profile_name = (
                f"📈 Acc Real Tiêu Chuẩn ({cap_lbl} — Quant Compound): Đa Sóng M15 + H1 Trend | "
                f"Lãi Kép 1.2%/Lệnh | Tối đa 3 Lệnh | Lọc AI >= 72 | Gồng Lời R:R 1:2.1 & BE +1.05R"
            )
            self.target_capital = round(raw_cap * 2.0, 2)
            self.sensitivity_mode = "BALANCED_SNIPER"
            self.entry_timeframe = "M15"
            self.backtest_tf_mode = "M15"
            self.risk_per_trade_pct = 1.2
            self.max_daily_dd_pct = 4.5
            self.max_overall_dd_pct = 10.0
            self.max_total_dd_pct = 10.0
            self.max_open_trades = 3
            self.min_confluence_score = 72
            self.atr_sl_multiplier = 1.50
            self.rr_ratio = 2.10
            self.min_sl_pips = 9.0
            self.max_sl_pips = 35.0
            self.breakeven_trigger_r = 1.05
            self.trailing_trigger_r = 1.45
            self.max_spread_pips = 2.5

        else:
            # BẬC 4: VỐN LỚN / QUỸ (>= $2,000) -> Quản trị rủi ro chuẩn tổ chức trên H1/M15
            self.account_mode = "REAL_INSTITUTIONAL_SHIELD"
            self.strategy_profile_name = (
                f"🏛️ Acc Real Vốn Lớn/Quỹ ({cap_lbl} — Institutional Shield): Khung H1/M15 Vĩ Mô | "
                f"Rủi Ro Thấp 0.80%/Lệnh | Tối đa 3 Lệnh | Lọc AI >= 74 | R:R 1:2.15 & Max DD Ngày 3.5%"
            )
            self.target_capital = round(raw_cap * 1.5, 2)
            self.sensitivity_mode = "STRICT_REAL"
            self.entry_timeframe = "H1"
            self.backtest_tf_mode = "H1"
            self.risk_per_trade_pct = 0.80
            self.max_daily_dd_pct = 3.5
            self.max_overall_dd_pct = 8.0
            self.max_total_dd_pct = 8.0
            self.max_open_trades = 3
            self.min_confluence_score = 74
            self.atr_sl_multiplier = 1.55
            self.rr_ratio = 2.15
            self.min_sl_pips = 12.0
            self.max_sl_pips = 45.0
            self.breakeven_trigger_r = 1.15
            self.trailing_trigger_r = 1.50
            self.max_spread_pips = 2.0

        return self.strategy_profile_name

    def get_real_account_prescription(self) -> Dict[str, str]:
        """Trả về bản thiết kế chiến thuật chi tiết cho Tài Khoản Thật dựa trên mức vốn hiện tại"""
        cap = float(self.initial_capital)
        if cap < 150.0:
            return {
                "tier_title": f"🛡️ PHÁC ĐỒ ACC REAL VỐN NHỎ (${cap:,.0f} — MICRO SURVIVAL SNIPER)",
                "timeframe_rule": "Khung M15 Chủ Đạo + Đón Sóng Sớm M5 Thuận H1 (08:00 sáng ➔ 05:00 sáng VN)",
                "lot_rule": f"Đi chuẩn 0.01 Lot an toàn (Rủi ro ~{self.risk_per_trade_pct:.1f}%/lệnh), tối đa {self.max_open_trades} lệnh mở",
                "sl_tp_rule": f"SL linh hoạt {self.atr_sl_multiplier}x ATR (7.5–22p Forex) | Chốt lời 1:{self.rr_ratio}R | Khóa Hòa Vốn sớm ngay +{self.breakeven_trigger_r}R",
                "ai_filter_rule": "AI lọc bẫy chỉ số thực chiến (ADX, RSI, MACD, EMA) & tự động bắt nhịp M5 khi vàng/ngoại tệ nén chặt",
                "pair_advice": "Ưu tiên EURUSD, GBPUSD, USDJPY, USDCAD. XAUUSD tự động bắn tỉa M5 khi SL <= 36p (<= $3.60 rủi ro).",
            }
        elif cap < 500.0:
            return {
                "tier_title": f"⚡ PHÁC ĐỒ ACC REAL VỐN VỪA (${cap:,.0f} — INTRADAY PRECISION GROWTH)",
                "timeframe_rule": "Khung vào lệnh M15 + Xu hướng H1 (Cân bằng tối ưu giữa số lượng lệnh và độ chuẩn xác)",
                "lot_rule": f"Lãi kép thực tế {self.risk_per_trade_pct:.1f}%/lệnh (Half-Kelly), tối đa {self.max_open_trades} lệnh mở cùng lúc",
                "sl_tp_rule": f"SL {self.atr_sl_multiplier}x ATR (8–28 pips) | Chốt lời 1:{self.rr_ratio}R | Khóa Hòa Vốn tại +{self.breakeven_trigger_r}R & Trailing +{self.trailing_trigger_r}R",
                "ai_filter_rule": "AI đối chiếu Vector 8 chỉ số kỹ thuật để chặn các điểm Breakout giả (Bull/Bear Trap)",
                "pair_advice": "Giao dịch cả 4 cặp EURUSD, GBPUSD, USDJPY, XAUUSD trong phiên Âu - Mỹ (13:00 - 23:00 VN).",
            }
        elif cap < 2000.0:
            return {
                "tier_title": f"📈 PHÁC ĐỒ ACC REAL TIÊU CHUẨN (${cap:,.0f} — QUANT COMPOUND PORTFOLIO)",
                "timeframe_rule": "Khung vào lệnh M15 / H1 kết hợp lọc cấu trúc đa tầng",
                "lot_rule": f"Lãi kép bền vững {self.risk_per_trade_pct:.1f}%/lệnh, tối đa {self.max_open_trades} lệnh mở phân bổ đa cặp tiền",
                "sl_tp_rule": f"SL {self.atr_sl_multiplier}x ATR | Gồng lời 1:{self.rr_ratio}R | Khóa Hòa Vốn +{self.breakeven_trigger_r}R & Trailing +{self.trailing_trigger_r}R",
                "ai_filter_rule": "AI tự động phân bổ trọng số cao hơn cho các mô hình có Profit Factor > 1.5 qua nhiều năm",
                "pair_advice": "Đa dạng hóa toàn danh mục Forex Major & Gold, khóa bảo vệ lỗ ngày ở mức 4.5%.",
            }
        else:
            return {
                "tier_title": f"🏛️ PHÁC ĐỒ ACC REAL VỐN LỚN / QUỸ (${cap:,.0f} — INSTITUTIONAL SHIELD)",
                "timeframe_rule": "Khung H1 / M15 Swing Vĩ Mô (Miễn nhiễm hoàn toàn với trượt giá và giãn Spread ngắn hạn)",
                "lot_rule": f"Rủi ro bảo toàn vốn {self.risk_per_trade_pct:.2f}%/lệnh, giới hạn sụt giảm ngày tối đa {self.max_daily_dd_pct:.1f}%",
                "sl_tp_rule": f"SL rộng {self.atr_sl_multiplier}x ATR | Gồng sóng lớn 1:{self.rr_ratio}R | Khóa BE +{self.breakeven_trigger_r}R",
                "ai_filter_rule": "Chế độ lọc Institutional: Chỉ vào lệnh khi đồng thuận >= 2 mô hình định lượng và chỉ số vĩ mô thuận chiều",
                "pair_advice": "Phù hợp cho cả Tài khoản Cá nhân vốn lớn lẫn Tài khoản Quỹ (The5ers, FTMO).",
            }

    def apply_preset_compound_50(self):
        self.adapt_strategy_to_capital(50.0)

    def apply_preset_the5ers_5k(self):
        self.adapt_strategy_to_capital(5000.0)

    def save(self, path: str = CONFIG_FILE):
        with open(path, "w", encoding="utf-8") as f:
            json.dump(asdict(self), f, indent=4, ensure_ascii=False)

    @classmethod
    def load(cls, path: str = CONFIG_FILE) -> "BotConfig":
        if os.path.exists(path):
            try:
                with open(path, "r", encoding="utf-8") as f:
                    data = json.load(f)
                valid_keys = {k for k in cls.__dataclass_fields__.keys()}
                filtered = {k: v for k, v in data.items() if k in valid_keys}
                return cls(**filtered)
            except Exception:
                pass
        cfg = cls()
        cfg.adapt_strategy_to_capital(cfg.initial_capital)
        cfg.save(path)
        return cfg
