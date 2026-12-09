import json
import os
import sys
import threading
from dataclasses import dataclass, field, asdict
from typing import List, Dict

# Khóa đồng bộ IPC toàn cục bảo vệ ống kết nối C-Extension MetaTrader5 chống xung đột đa luồng (LiveWorker / BacktestWorker / PingWorker)
MT5_IPC_LOCK = threading.RLock()

APP_BASE_DIR = (
    os.path.dirname(os.path.abspath(sys.executable))
    if getattr(sys, "frozen", False)
    else os.path.dirname(os.path.abspath(__file__))
)
CONFIG_FILE = os.path.join(APP_BASE_DIR, "bot_config.json")


# ==================== DANH SÁCH 7 PHƯƠNG PHÁP TINH HOA ĐÃ KIỂM ĐỊNH LÃI DÀI HẠN (ĐÃ LOẠI BỎ CÁC PHƯƠNG ÁN ÂM TIỀN) ====================
STRATEGY_METHODS: Dict[str, str] = {
    "AI_SUPER_SYNTHESIS": "👑 0. SIÊU PHƯƠNG PHÁP TỔNG HỢP AI (Học Mô Hình Nến & Chỉ Số Kỹ Thuật Chuẩn Acc Real)",
    "TREND_PULLBACK_EMA": "🌊 1. Multi-TF EMA Trend Pullback (Thuận Xu Hướng Đợi Sóng Hồi EMA 21/50 — Bền Vững Nhất)",
    "SCALP_EMA_RIBBON_M5": "🔥 2. Fast EMA 9/21/50 Ribbon Scalper (Bắt Sóng Hồi Nhanh M1/M5/M15 — Lợi Nhuận Cao)",
    "TURBO_MULTI_WAVE_SCALPER": "🚀 3. Turbo Multi-Wave Scalper (Đa Sóng Hội Tụ — Tần Suất Tốt)",
    "VOLATILITY_BREAKOUT": "💥 4. Volatility Breakout & Donchian 16 (Đột Phá Kênh Giá 16 Nến — Profit Factor Cao)",
    "MICRO_BREAKOUT_M1_M5": "⚡ 5. Micro-Channel Breakout 8 Nến (Đột Phá Vi Mô Có Xác Nhận Xung Lực)",
    "BB_RSI_SNIPER_SCALP": "🎯 6. Bollinger & RSI Sniper Scalper (Bắn Tỉa Biên BB Thuận Xu Hướng — DD Thấp)",
}

# Các phương pháp chuyên đánh khung nhỏ / tần suất cao (M1, M5, M15)
HIGH_FREQ_METHODS = {
    "AI_SUPER_SYNTHESIS",
    "TURBO_MULTI_WAVE_SCALPER",
    "SCALP_EMA_RIBBON_M5",
    "MICRO_BREAKOUT_M1_M5",
    "BB_RSI_SNIPER_SCALP",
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
    "AUTO": "🤖 Tự Động Chuẩn Acc Real (Chưa biết chọn khung nào ➔ Để AI tự chọn M5/M15/H1)",
    "M1": "🔥 Nến M1 (1 Phút — Nhiễu Spread cao, chỉ dùng kiểm thử mô hình ngắn)",
    "M5": "⚡ Nến M5 (5 Phút — Bắt sóng nhanh Lợi Nhuận Cao, Lịch sử ~10 Tháng)",
    "M15": "📊 Nến M15 (15 Phút — Chuẩn Acc Real Bền Vững Nhất, Lịch sử ~2 Năm)",
    "H1": "🏛️ Nến H1 (1 Giờ — Swing Vĩ Mô An Toàn Vốn Lớn 1 Năm ➔ 10 Năm)",
}

# ==================== ĐỘ NHẠY TÍN HIỆU THỰC CHIẾN LIVE MT5 ====================
SENSITIVITY_MODES: Dict[str, str] = {
    "BALANCED_SNIPER": "⚖️ Cân Bằng Linh Hoạt (M15 + Đón Sóng Sớm M5 — Đề xuất)",
    "STRICT_SHIELD": "🛡️ Khắt Khe Giữ Vốn (M15/H1 Chuẩn Quỹ — Ít lệnh, Siêu chắc)",
    "ACTIVE_WAVE": "⚡ Năng Động Cao Tần (Ưu Tiên Nến M5 — Nhiều cơ hội)",
}

# ==================== HỆ THỐNG TỰ ĐỘNG NHẬN DIỆN QUỸ PROP FIRM & SÀN MT5 + BỘ LUẬT BẢO VỆ ====================
STANDARD_PROP_ACCOUNT_SIZES = (
    2500.0,
    5000.0,
    6000.0,
    10000.0,
    15000.0,
    20000.0,
    25000.0,
    50000.0,
    60000.0,
    100000.0,
    200000.0,
    300000.0,
    400000.0,
)

PROP_FIRM_PROFILES: Dict[str, Dict] = {
    "AUTO_DETECT": {
        "label": "🤖 Tự Động Nhận Diện Từ MT5 (Tự biết Quỹ Prop Firm hay Sàn Cá Nhân)",
        "short_name": "Tự Động Nhận Diện MT5",
        "is_prop_firm": False,
    },
    "PROP_FTMO": {
        "label": "🏆 Quỹ FTMO (Daily 5% ➔ Phanh 3.8% | Max 10% ➔ Phanh 8.0% | Khóa Tin ±15p)",
        "short_name": "Quỹ FTMO",
        "is_prop_firm": True,
        "dd_type": "STATIC",
        "firm_daily_dd": 5.0,
        "safe_daily_dd": 3.8,
        "firm_total_dd": 10.0,
        "safe_total_dd": 8.0,
        "risk_pct": 0.55,
        "max_open_trades": 2,
        "max_open_risk_pct": 1.4,
        "profit_target_pct": 10.0,
        "lock_on_target": True,
        "consistency_day_pct": 0.0,
        "news_mins": 15,
        "no_weekend_hold": True,
        "min_hold_sec": 60,
        "be_trigger_r": 0.90,
        "trail_trigger_r": 1.35,
        "entry_tf": "M15",
        "keywords": ("FTMO",),
    },
    "PROP_THE5ERS": {
        "label": "🏛️ Quỹ The5ers — FivePercentOnline (Daily 5% ➔ Phanh 3.7% | Max 10% | Target 8%)",
        "short_name": "Quỹ The5ers (5%ers)",
        "is_prop_firm": True,
        "dd_type": "STATIC",
        "firm_daily_dd": 5.0,
        "safe_daily_dd": 3.7,
        "firm_total_dd": 10.0,
        "safe_total_dd": 8.0,
        "risk_pct": 0.55,
        "max_open_trades": 2,
        "max_open_risk_pct": 1.4,
        "profit_target_pct": 8.0,
        "lock_on_target": True,
        "consistency_day_pct": 0.0,
        "news_mins": 12,
        "no_weekend_hold": False,
        "min_hold_sec": 60,
        "be_trigger_r": 0.90,
        "trail_trigger_r": 1.35,
        "entry_tf": "M15",
        "keywords": ("FIVEPERCENT", "THE5ERS", "5ERS", "FIVE PERCENT"),
    },
    "PROP_FUNDEDNEXT": {
        "label": "🌟 Quỹ FundedNext — Stellar (Daily 5% ➔ Phanh 3.5% | Max 10% | Khóa Tin ±15p)",
        "short_name": "Quỹ FundedNext",
        "is_prop_firm": True,
        "dd_type": "STATIC",
        "firm_daily_dd": 5.0,
        "safe_daily_dd": 3.5,
        "firm_total_dd": 10.0,
        "safe_total_dd": 7.8,
        "risk_pct": 0.50,
        "max_open_trades": 2,
        "max_open_risk_pct": 1.3,
        "profit_target_pct": 8.0,
        "lock_on_target": True,
        "consistency_day_pct": 0.0,
        "news_mins": 15,
        "no_weekend_hold": False,
        "min_hold_sec": 90,
        "be_trigger_r": 0.90,
        "trail_trigger_r": 1.35,
        "entry_tf": "M15",
        "keywords": ("FUNDEDNEXT", "GROWTHNEXT"),
    },
    "PROP_FUNDINGPIPS": {
        "label": "💧 Quỹ Funding Pips (Daily 5% ➔ Phanh 3.6% | Max 10% | Chống Scalp < 120s)",
        "short_name": "Quỹ Funding Pips",
        "is_prop_firm": True,
        "dd_type": "STATIC",
        "firm_daily_dd": 5.0,
        "safe_daily_dd": 3.6,
        "firm_total_dd": 10.0,
        "safe_total_dd": 8.0,
        "risk_pct": 0.50,
        "max_open_trades": 2,
        "max_open_risk_pct": 1.3,
        "profit_target_pct": 8.0,
        "lock_on_target": True,
        "consistency_day_pct": 0.0,
        "news_mins": 15,
        "no_weekend_hold": True,
        "min_hold_sec": 120,
        "be_trigger_r": 0.90,
        "trail_trigger_r": 1.35,
        "entry_tf": "M15",
        "keywords": ("FUNDINGPIPS", "FUNDING PIPS"),
    },
    "PROP_E8_MARKETS": {
        "label": "⚡ Quỹ E8 Markets / E8 Funding (Daily 5% ➔ Phanh 3.5% | Trailing/Max 8% ➔ Phanh 6.4%)",
        "short_name": "Quỹ E8 Markets",
        "is_prop_firm": True,
        "dd_type": "TRAILING",
        "firm_daily_dd": 5.0,
        "safe_daily_dd": 3.5,
        "firm_total_dd": 8.0,
        "safe_total_dd": 6.4,
        "risk_pct": 0.48,
        "max_open_trades": 2,
        "max_open_risk_pct": 1.2,
        "profit_target_pct": 8.0,
        "lock_on_target": True,
        "consistency_day_pct": 3.0,
        "news_mins": 15,
        "no_weekend_hold": False,
        "min_hold_sec": 60,
        "be_trigger_r": 0.90,
        "trail_trigger_r": 1.35,
        "entry_tf": "M15",
        "keywords": ("E8FUNDING", "E8MARKETS", "E8-SERVER", "E8 MARKETS"),
    },
    "PROP_ALPHA_CAPITAL": {
        "label": "🅰️ Quỹ Alpha Capital — ACG (Daily 5% ➔ Phanh 3.6% | Max 10% | Giữ Lệnh >= 140s)",
        "short_name": "Quỹ Alpha Capital (ACG)",
        "is_prop_firm": True,
        "dd_type": "STATIC",
        "firm_daily_dd": 5.0,
        "safe_daily_dd": 3.6,
        "firm_total_dd": 10.0,
        "safe_total_dd": 8.0,
        "risk_pct": 0.50,
        "max_open_trades": 2,
        "max_open_risk_pct": 1.3,
        "profit_target_pct": 8.0,
        "lock_on_target": True,
        "consistency_day_pct": 0.0,
        "news_mins": 15,
        "no_weekend_hold": False,
        "min_hold_sec": 140,
        "be_trigger_r": 0.90,
        "trail_trigger_r": 1.35,
        "entry_tf": "M15",
        "keywords": ("ALPHACAPITAL", "ACGMARKETS", "ALPHA CAPITAL", "ACG MARKETS"),
    },
    "PROP_TRAILING_STRICT": {
        "label": "🛡️ Quỹ Trailing / Instant (Maven / GoatFunded / WMT / Blueberry / TopTier — Daily 4%, Trailing 8%)",
        "short_name": "Quỹ Trailing / Instant",
        "is_prop_firm": True,
        "dd_type": "TRAILING",
        "firm_daily_dd": 4.0,
        "safe_daily_dd": 2.8,
        "firm_total_dd": 8.0,
        "safe_total_dd": 6.2,
        "risk_pct": 0.42,
        "max_open_trades": 2,
        "max_open_risk_pct": 1.0,
        "profit_target_pct": 8.0,
        "lock_on_target": True,
        "consistency_day_pct": 2.6,
        "news_mins": 15,
        "no_weekend_hold": True,
        "min_hold_sec": 120,
        "be_trigger_r": 0.88,
        "trail_trigger_r": 1.30,
        "entry_tf": "M15",
        "keywords": (
            "MAVEN",
            "GOATFUNDED",
            "GOAT FUNDED",
            "BLUEBERRYFUNDED",
            "INSTANTFUNDING",
            "INSTANT FUNDING",
            "TOPTIER",
            "MYFUNDEDFX",
            "TRUEFOREX",
            "WEMASTERTRADE",
            "CITYTRADERS",
            "AUDACITY",
            "LUXTRADING",
            "BRIGHTFUNDED",
            "FXIFY",
            "PIPFARM",
            "LARKFUNDING",
            "AQUAFUNDED",
            "THINKCAPITAL",
            "OANDAPROP",
        ),
    },
    "PERSONAL_EXNESS": {
        "label": "🟢 Sàn Exness Cá Nhân (Không giới hạn Luật Quỹ — Lãi Kép Tự Do & Gồng Trọn TP)",
        "short_name": "Sàn Exness Cá Nhân",
        "is_prop_firm": False,
        "dd_type": "STATIC",
        "firm_daily_dd": 100.0,
        "safe_daily_dd": 6.0,
        "firm_total_dd": 100.0,
        "safe_total_dd": 15.0,
        "risk_pct": 1.1,
        "max_open_trades": 3,
        "max_open_risk_pct": 4.0,
        "profit_target_pct": 0.0,
        "lock_on_target": False,
        "consistency_day_pct": 0.0,
        "news_mins": 25,
        "no_weekend_hold": False,
        "min_hold_sec": 0,
        "be_trigger_r": 1.02,
        "trail_trigger_r": 1.50,
        "entry_tf": "M15",
        "keywords": ("EXNESS",),
    },
    "PERSONAL_ECN_BROKER": {
        "label": "💹 Sàn ECN Cá Nhân (IC Markets / Pepperstone / Vantage / Tickmill / XM / HFM / FBS / Eightcap)",
        "short_name": "Sàn Forex/ECN Cá Nhân",
        "is_prop_firm": False,
        "dd_type": "STATIC",
        "firm_daily_dd": 100.0,
        "safe_daily_dd": 5.5,
        "firm_total_dd": 100.0,
        "safe_total_dd": 15.0,
        "risk_pct": 1.1,
        "max_open_trades": 3,
        "max_open_risk_pct": 4.0,
        "profit_target_pct": 0.0,
        "lock_on_target": False,
        "consistency_day_pct": 0.0,
        "news_mins": 25,
        "no_weekend_hold": False,
        "min_hold_sec": 0,
        "be_trigger_r": 1.02,
        "trail_trigger_r": 1.50,
        "entry_tf": "M15",
        "keywords": (
            "ICMARKETS",
            "IC MARKETS",
            "RAW TRADING",
            "PEPPERSTONE",
            "VANTAGE",
            "TICKMILL",
            "XMGLOBAL",
            "XM.COM",
            "HFM",
            "HFMARKETS",
            "FBS",
            "FXPRO",
            "EIGHTCAP",
            "THINKMARKETS",
            "FXTM",
            "OANDA",
            "AXI",
            "FPMARKETS",
            "FP MARKETS",
            "ROBOFOREX",
            "JUSTMARKETS",
            "LITEFINANCE",
            "OCTAFX",
            "ATFX",
            "MITRADE",
            "XTB",
            "PURPLETRADING",
        ),
    },
    "PROP_CUSTOM": {
        "label": "✍️ Tùy Chỉnh Luật Quỹ / Sàn Thủ Công (User Tự Cấu Hình 100% Thông Số)",
        "short_name": "Tùy Chỉnh Thủ Công",
        "is_prop_firm": True,
    },
}


def infer_prop_package_capital(balance: float) -> float:
    """
    Suy luận Vốn Gốc Gói Quỹ Cấp Ban Đầu (VD: $5,000, $10,000, $50,000, $100,000):
    Nếu tài khoản Quỹ đang lời/lỗ nhẹ (nằm trong biên ±11% quanh mốc gói Quỹ tiêu chuẩn),
    tự động ghim đúng Vốn Gốc Gói Quỹ để tính chuẩn vạch 10% Max Static Drawdown & 8–10% Target!
    """
    b = max(10.0, float(balance or 0.0))
    best_tier = None
    best_rel_diff = 999.0
    for tier in STANDARD_PROP_ACCOUNT_SIZES:
        rel = abs(b - tier) / tier
        if rel <= 0.11 and rel < best_rel_diff:
            best_rel_diff = rel
            best_tier = tier
    return round(best_tier if best_tier is not None else b, 2)


def detect_broker_or_prop_firm(
    server: str = "",
    company: str = "",
    account_name: str = "",
    terminal_path: str = "",
) -> Dict:
    """
    Tự động nhận diện chính xác MT5 đang mở thuộc Quỹ Cấp Vốn (Prop Firm) nào hay Sàn Cá Nhân nào
    dựa trên Server, Company, Tên Tài Khoản và Đường Dẫn Terminal MT5.
    """
    blob = " | ".join(
        str(x or "").upper() for x in (server, company, account_name, terminal_path)
    )
    srv_clean = str(server or "").strip()

    # 1. Quét ưu tiên các Quỹ Prop Firm trước (vì một số Quỹ dùng White-Label trên Eightcap/ThinkMarkets/Purple)
    prop_order = (
        "PROP_FTMO",
        "PROP_THE5ERS",
        "PROP_FUNDEDNEXT",
        "PROP_FUNDINGPIPS",
        "PROP_E8_MARKETS",
        "PROP_ALPHA_CAPITAL",
        "PROP_TRAILING_STRICT",
    )
    for p_key in prop_order:
        prof = PROP_FIRM_PROFILES[p_key]
        for kw in prof.get("keywords", ()):
            if kw in blob:
                return {
                    "profile_key": p_key,
                    "short_name": prof["short_name"],
                    "display_title": f"{prof['short_name']} ({srv_clean or kw})",
                    "is_prop_firm": True,
                    "matched_keyword": kw,
                }

    # 2. Nhận diện từ khóa chung của các Quỹ Prop Firm mới nổi (Server/Tên TK có chữ FUNDED, PROP, CHALLENGE, PHASE 1/2...)
    generic_prop_tokens = (
        "FUNDED",
        "FUNDING",
        "PROPFIRM",
        "PROP FIRM",
        "PROP-",
        "CHALLENGE",
        "VERIFICATION",
        "EVALUATION",
        "PHASE 1",
        "PHASE 2",
    )
    for tok in generic_prop_tokens:
        if tok in blob:
            prof = PROP_FIRM_PROFILES["PROP_FTMO"]
            return {
                "profile_key": "PROP_FTMO",
                "short_name": f"Quỹ Prop Firm ({srv_clean or tok})",
                "display_title": f"Quỹ Prop Firm Tự Nhận Diện ({srv_clean or company or tok})",
                "is_prop_firm": True,
                "matched_keyword": tok,
            }

    # 3. Quét các Sàn Cá Nhân (Exness, IC Markets, Pepperstone, Vantage, XM, Tickmill...)
    for b_key in ("PERSONAL_EXNESS", "PERSONAL_ECN_BROKER"):
        prof = PROP_FIRM_PROFILES[b_key]
        for kw in prof.get("keywords", ()):
            if kw in blob:
                broker_pretty = kw.title() if b_key == "PERSONAL_ECN_BROKER" else "Exness"
                return {
                    "profile_key": b_key,
                    "short_name": f"Sàn {broker_pretty} Cá Nhân",
                    "display_title": f"Sàn {broker_pretty} Cá Nhân ({srv_clean})" if srv_clean else f"Sàn {broker_pretty} Cá Nhân",
                    "is_prop_firm": False,
                    "matched_keyword": kw,
                }

    # 4. Mặc định an toàn nếu là máy chủ sàn lạ chưa có trong danh mục
    fallback_title = f"Sàn Cá Nhân ({srv_clean})" if srv_clean else "Tài Khoản Cá Nhân MT5"
    return {
        "profile_key": "PERSONAL_ECN_BROKER",
        "short_name": fallback_title,
        "display_title": fallback_title,
        "is_prop_firm": False,
        "matched_keyword": "DEFAULT_PERSONAL",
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

    # 8. Chế độ Trade Quỹ (Prop Firm Shield) & Tự Động Nhận Diện Sàn / Quỹ MT5 + Cấu Hình Tùy Chỉnh
    prop_firm_profile: str = "AUTO_DETECT"
    detected_broker_name: str = "Chưa kết nối MT5"
    is_prop_firm_account: bool = False
    prop_dd_type: str = "STATIC"  # "STATIC" (Từ vốn gốc quỹ) hoặc "TRAILING" (Trượt theo đỉnh Equity)
    prop_base_capital: float = 5000.0
    prop_firm_daily_limit_pct: float = 5.0
    prop_firm_total_limit_pct: float = 10.0
    prop_max_open_risk_pct: float = 1.5
    prop_profit_target_pct: float = 8.0
    prop_lock_on_target: bool = True
    prop_consistency_max_day_pct: float = 0.0
    prop_no_weekend_hold: bool = False
    prop_min_hold_sec: int = 0

    def apply_prop_firm_profile(
        self,
        profile_key: str,
        live_balance: float = 0.0,
        account_currency: str = "USD",
        detected_title: str = "",
    ) -> Dict:
        """
        Áp dụng bộ Luật Bảo Vệ Quỹ Prop Firm hoặc Sàn Cá Nhân (hỗ trợ cả Tự Động Nhận Diện & User Tự Cấu Hình).
        Khi `profile_key == "PROP_CUSTOM"`, giữ nguyên 100% thông số do người dùng tự thiết lập!
        """
        if detected_title:
            self.detected_broker_name = detected_title

        p_key = str(profile_key or "AUTO_DETECT").upper().strip()
        if p_key not in PROP_FIRM_PROFILES:
            p_key = "AUTO_DETECT"

        if p_key == "PROP_CUSTOM":
            self.prop_firm_profile = "PROP_CUSTOM"
            if self.is_prop_firm_account and self.prop_base_capital <= 0:
                self.prop_base_capital = infer_prop_package_capital(live_balance or self.initial_capital)
            self.max_overall_dd_pct = float(self.max_total_dd_pct)
            return {
                "applied_key": "PROP_CUSTOM",
                "is_prop_firm": bool(self.is_prop_firm_account),
                "title": self.detected_broker_name or "Tùy Chỉnh Thủ Công",
            }

        eff_key = p_key
        if p_key == "AUTO_DETECT":
            det = detect_broker_or_prop_firm(server=self.mt5_server, terminal_path=self.mt5_terminal_path)
            eff_key = det["profile_key"]
            if not detected_title and self.mt5_server:
                self.detected_broker_name = det["display_title"]

        prof = PROP_FIRM_PROFILES.get(eff_key, PROP_FIRM_PROFILES["PERSONAL_EXNESS"])
        is_prop = bool(prof.get("is_prop_firm", False))
        self.is_prop_firm_account = is_prop

        ref_bal = float(live_balance) if live_balance > 0 else float(self.initial_capital)
        cur_u = str(account_currency or "USD").upper()
        usd_bal = ref_bal / 100.0 if cur_u == "USC" else ref_bal

        if is_prop:
            pkg_cap = infer_prop_package_capital(usd_bal if usd_bal >= 500.0 else max(5000.0, usd_bal))
            self.prop_base_capital = pkg_cap
            if live_balance > 0:
                self.initial_capital = round(ref_bal, 2)
            self.account_mode = f"PROP_{eff_key.replace('PROP_', '')}"
            self.prop_dd_type = str(prof.get("dd_type", "STATIC"))
            self.prop_firm_daily_limit_pct = float(prof.get("firm_daily_dd", 5.0))
            self.max_daily_dd_pct = float(prof.get("safe_daily_dd", 3.7))
            self.prop_firm_total_limit_pct = float(prof.get("firm_total_dd", 10.0))
            self.max_total_dd_pct = float(prof.get("safe_total_dd", 8.0))
            self.max_overall_dd_pct = self.max_total_dd_pct
            self.close_all_on_daily_dd = True
            self.risk_per_trade_pct = float(prof.get("risk_pct", 0.55))
            self.max_open_trades = int(prof.get("max_open_trades", 2))
            self.prop_max_open_risk_pct = float(prof.get("max_open_risk_pct", 1.4))
            self.prop_profit_target_pct = float(prof.get("profit_target_pct", 8.0))
            self.prop_lock_on_target = bool(prof.get("lock_on_target", True))
            self.prop_consistency_max_day_pct = float(prof.get("consistency_day_pct", 0.0))
            news_m = int(prof.get("news_mins", 15))
            self.use_news_filter = True
            self.news_pause_before_mins = news_m
            self.news_pause_after_mins = news_m
            self.prop_no_weekend_hold = bool(prof.get("no_weekend_hold", False))
            self.prop_min_hold_sec = int(prof.get("min_hold_sec", 60))
            self.use_breakeven = True
            self.breakeven_trigger_r = float(prof.get("be_trigger_r", 0.90))
            self.use_trailing_stop = True
            self.trailing_trigger_r = float(prof.get("trail_trigger_r", 1.35))
            rec_tf = str(prof.get("entry_tf", "M15")).upper()
            self.entry_timeframe = rec_tf
            if self.backtest_tf_mode == "M1":
                self.backtest_tf_mode = rec_tf
            self.sensitivity_mode = "STRICT_SHIELD"
            self.strategy_profile_name = (
                f"🏛️ Chế Độ Trade Quỹ [{prof['short_name']} • Gói ${pkg_cap:,.0f}]: "
                f"Phanh Lỗ Ngày {self.max_daily_dd_pct}% (Quỹ {self.prop_firm_daily_limit_pct}%) | "
                f"Phanh Lỗ Tổng {self.max_total_dd_pct}% ({self.prop_dd_type} {self.prop_firm_total_limit_pct}%) | "
                f"Risk {self.risk_per_trade_pct}%/lệnh | Khóa Tin Đỏ ±{news_m}p"
            )
        else:
            self.prop_dd_type = "STATIC"
            self.prop_firm_daily_limit_pct = 100.0
            self.prop_firm_total_limit_pct = 100.0
            self.prop_profit_target_pct = 0.0
            self.prop_lock_on_target = False
            self.prop_consistency_max_day_pct = 0.0
            self.prop_no_weekend_hold = False
            self.prop_min_hold_sec = 0
            self.prop_max_open_risk_pct = 4.5
            self.news_pause_before_mins = int(prof.get("news_mins", 25))
            self.news_pause_after_mins = int(prof.get("news_mins", 25))
            self.adapt_strategy_to_capital(ref_bal, account_currency=cur_u, respect_prop_guard=False)

        return {
            "applied_key": eff_key,
            "is_prop_firm": is_prop,
            "title": self.detected_broker_name or prof.get("short_name", eff_key),
        }

    def adapt_strategy_to_capital(
        self,
        capital: float,
        account_currency: str = "USD",
        respect_prop_guard: bool = True,
    ) -> str:
        """
        Tự động thiết lập Chiến Thuật Thực Chiến Cho Tài Khoản Thật (Real Account Prescription)
        dựa trên số vốn thực tế đọc từ MT5 (hỗ trợ cả USD chuẩn và USC Cent).
        Nếu đang ở Chế Độ Trade Quỹ (`is_prop_firm_account=True` và `respect_prop_guard=True`),
        giữ nguyên toàn bộ Luật Bảo Vệ Quỹ (Daily DD, Max DD, Risk %, Target) để không bao giờ phạm luật Quỹ!
        """
        raw_cap = max(10.0, float(capital))
        cur_u = str(account_currency or "USD").strip().upper()
        cap = raw_cap / 100.0 if cur_u == "USC" else raw_cap
        self.initial_capital = round(raw_cap, 2)
        if respect_prop_guard and self.is_prop_firm_account:
            if self.prop_firm_profile != "PROP_CUSTOM":
                self.prop_base_capital = infer_prop_package_capital(cap)
            return self.strategy_profile_name
        cap_lbl = f"{raw_cap:,.0f} USC (~${cap:,.0f})" if cur_u == "USC" else f"${cap:,.0f}"

        if cap < 150.0:
            # BẬC 1: VỐN NHỎ ($10 - $149) -> Ưu tiên sống sót, khung M15 chuẩn, chống spread & rủi ro sàn
            self.account_mode = "REAL_MICRO_SNIPER"
            self.strategy_profile_name = (
                f"🛡️ Acc Real Vốn Nhỏ ({cap_lbl} — Micro Survival): Khung M15 Chống Spread | "
                f"Đi Lot Min/Lãi Kép (Risk 1.5%) | Tối đa 2 Lệnh | Lọc AI >= 74 | R:R 1:2.0 & Khóa BE +0.95R"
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
            self.breakeven_trigger_r = 0.95
            self.trailing_trigger_r = 1.40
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
            self.trailing_trigger_r = 1.45
            self.max_spread_pips = 2.5

        elif cap < 2000.0:
            # BẬC 3: VỐN TIÊU CHUẨN ($500 - $1,999, VD $1,000) -> Đa chiến thuật lãi kép bền vững M15/H1
            self.account_mode = "REAL_STANDARD_QUANT"
            self.strategy_profile_name = (
                f"📈 Acc Real Tiêu Chuẩn ({cap_lbl} — Quant Compound): Đa Sóng M15 + H1 Trend | "
                f"Lãi Kép 1.2%/Lệnh | Tối đa 3 Lệnh | Lọc AI >= 72 | Gồng Trọn TP R:R 1:2.1 & BE +1.05R"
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
            self.trailing_trigger_r = 1.50
            self.max_spread_pips = 2.5

        else:
            # BẬC 4: VỐN LỚN CÁ NHÂN (>= $2,000) -> Quản trị rủi ro chuẩn tổ chức trên M15/H1, gồng trọn sóng TP
            self.account_mode = "REAL_INSTITUTIONAL_SHIELD"
            self.strategy_profile_name = (
                f"🏛️ Acc Real Vốn Lớn ({cap_lbl} — Institutional Growth): Khung M15/H1 Chuẩn | "
                f"Rủi Ro 0.90%/Lệnh | Tối đa 3 Lệnh | Lọc AI >= 74 | Gồng TP R:R 1:2.1 & BE +1.05R"
            )
            self.target_capital = round(raw_cap * 1.5, 2)
            self.sensitivity_mode = "BALANCED_SNIPER"
            self.entry_timeframe = "M15"
            self.backtest_tf_mode = "M15"
            self.risk_per_trade_pct = 0.90
            self.max_daily_dd_pct = 4.5
            self.max_overall_dd_pct = 10.0
            self.max_total_dd_pct = 10.0
            self.max_open_trades = 3
            self.min_confluence_score = 74
            self.atr_sl_multiplier = 1.50
            self.rr_ratio = 2.10
            self.min_sl_pips = 10.0
            self.max_sl_pips = 40.0
            self.breakeven_trigger_r = 1.05
            self.trailing_trigger_r = 1.55
            self.max_spread_pips = 2.2

        return self.strategy_profile_name

    def get_real_account_prescription(self) -> Dict[str, str]:
        """Trả về bản thiết kế chiến thuật chi tiết cho Tài Khoản Cá Nhân hoặc Tài Khoản Quỹ (Prop Firm)"""
        if self.is_prop_firm_account:
            pkg = float(self.prop_base_capital or self.initial_capital)
            firm_lbl = self.detected_broker_name if self.detected_broker_name and self.detected_broker_name != "Chưa kết nối MT5" else PROP_FIRM_PROFILES.get(self.prop_firm_profile, {}).get("short_name", "Quỹ Prop Firm")
            tgt_txt = f" | Khóa Target Pass +{self.prop_profit_target_pct:.1f}%" if self.prop_profit_target_pct > 0 else ""
            wk_txt = " | Đóng trước Cuối Tuần" if self.prop_no_weekend_hold else ""
            hold_txt = f" | Giữ >= {self.prop_min_hold_sec}s" if self.prop_min_hold_sec > 0 else ""
            return {
                "tier_title": f"🏛️ CHẾ ĐỘ TRADE QUỸ [{firm_lbl.upper()} • GÓI ${pkg:,.0f} — {self.prop_dd_type} DD]",
                "timeframe_rule": f"Khung {self.entry_timeframe} Chuẩn Quỹ + Khóa Tin Đỏ ±{self.news_pause_before_mins}p{wk_txt}{hold_txt}",
                "lot_rule": (
                    f"Risk {self.risk_per_trade_pct:.2f}%/lệnh (Tổng mở <= {self.prop_max_open_risk_pct:.1f}%) • "
                    f"Phanh Ngày {self.max_daily_dd_pct:.1f}%/{self.prop_firm_daily_limit_pct:.1f}% • "
                    f"Phanh Tổng {self.max_total_dd_pct:.1f}%/{self.prop_firm_total_limit_pct:.1f}%{tgt_txt}"
                ),
                "sl_tp_rule": f"SL {self.atr_sl_multiplier}x ATR | TP 1:{self.rr_ratio}R | Khóa BE +{self.breakeven_trigger_r}R & Trailing +{self.trailing_trigger_r}R",
                "ai_filter_rule": "Lá chắn AI 18D + VSA + ICT-B2 ưu tiên bảo vệ đường Equity mượt, cấm nhồi lệnh vi phạm luật Quỹ",
                "pair_advice": "Danh mục thanh khoản cao Spread mỏng chuẩn Prop Firm (FTMO, The5ers, FundedNext, FundingPips, E8, ACG).",
            }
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
                inst = cls(**filtered)
                if inst.strategy_method not in STRATEGY_METHODS:
                    inst.strategy_method = "AI_SUPER_SYNTHESIS"
                return inst
            except Exception:
                pass
        cfg = cls()
        cfg.adapt_strategy_to_capital(cfg.initial_capital)
        cfg.save(path)
        return cfg
