import numpy as np
import pandas as pd
from dataclasses import dataclass, field
from typing import List, Dict, Optional, Tuple


@dataclass
class SignalResult:
    symbol: str
    direction: str  # "BUY", "SELL", or "NEUTRAL"
    confluence_score: int  # 0 -> 100
    buy_score: int
    sell_score: int
    h1_trend: str  # "BULLISH", "BEARISH", "SIDEWAY"
    adx_value: float
    rsi_m15: float
    atr_pips: float
    sl_pips: float
    tp_pips: float
    entry_price: float
    sl_price: float
    tp_price: float
    reasons: List[str] = field(default_factory=list)
    sub_method: str = ""
    consensus_count: int = 1
    entry_tf: str = "M15"
    ema_stretch_atr: float = 0.8
    macd_accel: int = 1
    di_spread: float = 8.0
    body_ratio: float = 0.55
    vol_ratio: float = 1.0
    bar_money_flow: float = 0.0
    money_flow_8: float = 0.0
    opp_wick_ratio: float = 0.0
    pa_pattern: str = "NONE"
    swing_structure: str = "MIXED"
    dist_to_sr_pips: float = 99.0
    candle_story: str = ""
    candidate_direction: str = "BUY"
    passed_factors: List[str] = field(default_factory=list)
    failed_factors: List[str] = field(default_factory=list)
    indicator_snapshot: Dict = field(default_factory=dict)


def compute_ema(series: pd.Series, period: int) -> pd.Series:
    return series.ewm(span=period, adjust=False).mean()


def compute_rsi(series: pd.Series, period: int = 14) -> pd.Series:
    delta = series.diff()
    gain = delta.clip(lower=0.0)
    loss = -delta.clip(upper=0.0)
    avg_gain = gain.ewm(alpha=1.0 / period, min_periods=period, adjust=False).mean()
    avg_loss = loss.ewm(alpha=1.0 / period, min_periods=period, adjust=False).mean()
    rs = avg_gain / (avg_loss.replace(0, 1e-10))
    rsi = 100.0 - (100.0 / (1.0 + rs))
    return rsi.fillna(50.0)


def compute_macd(
    series: pd.Series, fast: int = 12, slow: int = 26, signal: int = 9
) -> Tuple[pd.Series, pd.Series, pd.Series]:
    ema_fast = compute_ema(series, fast)
    ema_slow = compute_ema(series, slow)
    macd_line = ema_fast - ema_slow
    signal_line = compute_ema(macd_line, signal)
    hist = macd_line - signal_line
    return macd_line, signal_line, hist


def compute_atr(df: pd.DataFrame, period: int = 14) -> pd.Series:
    high = df["high"]
    low = df["low"]
    close_prev = df["close"].shift(1)
    tr1 = high - low
    tr2 = (high - close_prev).abs()
    tr3 = (low - close_prev).abs()
    tr = np.maximum(tr1, np.maximum(tr2.fillna(0.0), tr3.fillna(0.0)))
    return tr.ewm(alpha=1.0 / period, min_periods=period, adjust=False).mean()


def compute_adx(
    df: pd.DataFrame, period: int = 14, precomputed_atr: Optional[pd.Series] = None
) -> Tuple[pd.Series, pd.Series, pd.Series]:
    high = df["high"]
    low = df["low"]
    up_move = high.diff()
    down_move = -low.diff()

    plus_dm = np.where((up_move > down_move) & (up_move > 0), up_move, 0.0)
    minus_dm = np.where((down_move > up_move) & (down_move > 0), down_move, 0.0)

    atr = (precomputed_atr if precomputed_atr is not None else compute_atr(df, period)).replace(0, 1e-10)
    plus_di = 100.0 * pd.Series(plus_dm, index=df.index).ewm(alpha=1.0 / period, adjust=False).mean() / atr
    minus_di = 100.0 * pd.Series(minus_dm, index=df.index).ewm(alpha=1.0 / period, adjust=False).mean() / atr

    dx = 100.0 * (plus_di - minus_di).abs() / (plus_di + minus_di).replace(0, 1e-10)
    adx = dx.ewm(alpha=1.0 / period, adjust=False).mean().fillna(15.0)
    return adx, plus_di.fillna(0.0), minus_di.fillna(0.0)


def compute_bollinger(
    series: pd.Series, period: int = 20, std_dev: float = 2.0
) -> Tuple[pd.Series, pd.Series, pd.Series]:
    mid = series.rolling(window=period).mean()
    std = series.rolling(window=period).std()
    upper = mid + std_dev * std
    lower = mid - std_dev * std
    return upper, mid, lower


def enrich_dataframe(df: pd.DataFrame) -> pd.DataFrame:
    """Tính toán toàn bộ hệ thống chỉ báo kỹ thuật và kênh giá trên DataFrame nến (Đồng nhất 100% giữa Backtest & Live)"""
    df = df.copy()
    df["ema9"] = compute_ema(df["close"], 9)
    df["ema21"] = compute_ema(df["close"], 21)
    df["ema50"] = compute_ema(df["close"], 50)
    df["ema200"] = compute_ema(df["close"], 200)
    df["rsi"] = compute_rsi(df["close"], 14)
    df["rsi_ma"] = compute_ema(df["rsi"], 9)
    df["macd"], df["macd_sig"], df["macd_hist"] = compute_macd(df["close"], 12, 26, 9)
    df["atr"] = compute_atr(df, 14)
    df["adx"], df["plus_di"], df["minus_di"] = compute_adx(df, 14, precomputed_atr=df["atr"])
    df["bb_upper"], df["bb_mid"], df["bb_lower"] = compute_bollinger(df["close"], 20, 2.0)

    # Kênh đỉnh/đáy 8, 10, 16 nến đồng nhất tuyệt đối giữa Backtest và Live
    df["hi8"] = df["high"].shift(1).rolling(8).max().bfill()
    df["lo8"] = df["low"].shift(1).rolling(8).min().bfill()
    df["hi10_prev"] = df["high"].shift(2).rolling(10).max().bfill()
    df["lo10_prev"] = df["low"].shift(2).rolling(10).min().bfill()
    df["hi16"] = df["high"].shift(1).rolling(16).max().bfill()
    df["lo16"] = df["low"].shift(1).rolling(16).min().bfill()

    # Phân tích Khối Lượng Giao Dịch (Tick Volume) & Dòng Tiền Tổ Chức (Smart Money Flow / VSA)
    vol_col = "tick_volume" if "tick_volume" in df.columns else ("volume" if "volume" in df.columns else None)
    if vol_col is not None:
        v_raw = pd.to_numeric(df[vol_col], errors="coerce").fillna(1.0).clip(lower=1.0)
        v_sma20 = v_raw.rolling(20, min_periods=3).mean().replace(0, 1.0).bfill()
        df["vol_ratio"] = (v_raw / v_sma20).clip(0.1, 6.0)
    else:
        df["vol_ratio"] = 1.0
    rng_v = (df["high"] - df["low"]).replace(0, 1e-8)
    clv_v = ((df["close"] - df["low"]) - (df["high"] - df["close"])) / rng_v
    body_dir_v = (df["close"] - df["open"]) / rng_v
    df["bar_mf"] = (0.55 * clv_v + 0.45 * body_dir_v) * df["vol_ratio"]
    df["mf_8"] = df["bar_mf"].rolling(8, min_periods=2).mean().fillna(0.0)
    return df


from config import get_instrument_spec, normalize_canonical_symbol


def get_pip_size(symbol: str, digits: int = 5) -> float:
    """Xác định giá trị 1 pip / 1 point chuẩn cho Forex, Vàng, Chỉ Số Mỹ (NAS100/USTEC, US500, US30), Dầu & Crypto"""
    s = symbol.upper()
    if any(k in s for k in ("USTEC", "NAS", "US100", "NDX", "US30", "DJ30", "WS30", "US500", "SPX", "SP500", "DE30", "DE40", "UK100", "JP225")):
        return 1.0
    if "BTC" in s or "ETH" in s:
        return 1.0
    if "OIL" in s or "XTI" in s or "WTI" in s:
        return 0.01
    if "JPY" in s:
        return 0.01
    if "XAU" in s or "GOLD" in s:
        return 0.1
    spec = get_instrument_spec(s)
    if spec and spec.get("pip_size"):
        return float(spec["pip_size"])
    if digits in (3, 5):
        return 10 ** (-(digits - 1))
    return 0.0001


def decode_candle_by_candle_story(df_tf: pd.DataFrame, target_dir: str) -> Tuple[str, List[str], int, str]:
    """
    Đọc câu chuyện chi tiết từng cây nến liên tiếp (Nến -4 ➔ Nến -3 ➔ Nến -2 ➔ Nến Kích Hoạt -1)
    kết hợp Nỗ lực (Tick Volume) vs Kết quả (Thân, Râu, Vị trí đóng cửa CLV):
    - Mỗi cây nến xuất ra 1 dấu hiệu cụ thể (Đẩy Xung Lực, Cạn Cung/Cầu No-Supply/No-Demand,
      Pin Bar Từ Chối, Nhấn Chìm Engulfing, Inside Nén Lực, Hấp Thụ Stopping Volume, Cao Trào Kiệt Sức).
    - Phát hiện chuỗi nến Vàng (+điểm) hoặc chuỗi bẫy Nỗ lực không Kết quả / Kiệt sức 3 nến (chặn lệnh).
    """
    if df_tf is None or len(df_tf) < 6:
        return "", [], 0, ""

    is_buy = str(target_dir).upper() == "BUY"
    bars = [df_tf.iloc[-5], df_tf.iloc[-4], df_tf.iloc[-3], df_tf.iloc[-2]]
    labels_idx = ["Nến[-4]", "Nến[-3]", "Nến[-2]", "Nến[-1·Kích hoạt]"]
    tags: List[str] = []
    codes: List[str] = []
    vols: List[float] = []
    atr_ratios: List[float] = []

    for idx_b, b in enumerate(bars):
        o_b, h_b, l_b, c_b = float(b["open"]), float(b["high"]), float(b["low"]), float(b["close"])
        atr_b = max(float(b.get("atr", 1e-6)), 1e-8)
        vol_b = float(b.get("vol_ratio", 1.0))
        rng_b = max(h_b - l_b, 1e-8)
        body_r = abs(c_b - o_b) / rng_b
        up_w = (h_b - max(o_b, c_b)) / rng_b
        dn_w = (min(o_b, c_b) - l_b) / rng_b
        atr_r = rng_b / atr_b
        bull_b = c_b >= o_b
        aligned = bull_b if is_buy else (not bull_b)
        fav_wick = dn_w if is_buy else up_w
        opp_wick = up_w if is_buy else dn_w

        prev_b = bars[idx_b - 1] if idx_b > 0 else df_tf.iloc[-6]
        o_prv, h_prv, l_prv, c_prv = float(prev_b["open"]), float(prev_b["high"]), float(prev_b["low"]), float(prev_b["close"])
        body_prv = abs(c_prv - o_prv)

        if h_b <= h_prv and l_b >= l_prv:
            code = "INSIDE_COMPRESSION"
            desc = f"Nén Inside Bar (Vol {vol_b:.2f}x)"
        elif (
            aligned
            and ((c_b > o_b and c_prv < o_prv and c_b >= o_prv) or (c_b < o_b and c_prv > o_prv and c_b <= o_prv))
            and body_r >= 0.48
            and abs(c_b - o_b) >= body_prv * 0.90
        ):
            code = "ENGULFING_SHIFT"
            desc = f"Nhấn chìm {'Tăng' if bull_b else 'Giảm'} (Thân {body_r*100:.0f}%, Vol {vol_b:.2f}x)"
        elif fav_wick >= 0.52 and opp_wick <= 0.26:
            code = "FAV_REJECTION_PIN"
            desc = f"Rút chân {'Đỡ giá' if is_buy else 'Xả đỉnh'} {fav_wick*100:.0f}% (Vol {vol_b:.2f}x)"
        elif opp_wick >= 0.45 and vol_b >= 1.15:
            code = "STOPPING_ABSORPTION"
            desc = f"Hấp thụ ngược chiều (Râu cản {opp_wick*100:.0f}%, Vol {vol_b:.2f}x)"
        elif vol_b >= 1.35 and body_r < 0.30 and atr_r < 0.70:
            code = "EFFORT_NO_RESULT"
            desc = f"Vol lớn {vol_b:.2f}x nhưng thân hẹp {body_r*100:.0f}% (Tường chặn ngầm)"
        elif (not aligned) and vol_b <= 0.85 and atr_r <= 0.90:
            code = "NO_SUPPLY_DEMAND_TEST"
            desc = f"Hồi {'Cạn Cung' if is_buy else 'Cạn Cầu'} (Vol thấp {vol_b:.2f}x ➔ Test thành công)"
        elif aligned and atr_r >= 1.90 and body_r >= 0.55:
            code = "CLIMAX_EXHAUSTION"
            desc = f"Nến rướn cao trào ({atr_r:.1f}x ATR, Vol {vol_b:.2f}x)"
        elif aligned and body_r >= 0.55 and opp_wick <= 0.22:
            code = "IMPULSE_DRIVE"
            desc = f"Đẩy {'Tăng' if bull_b else 'Giảm'} chủ động (Thân {body_r*100:.0f}%, Vol {vol_b:.2f}x)"
        elif body_r < 0.28:
            code = "INDECISION_DOJI"
            desc = f"Doji/Con xoay giằng co (Thân {body_r*100:.0f}%, Vol {vol_b:.2f}x)"
        else:
            code = "NORMAL_FLOW" if aligned else "COUNTER_PULLBACK"
            desc = f"Nến {'thuận' if aligned else 'hồi'} (Thân {body_r*100:.0f}%, Vol {vol_b:.2f}x)"

        codes.append(code)
        vols.append(vol_b)
        atr_ratios.append(atr_r)
        tags.append(f"{labels_idx[idx_b]}: {desc}")

    seq_bonus = 0
    seq_trap = ""
    c_trig = codes[-1]
    c_prev = codes[-2]
    c_prev2 = codes[-3]

    # Chuỗi nến Vàng (VSA + Price Action cổ điển):
    if c_trig in ("ENGULFING_SHIFT", "FAV_REJECTION_PIN", "IMPULSE_DRIVE") and (
        c_prev == "NO_SUPPLY_DEMAND_TEST" or c_prev2 == "NO_SUPPLY_DEMAND_TEST"
    ):
        seq_bonus = 4
    elif c_trig in ("ENGULFING_SHIFT", "IMPULSE_DRIVE") and c_prev == "INSIDE_COMPRESSION" and vols[-1] >= vols[-2] * 1.10:
        seq_bonus = 4
    elif c_trig in ("ENGULFING_SHIFT", "FAV_REJECTION_PIN") and vols[-1] >= 1.15:
        seq_bonus = 3

    # Chuỗi nến Bẫy nguy hiểm (Nỗ lực không kết quả / 3 nến rướn kiệt sức liên tiếp):
    if c_trig == "EFFORT_NO_RESULT":
        seq_trap = (
            f"Đọc Nến VSA Chặn {target_dir}: Nến kích hoạt nổ Volume lớn ({vols[-1]:.2f}x) nhưng thân hẹp không đi nổi (Tường hấp thụ ngầm)"
        )
    elif (
        codes[-3] in ("IMPULSE_DRIVE", "CLIMAX_EXHAUSTION")
        and codes[-2] in ("IMPULSE_DRIVE", "CLIMAX_EXHAUSTION")
        and c_trig == "CLIMAX_EXHAUSTION"
        and atr_ratios[-1] >= 1.75
    ):
        seq_trap = (
            f"Đọc Chuỗi Nến Chặn {target_dir}: 3 nến phóng liên tiếp kết thúc bằng nến Cao Trào Kiệt Sức ({atr_ratios[-1]:.1f}x ATR) — cấm đu đỉnh/đáy"
        )

    story_short = " ➔ ".join(tags[-3:])
    return story_short, tags, seq_bonus, seq_trap


def inspect_single_tf_candle_sign(df_tf: Optional[pd.DataFrame], tf_label: str, target_dir: str) -> Dict:
    """
    Soi dấu hiệu chi tiết từng cây nến trên MỌI khung thời gian (H4, H1, M30, M15, M5, M1):
    - Đọc cây nến vừa đóng (c = iloc[-2]), nến trước đó (p = iloc[-3], pp = iloc[-4]) + nhịp nến đang chạy (live = iloc[-1]).
    - Kết hợp Price Action (Pin Bar, Engulfing, Fakey/Inside, Marubozu, Doji) + VSA (Tick Volume & Hấp thụ râu).
    """
    if df_tf is None or len(df_tf) < 6:
        return {
            "tf": tf_label,
            "available": False,
            "state": "NEUTRAL",
            "code": "NO_DATA",
            "desc": f"{tf_label}: Chưa có dữ liệu nến",
            "short": f"{tf_label}: --",
        }

    is_buy = str(target_dir).upper() == "BUY"
    c = df_tf.iloc[-2]
    p = df_tf.iloc[-3]
    pp = df_tf.iloc[-4]
    live = df_tf.iloc[-1]

    o_c, h_c, l_c, c_c = float(c["open"]), float(c["high"]), float(c["low"]), float(c["close"])
    o_p, h_p, l_p, c_p = float(p["open"]), float(p["high"]), float(p["low"]), float(p["close"])
    h_pp, l_pp = float(pp["high"]), float(pp["low"])
    o_lv, h_lv, l_lv, c_lv = float(live["open"]), float(live["high"]), float(live["low"]), float(live["close"])

    if "atr" in df_tf.columns:
        atr_v = max(float(c["atr"]), 1e-8)
    else:
        atr_v = max(float((df_tf["high"].tail(15) - df_tf["low"].tail(15)).mean()), 1e-8)

    if "vol_ratio" in df_tf.columns:
        vol_b = float(c["vol_ratio"])
    elif "tick_volume" in df_tf.columns:
        tv = pd.to_numeric(df_tf["tick_volume"].iloc[-22:-1], errors="coerce").fillna(1.0)
        vol_b = float(tv.iloc[-1]) / max(1.0, float(tv.mean()))
    else:
        vol_b = 1.0

    rng_c = max(h_c - l_c, 1e-8)
    body_abs = abs(c_c - o_c)
    body_prv = abs(c_p - o_p)
    body_r = body_abs / rng_c
    up_w = (h_c - max(o_c, c_c)) / rng_c
    dn_w = (min(o_c, c_c) - l_c) / rng_c
    atr_r = rng_c / atr_v

    bull_c = c_c >= o_c
    aligned = bull_c if is_buy else (not bull_c)
    fav_wick = dn_w if is_buy else up_w
    opp_wick = up_w if is_buy else dn_w
    inside_prv = (h_p <= h_pp) and (l_p >= l_pp)

    bull_engulf = c_c > o_c and c_p < o_p and c_c >= o_p and body_r >= 0.48 and body_abs >= body_prv * 0.90
    bear_engulf = c_c < o_c and c_p > o_p and c_c <= o_p and body_r >= 0.48 and body_abs >= body_prv * 0.90
    engulf_align = bull_engulf if is_buy else bear_engulf
    engulf_oppose = bear_engulf if is_buy else bull_engulf

    pin_align = fav_wick >= 0.52 and opp_wick <= 0.26 and rng_c >= 0.45 * atr_v
    pin_oppose = opp_wick >= 0.52 and fav_wick <= 0.26 and rng_c >= 0.48 * atr_v

    fakey_align = inside_prv and ((c_c > h_p and c_c > o_c) if is_buy else (c_c < l_p and c_c < o_c)) and body_r >= 0.42
    fakey_oppose = inside_prv and ((c_c < l_p and c_c < o_c) if is_buy else (c_c > h_p and c_c > o_c)) and body_r >= 0.42

    if h_c <= h_p and l_c >= l_p:
        code = "INSIDE_COMPRESS"
        state = "NEUTRAL"
        label = f"Nén Inside Bar (Vol {vol_b:.2f}x)"
    elif engulf_align:
        code = "ENGULFING_ALIGN"
        state = "ALIGN"
        label = f"Nhấn chìm thuận ✅ (Thân {body_r*100:.0f}%, Vol {vol_b:.2f}x)"
    elif engulf_oppose:
        code = "ENGULFING_OPPOSE"
        state = "SEVERE_TRAP" if (atr_r >= 0.80 and vol_b >= 0.95) else "OPPOSE"
        label = f"Nhấn chìm ngược ⚠️ (Thân {body_r*100:.0f}%, Vol {vol_b:.2f}x)"
    elif pin_align:
        code = "PIN_BAR_ALIGN"
        state = "ALIGN"
        label = f"Pin Bar rút chân thuận ✅ ({fav_wick*100:.0f}%, Vol {vol_b:.2f}x)"
    elif pin_oppose:
        code = "PIN_BAR_OPPOSE"
        state = "SEVERE_TRAP" if atr_r >= 0.80 else "OPPOSE"
        label = f"Pin Bar từ chối ngược ⚠️ (Râu cản {opp_wick*100:.0f}%, Vol {vol_b:.2f}x)"
    elif fakey_align:
        code = "FAKEY_ALIGN"
        state = "ALIGN"
        label = f"Phá nén Fakey thuận ✅ (Vol {vol_b:.2f}x)"
    elif fakey_oppose:
        code = "FAKEY_OPPOSE"
        state = "SEVERE_TRAP" if atr_r >= 0.85 else "OPPOSE"
        label = f"Phá nén Fakey ngược ⚠️ (Vol {vol_b:.2f}x)"
    elif opp_wick >= 0.45 and vol_b >= 1.15:
        code = "STOPPING_ABSORB_OPPOSE"
        state = "OPPOSE"
        label = f"Hấp thụ ngược ⚠️ (Râu cản {opp_wick*100:.0f}%, Vol {vol_b:.2f}x)"
    elif vol_b >= 1.35 and body_r < 0.28 and atr_r < 0.72:
        code = "EFFORT_NO_RESULT"
        state = "OPPOSE"
        label = f"Vol cao {vol_b:.2f}x nhưng thân hẹp {body_r*100:.0f}% ⚠️"
    elif (not aligned) and vol_b <= 0.85 and atr_r <= 0.90:
        code = "NO_SUPPLY_TEST"
        state = "ALIGN"
        label = f"Hồi cạn {'cung' if is_buy else 'cầu'} ✅ (Vol {vol_b:.2f}x)"
    elif aligned and body_r >= 0.60 and opp_wick <= 0.22:
        code = "MARUBOZU_ALIGN"
        state = "ALIGN"
        label = f"Marubozu đẩy thuận ✅ (Thân {body_r*100:.0f}%, Vol {vol_b:.2f}x)"
    elif (not aligned) and body_r >= 0.60 and fav_wick <= 0.22:
        code = "MARUBOZU_OPPOSE"
        state = "SEVERE_TRAP" if (atr_r >= 1.15 and vol_b >= 1.10) else "OPPOSE"
        label = f"Marubozu xả ngược ⚠️ (Thân {body_r*100:.0f}%, Vol {vol_b:.2f}x)"
    elif body_r < 0.26:
        code = "INDECISION_DOJI"
        state = "NEUTRAL"
        label = f"Doji giằng co (Thân {body_r*100:.0f}%, Vol {vol_b:.2f}x)"
    elif aligned:
        code = "FLOW_ALIGN"
        state = "ALIGN"
        label = f"Nến thuận ✅ (Thân {body_r*100:.0f}%, Vol {vol_b:.2f}x)"
    else:
        code = "FLOW_OPPOSE"
        state = "OPPOSE" if (body_r >= 0.45 and vol_b >= 1.00) else "NEUTRAL"
        label = f"Nến ngược {'⚠️' if state == 'OPPOSE' else 'nhẹ'} (Thân {body_r*100:.0f}%, Vol {vol_b:.2f}x)"

    # Kiểm tra thêm cây nến ĐANG MỞ (live candle) nếu có lực giật mạnh bất thường
    rng_lv = max(h_lv - l_lv, 1e-8)
    lv_atr_r = rng_lv / atr_v
    lv_body_r = abs(c_lv - o_lv) / rng_lv
    lv_aligned = (c_lv >= o_lv) if is_buy else (c_lv <= o_lv)
    live_tag = ""
    if (not lv_aligned) and lv_atr_r >= 1.05 and lv_body_r >= 0.55:
        state = "SEVERE_TRAP" if tf_label in ("H4", "H1", "M15") else "OPPOSE"
        live_tag = f" [Nến đang mở giật ngược {lv_atr_r:.1f}x ATR ⚠️]"
    elif lv_aligned and lv_atr_r >= 0.45 and lv_body_r >= 0.50:
        if state == "NEUTRAL":
            state = "ALIGN"
        live_tag = " [Đang đẩy thuận]"

    return {
        "tf": tf_label,
        "available": True,
        "state": state,
        "code": code,
        "vol_ratio": round(vol_b, 2),
        "atr_ratio": round(atr_r, 2),
        "desc": f"[{tf_label}] {label}{live_tag}",
        "short": f"{tf_label}: {label}{live_tag}",
    }


def detect_active_micro_fvg_retest(
    df_micro: Optional[pd.DataFrame],
    direction: str,
    cur_price: float,
    atr_val: float,
) -> Dict:
    """
    Phát hiện vùng mất cân bằng giá vi mô ICT Fair Value Gap (3-Bar FVG: BISI cho BUY / SIBI cho SELL)
    và điểm cân bằng 50% Consequent Encroachment (CE) trên khung nhỏ M1/M5 chưa bị lấp phá vỡ,
    phục vụ Bắn Tỉa Sniper khi giá hồi về vùng FVG + EMA21.
    """
    out = {
        "in_retest": False,
        "has_recent_fvg": False,
        "fvg_low": 0.0,
        "fvg_high": 0.0,
        "ce_50": 0.0,
        "label": "",
    }
    if df_micro is None or len(df_micro) < 8 or cur_price <= 0:
        return out

    is_buy = str(direction).upper() == "BUY"
    eff_atr = max(float(atr_val), 1e-8)
    h = df_micro["high"].values
    l = df_micro["low"].values
    n = len(df_micro)
    start_k = n - 2
    stop_k = max(2, n - 13)

    for k in range(start_k, stop_k - 1, -1):
        if is_buy:
            gap_lo = float(h[k - 2])
            gap_hi = float(l[k])
            if (gap_hi - gap_lo) < 0.08 * eff_atr:
                continue
            # Kiểm tra các nến đóng sau đó chưa đâm thủng hủy vùng BISI FVG
            if (k + 1) <= (n - 2):
                after_min = float(np.min(l[k + 1 : n - 1]))
                if after_min < (gap_lo - 0.18 * eff_atr):
                    continue
            ce_50 = 0.5 * (gap_lo + gap_hi)
            out["has_recent_fvg"] = True
            out["fvg_low"] = gap_lo
            out["fvg_high"] = gap_hi
            out["ce_50"] = ce_50
            if (gap_lo - 0.25 * eff_atr) <= cur_price <= (gap_hi + 0.20 * eff_atr):
                out["in_retest"] = True
                out["label"] = f"BISI FVG (50% CE={ce_50:.5g})"
                return out
        else:
            gap_lo = float(h[k])
            gap_hi = float(l[k - 2])
            if (gap_hi - gap_lo) < 0.08 * eff_atr:
                continue
            if (k + 1) <= (n - 2):
                after_max = float(np.max(h[k + 1 : n - 1]))
                if after_max > (gap_hi + 0.18 * eff_atr):
                    continue
            ce_50 = 0.5 * (gap_lo + gap_hi)
            out["has_recent_fvg"] = True
            out["fvg_low"] = gap_lo
            out["fvg_high"] = gap_hi
            out["ce_50"] = ce_50
            if (gap_lo - 0.20 * eff_atr) <= cur_price <= (gap_hi + 0.25 * eff_atr):
                out["in_retest"] = True
                out["label"] = f"SIBI FVG (50% CE={ce_50:.5g})"
                return out

    return out


def compute_ict_b2_context(
    df_m15: Optional[pd.DataFrame],
    df_h1: Optional[pd.DataFrame],
    direction: str,
    entry_price: float,
    pip_size: float,
    spread_pips: float = 1.0,
    category: str = "FOREX",
    eval_ts: Optional[float] = None,
) -> Dict:
    """
    GÓI NÂNG CẤP [ICT-B2] + ĐỊNH VỊ BỂ THANH KHOẢN KHUNG LỚN (HTF DRAW ON LIQUIDITY - DOL):
    1. Hộp số LRLR vs HRLR (12-bar Efficiency Ratio): Phân biệt đường thanh khoản thông thoáng vs vùng răng cưa nhiều cản.
    2. Lá chắn MOC (15:40–16:10 Giờ New York): Chặn nhiễu quét 2 đầu khi Phố Wall tất toán sổ sách cuối phiên Chỉ Số Mỹ.
    3. Khung 48-Bar Dealing Range Premium/Discount & Xung lực 3-Bar FVG Displacement: Chặn mua đuổi đỉnh 12% / bán đuổi đáy 12% khi thiếu FVG.
    4. Đồng hồ ICT Time Macro (:48➔:12 mỗi giờ & Silver Bullet Mở Cửa Mỹ 09:30–10:15 NY): Cộng +3 điểm hội tụ đúng giờ thuật toán bơm thanh khoản.
    5. Bản đồ Bể Thanh Khoản Khung Lớn (H1 PDH/PDL 24h, H1 48h, H1 96h, M15 24/60 nến, NDOG): Làm điểm neo TP chuẩn cho Sniper M1/S30!
    """
    is_buy = str(direction).upper() == "BUY"
    eff_pip = max(float(pip_size), 1e-8)
    eff12 = 0.22
    has_fvg = False
    pos48 = 0.50
    pd_fav = 0.50

    if df_m15 is not None and len(df_m15) >= 16:
        h = df_m15["high"].values
        l = df_m15["low"].values
        c = df_m15["close"].values
        o = df_m15["open"].values
        idx = len(df_m15) - 2

        sub12 = float(np.sum(h[idx - 11 : idx + 1] - l[idx - 11 : idx + 1]))
        eff12 = round(abs(float(c[idx] - o[idx - 11])) / max(1e-8, sub12), 3)

        if idx >= 3:
            has_fvg = bool(
                (l[idx] > h[idx - 2] or l[idx - 1] > h[idx - 3])
                if is_buy
                else (h[idx] < l[idx - 2] or h[idx - 1] < l[idx - 3])
            )

        start48 = max(0, idx - 48)
        if idx > start48 + 4:
            hi48 = float(np.max(h[start48:idx]))
            lo48 = float(np.min(l[start48:idx]))
            pos48 = float(np.clip((float(c[idx]) - lo48) / max(1e-8, hi48 - lo48), 0.0, 1.0))
            pd_fav = round((1.0 - pos48) if is_buy else pos48, 3)

    if eff12 >= 0.28:
        regime_lrlr = "LRLR_SMOOTH"
        regime_vn = f"LRLR Thông Thoáng (Eff={eff12:.2f} ✅ ➔ Ưu tiên TP bể thanh khoản xa)"
    elif eff12 < 0.14:
        regime_lrlr = "HRLR_JAGGED"
        regime_vn = f"HRLR Răng Cưa (Eff={eff12:.2f} ⚠️ ➔ Cấm mua đuổi, ưu tiên TP cản gần)"
    else:
        regime_lrlr = "NORMAL_FLOW"
        regime_vn = f"Dòng chảy chuẩn (Eff={eff12:.2f})"

    # Đồng hồ New York (America/New_York tự động xử lý EST/EDT)
    try:
        if eval_ts is not None and float(eval_ts) > 0:
            ny_t = pd.Timestamp(float(eval_ts), unit="s", tz="UTC").tz_convert("America/New_York")
        elif df_m15 is not None and len(df_m15) > 0 and "time" in df_m15.columns:
            t_raw = pd.Timestamp(df_m15["time"].iloc[-1])
            t_utc = t_raw.tz_localize("UTC") if t_raw.tzinfo is None else t_raw.tz_convert("UTC")
            ny_t = t_utc.tz_convert("America/New_York")
        else:
            ny_t = pd.Timestamp.now(tz="UTC").tz_convert("America/New_York")
    except Exception:
        # Fallback UTC-5 nếu môi trường thiếu bảng timezone
        base_utc = pd.Timestamp.utcnow()
        ny_t = base_utc - pd.Timedelta(hours=5)

    ny_hm = int(ny_t.hour) * 60 + int(ny_t.minute)
    ny_time_str = f"{int(ny_t.hour):02d}:{int(ny_t.minute):02d} NY"
    in_moc = (str(category).upper() == "INDEX") and (15 * 60 + 40 <= ny_hm <= 16 * 60 + 10)
    in_macro = bool((int(ny_t.minute) >= 48 or int(ny_t.minute) <= 12) or (9 * 60 + 30 <= ny_hm <= 10 * 60 + 15))

    # Định vị danh sách Bể Thanh Khoản Khung Lớn (HTF Draw on Liquidity Pools - BSL / SSL / NDOG) phía trước giá
    ref_px = float(entry_price)
    if ref_px <= 0 and df_m15 is not None and len(df_m15) >= 2:
        ref_px = float(df_m15["close"].iloc[-1])

    front_run_pips = max(round(float(spread_pips) * 1.1, 1), 0.5)
    raw_pools: List[Tuple[str, float, int]] = []  # (label, price, tier_weight)

    if df_m15 is not None and len(df_m15) >= 15:
        m15_24 = df_m15.iloc[max(0, len(df_m15) - 26) : len(df_m15) - 1]
        if len(m15_24) >= 6:
            px_m15_24 = float(m15_24["high"].max()) if is_buy else float(m15_24["low"].min())
            raw_pools.append(("Đỉnh/Đáy M15 (6h DOL)", px_m15_24, 1))
        m15_60 = df_m15.iloc[max(0, len(df_m15) - 62) : len(df_m15) - 1]
        if len(m15_60) >= 25:
            px_m15_60 = float(m15_60["high"].max()) if is_buy else float(m15_60["low"].min())
            raw_pools.append(("Bể Thanh Khoản M15 (15h DOL)", px_m15_60, 2))

        # Quét các Đỉnh/Đáy Swing Fractal M15 chưa bị quét (Unswept M15 BSL/SSL Pivots)
        hm15 = df_m15["high"].values
        lm15 = df_m15["low"].values
        n_m15 = len(df_m15)
        for k in range(max(2, n_m15 - 92), n_m15 - 3):
            if is_buy:
                pk = float(hm15[k])
                if pk > ref_px and pk >= float(np.max(hm15[k - 2 : k + 3])):
                    if float(np.max(hm15[k + 1 : n_m15 - 1])) <= pk + 0.2 * eff_pip:
                        raw_pools.append(("Đỉnh Swing M15 Chưa Quét (BSL)", pk, 2))
            else:
                pk = float(lm15[k])
                if pk < ref_px and pk <= float(np.min(lm15[k - 2 : k + 3])):
                    if float(np.min(lm15[k + 1 : n_m15 - 1])) >= pk - 0.2 * eff_pip:
                        raw_pools.append(("Đáy Swing M15 Chưa Quét (SSL)", pk, 2))

    if df_h1 is not None and len(df_h1) >= 12:
        h1_24 = df_h1.iloc[max(0, len(df_h1) - 26) : len(df_h1) - 1]
        if len(h1_24) >= 8:
            px_h1_24 = float(h1_24["high"].max()) if is_buy else float(h1_24["low"].min())
            lbl_24 = "Đỉnh Ngày H1 (PDH/BSL 24h)" if is_buy else "Đáy Ngày H1 (PDL/SSL 24h)"
            raw_pools.append((lbl_24, px_h1_24, 3))
        h1_48 = df_h1.iloc[max(0, len(df_h1) - 50) : len(df_h1) - 1]
        if len(h1_48) >= 26:
            px_h1_48 = float(h1_48["high"].max()) if is_buy else float(h1_48["low"].min())
            lbl_48 = "Bể Thanh Khoản H1 (BSL 48h)" if is_buy else "Bể Thanh Khoản H1 (SSL 48h)"
            raw_pools.append((lbl_48, px_h1_48, 4))
        h1_96 = df_h1.iloc[max(0, len(df_h1) - 98) : len(df_h1) - 1]
        if len(h1_96) >= 50:
            px_h1_96 = float(h1_96["high"].max()) if is_buy else float(h1_96["low"].min())
            lbl_96 = "Đỉnh Sóng Lớn H1 (BSL 4 Ngày)" if is_buy else "Đáy Sóng Lớn H1 (SSL 4 Ngày)"
            raw_pools.append((lbl_96, px_h1_96, 5))
        h1_240 = df_h1.iloc[max(0, len(df_h1) - 242) : len(df_h1) - 1]
        if len(h1_240) >= 100:
            px_h1_240 = float(h1_240["high"].max()) if is_buy else float(h1_240["low"].min())
            lbl_240 = "Đỉnh Tuần H1 (PWH/BSL Tuần)" if is_buy else "Đáy Tuần H1 (PWL/SSL Tuần)"
            raw_pools.append((lbl_240, px_h1_240, 6))

        # Quét toàn bộ các Đỉnh/Đáy Swing Fractal H1 chưa bị quét trong 220 giờ qua (Unswept H1 Liquidity Pools)
        hh1 = df_h1["high"].values
        lh1 = df_h1["low"].values
        n_h1 = len(df_h1)
        for k in range(max(2, n_h1 - 225), n_h1 - 3):
            if is_buy:
                pk = float(hh1[k])
                if pk > ref_px and pk >= float(np.max(hh1[k - 2 : k + 3])):
                    if float(np.max(hh1[k + 1 : n_h1 - 1])) <= pk + 0.2 * eff_pip:
                        raw_pools.append(("Bể Thanh Khoản Swing H1 (BSL)", pk, 4))
            else:
                pk = float(lh1[k])
                if pk < ref_px and pk <= float(np.min(lh1[k - 2 : k + 3])):
                    if float(np.min(lh1[k + 1 : n_h1 - 1])) >= pk - 0.2 * eff_pip:
                        raw_pools.append(("Bể Thanh Khoản Swing H1 (SSL)", pk, 4))

        # Tìm NDOG (New Day Opening Gap - Giá đóng cửa phiên Mỹ hôm trước 16:00-17:00 NY = 21:00-22:00 UTC)
        if "time" in df_h1.columns:
            recent_h1 = df_h1.iloc[max(0, len(df_h1) - 32) : len(df_h1) - 2]
            for idx_h in range(len(recent_h1) - 1, -1, -1):
                hr_u = int(pd.Timestamp(recent_h1["time"].iloc[idx_h]).hour)
                if hr_u in (21, 22):
                    ndog_px = float(recent_h1["close"].iloc[idx_h])
                    raw_pools.append(("Hố Thanh Khoản NDOG (Đóng cửa Phiên Trước)", ndog_px, 3))
                    break

    dol_pools: List[Dict] = []
    seen_pips: List[float] = []
    for lbl, p_px, tier_w in raw_pools:
        dist_raw = ((p_px - ref_px) / eff_pip) if is_buy else ((ref_px - p_px) / eff_pip)
        net_pips = round(dist_raw - front_run_pips, 1)
        if net_pips < 4.0:
            continue
        # Gộp các bể trùng vị trí (cách nhau < 2.5 pips) giữ nhãn khung lớn hơn
        dup_idx = None
        for j, sp_prev in enumerate(seen_pips):
            if abs(net_pips - sp_prev) < 2.5:
                dup_idx = j
                break
        if dup_idx is not None:
            if tier_w > dol_pools[dup_idx]["tier"]:
                dol_pools[dup_idx] = {"label": lbl, "price": p_px, "pips": net_pips, "tier": tier_w}
                seen_pips[dup_idx] = net_pips
        else:
            dol_pools.append({"label": lbl, "price": p_px, "pips": net_pips, "tier": tier_w})
            seen_pips.append(net_pips)

    dol_pools.sort(key=lambda x: x["pips"])
    primary_dol = dol_pools[-1] if (regime_lrlr == "LRLR_SMOOTH" and dol_pools) else (dol_pools[0] if dol_pools else None)
    if regime_lrlr == "NORMAL_FLOW" and len(dol_pools) >= 2:
        h1_cands = [p for p in dol_pools if p["tier"] >= 3]
        primary_dol = h1_cands[0] if h1_cands else dol_pools[min(1, len(dol_pools) - 1)]

    pos_pct = int(round(pos48 * 100))
    if is_buy:
        pd_txt = f"Discount ({pos_pct}% ✅)" if pos48 <= 0.48 else (f"Đỉnh Premium ({pos_pct}% ⚠️)" if pos48 > 0.88 else f"Kênh 48 nến ({pos_pct}%)")
    else:
        pd_txt = f"Premium ({pos_pct}% ✅)" if pos48 >= 0.52 else (f"Đáy Discount ({pos_pct}% ⚠️)" if pos48 < 0.12 else f"Kênh 48 nến ({pos_pct}%)")

    fvg_txt = "Có FVG Xung Lực ✅" if has_fvg else "Chưa tạo FVG"
    clock_txt = (
        f"⛔ Đang Giờ MOC Phố Wall ({ny_time_str})"
        if in_moc
        else (f"⚡ Đúng Giờ ICT Time Macro ({ny_time_str} ➔ +3đ)" if in_macro else f"Giờ {ny_time_str}")
    )
    dol_txt = (
        f"{primary_dol['label']} (+{primary_dol['pips']:.1f}p)"
        if primary_dol
        else "Đang mở đỉnh/đáy mới (Sóng ATR tự do)"
    )
    summary_vn = f"{regime_vn} | {pd_txt} | {fvg_txt} | {clock_txt} | Đích DOL: {dol_txt}"

    return {
        "eff12": eff12,
        "regime_lrlr": regime_lrlr,
        "regime_vn": regime_vn,
        "has_fvg": has_fvg,
        "pos48": round(pos48, 3),
        "pd_fav": pd_fav,
        "ny_time_str": ny_time_str,
        "ny_hm": ny_hm,
        "in_moc": in_moc,
        "in_macro": in_macro,
        "dol_pools": dol_pools,
        "primary_dol": primary_dol,
        "summary_vn": summary_vn,
    }


def select_ict_dol_sniper_tp(
    ict_ctx: Optional[Dict],
    entry_price: float,
    cand_sl_pips: float,
    fallback_tp_pips: float,
    pip_size: float,
    spread_pips: float = 1.0,
    is_buy: bool = True,
) -> Tuple[float, str]:
    """
    Khớp lệnh Sniper ICT chuẩn mực (Vào & đặt SL siêu ngắn ở khung M1/S30 ➔ Đặt TP tại Bể Thanh Khoản Khung Lớn H1/M15 DOL):
    - Đường thoáng LRLR (eff12 >= 0.28): Cho phép bắn tới Bể Thanh Khoản H1 xa [3.2R .. 7.8R].
    - Đường răng cưa HRLR (eff12 < 0.16): Tự thu TP về Bể Thanh Khoản M15/H1 gần nhất [2.4R .. 4.2R] để chốt trước khi giá dội cản.
    - Dòng chảy chuẩn: Nhắm Bể Thanh Khoản H1/M15 trong dải [3.0R .. 6.5R].
    """
    sl_p = max(float(cand_sl_pips), 0.5)
    eff_pip = max(float(pip_size), 1e-8)
    eff12 = float((ict_ctx or {}).get("eff12", 0.22))

    if eff12 >= 0.28:
        min_rr, max_rr, pref_rr = 3.2, 7.8, 5.2
    elif eff12 < 0.16:
        min_rr, max_rr, pref_rr = 2.0, 4.2, 2.8
    else:
        min_rr, max_rr, pref_rr = 2.6, 6.5, 4.0

    default_tp = round(min(sl_p * max_rr, max(float(fallback_tp_pips), sl_p * min_rr)), 1)
    if not ict_ctx or not ict_ctx.get("dol_pools"):
        return default_tp, f"Sóng lớn ATR ({default_tp:.1f}p)"

    front_run_pips = max(round(float(spread_pips) * 1.1, 1), 0.5)
    valid_in_band: List[Dict] = []
    distant_pools: List[Dict] = []

    for p in ict_ctx["dol_pools"]:
        p_px = float(p["price"])
        if entry_price > 0:
            dist_p = (((p_px - entry_price) / eff_pip) if is_buy else ((entry_price - p_px) / eff_pip)) - front_run_pips
        else:
            dist_p = float(p["pips"])
        dist_p = round(dist_p, 1)
        rr_val = dist_p / sl_p
        if min_rr <= rr_val <= max_rr:
            valid_in_band.append({"label": p["label"], "price": p_px, "pips": dist_p, "rr": rr_val, "tier": int(p.get("tier", 2))})
        elif rr_val > max_rr:
            distant_pools.append({"label": p["label"], "price": p_px, "pips": dist_p, "rr": rr_val, "tier": int(p.get("tier", 2))})

    if valid_in_band:
        if eff12 >= 0.28:
            # LRLR thông thoáng: Chọn bể thanh khoản khung lớn H1 xa nhất trong tầm bắn [3.2R..7.8R]
            chosen = sorted(valid_in_band, key=lambda x: (x["tier"] >= 3, x["pips"]))[-1]
        elif eff12 < 0.16:
            # HRLR răng cưa: Chốt chắc ngay trước bể thanh khoản đạt chuẩn gần nhất [2.4R..4.2R]
            chosen = sorted(valid_in_band, key=lambda x: x["pips"])[0]
        else:
            # Normal Flow: Ưu tiên bể H1 (PDH/PDL/NDOG) gần mức R:R chuẩn 4.2R nhất
            chosen = sorted(valid_in_band, key=lambda x: (0 if x["tier"] >= 3 else 1, abs(x["rr"] - pref_rr)))[0]
        return chosen["pips"], f"{chosen['label']} (+{chosen['pips']:.1f}p)"

    if distant_pools:
        far_p = distant_pools[0]
        capped_tp = round(sl_p * max_rr, 1)
        return capped_tp, f"Hướng tới {far_p['label']} (Khóa TP đích {capped_tp:.1f}p)"

    return default_tp, f"Mở rộng sóng lớn ({default_tp:.1f}p)"


def analyze_multi_timeframe(
    df_h1: pd.DataFrame,
    df_m15: pd.DataFrame,
    symbol: str,
    pip_size: float,
    min_score: int = 68,
    atr_sl_mult: float = 1.5,
    rr_ratio: float = 1.8,
    min_sl_pips: float = 10.0,
    max_sl_pips: float = 35.0,
    strategy_method: str = "AI_SUPER_SYNTHESIS",
    entry_tf: str = "M15",
) -> SignalResult:
    """
    Bộ máy phân tích tín hiệu Live Exness MT5 ĐỒNG NHẤT 100% VỚI BACKTEST ENGINE:
    - Mọi điều kiện nến đóng (c = iloc[-2], p = iloc[-3]), kênh giá (hi8, lo8, hi16, lo16, hi10_prev, lo10_prev),
      chỉ báo (EMA 9/21/50/200, ADX, +DI/-DI, RSI, MACD Hist, Bollinger) và cách tính SL/TP theo khung M1/M5/M15/H1
      đều khớp chính xác tuyệt đối với `_extract_all_historical_setups` trong `backtest_engine.py`.
    """
    h1 = enrich_dataframe(df_h1)
    m15 = enrich_dataframe(df_m15)

    c_h1 = h1.iloc[-2]
    c = m15.iloc[-2]  # Nến vừa đóng (tương ứng chỉ số i trong Backtest)
    p = m15.iloc[-3]  # Nến đóng trước đó (tương ứng chỉ số i-1 trong Backtest)
    pp = m15.iloc[-4] if len(m15) >= 4 else p  # Nến đóng i-2 (dùng cho Inside Bar / Fakey Price Action)
    live = m15.iloc[-1]  # Nến hiện tại đang mở (tương ứng chỉ số i+1 vào lệnh trong Backtest)

    sym_clean = symbol.upper()
    canon_sym = normalize_canonical_symbol(sym_clean)
    spec = get_instrument_spec(canon_sym)
    if canon_sym in ("EURUSD", "AUDUSD", "USDCAD"):
        s = "EURUSD"
    elif canon_sym in ("GBPUSD", "GBPJPY", "EURJPY"):
        s = "GBPUSD"
    elif canon_sym == "USDJPY":
        s = "USDJPY"
    else:
        s = "XAUUSD"  # Nhóm XAUUSD, NAS100, US500, US30, BTCUSD, USOIL dùng cấu trúc SMC Sweep / Breakout xu hướng mạnh

    h1_50 = float(c_h1["ema50"])
    h1_200 = float(c_h1["ema200"])
    h1_c = float(c_h1["close"])

    o_i, h_i, l_i, c_i = float(c["open"]), float(c["high"]), float(c["low"]), float(c["close"])
    o_p, h_p, l_p, c_p = float(p["open"]), float(p["high"]), float(p["low"]), float(p["close"])
    o_pp, h_pp, l_pp, c_pp = float(pp["open"]), float(pp["high"]), float(pp["low"]), float(pp["close"])
    atr_cur = max(float(c["atr"]), 1e-8)
    rng_i = max(h_i - l_i, 1e-8)
    rng_p = max(h_p - l_p, 1e-8)
    body_abs_i = abs(c_i - o_i)
    body_abs_p = abs(c_p - o_p)
    body_rat_i = body_abs_i / rng_i
    up_wick_i = (h_i - max(o_i, c_i)) / rng_i
    dn_wick_i = (min(o_i, c_i) - l_i) / rng_i
    up_wick_p = (h_p - max(o_p, c_p)) / rng_p
    dn_wick_p = (min(o_p, c_p) - l_p) / rng_p

    # ==================== BỘ NHẬN DIỆN HÀNH ĐỘNG GIÁ (PURE PRICE ACTION & MARKET STRUCTURE) ====================
    # 1. Pin Bar (Búa / Sao băng từ chối giá), Engulfing (Nhấn chìm), Inside Bar / Fakey (Phá vỡ nén / Quét giả)
    pa_bull_pin = (
        dn_wick_i >= 0.55 and up_wick_i <= 0.26 and ((c_i - l_i) / rng_i) >= 0.65 and rng_i >= 0.45 * atr_cur
    )
    pa_bear_pin = (
        up_wick_i >= 0.55 and dn_wick_i <= 0.26 and ((h_i - c_i) / rng_i) >= 0.65 and rng_i >= 0.45 * atr_cur
    )
    pa_bull_engulf = (
        c_i > o_i
        and c_p < o_p
        and c_i >= o_p
        and o_i <= (c_p + 0.15 * body_abs_p)
        and body_rat_i >= 0.48
        and body_abs_i >= body_abs_p * 0.95
    )
    pa_bear_engulf = (
        c_i < o_i
        and c_p > o_p
        and c_i <= o_p
        and o_i >= (c_p - 0.15 * body_abs_p)
        and body_rat_i >= 0.48
        and body_abs_i >= body_abs_p * 0.95
    )
    is_inside_prev = (h_p <= h_pp) and (l_p >= l_pp)
    pa_bull_fakey = (
        (is_inside_prev and c_i > h_p and c_i > o_i and body_rat_i >= 0.45)
        or (l_i < l_p and c_i > h_p and c_i > o_i and dn_wick_i >= 0.30)
    )
    pa_bear_fakey = (
        (is_inside_prev and c_i < l_p and c_i < o_i and body_rat_i >= 0.45)
        or (h_i > h_p and c_i < l_p and c_i < o_i and up_wick_i >= 0.30)
    )
    pa_bull_marubozu = (c_i > o_i and body_rat_i >= 0.62 and up_wick_i <= 0.20 and (rng_i / atr_cur) <= 2.15)
    pa_bear_marubozu = (c_i < o_i and body_rat_i >= 0.62 and dn_wick_i <= 0.20 and (rng_i / atr_cur) <= 2.15)

    # 2. Cấu trúc sóng Đỉnh/Đáy Swing (HH/HL vs LH/LL) & Kháng cự/Hỗ trợ 12 nến gần nhất
    if len(m15) >= 16:
        sw12_slice = m15.iloc[-14:-2]
        sw_hi12 = float(sw12_slice["high"].max())
        sw_lo12 = float(sw12_slice["low"].min())
        rec6 = m15.iloc[-8:-2]
        prv6 = m15.iloc[-14:-8]
        if float(rec6["high"].max()) >= float(prv6["high"].max()) and float(rec6["low"].min()) >= float(prv6["low"].min()):
            swing_structure = "HH_HL"
        elif float(rec6["high"].max()) <= float(prv6["high"].max()) and float(rec6["low"].min()) <= float(prv6["low"].min()):
            swing_structure = "LH_LL"
        else:
            swing_structure = "MIXED"
    else:
        sw_hi12 = h_p
        sw_lo12 = l_p
        swing_structure = "MIXED"
    ema9_i, ema21_i, ema50_i, ema200_i = (
        float(c["ema9"]),
        float(c["ema21"]),
        float(c["ema50"]),
        float(c["ema200"]),
    )
    ema21_p = float(p["ema21"])
    adx_i = float(c["adx"])
    plus_di_i, minus_di_i = float(c["plus_di"]), float(c["minus_di"])
    rsi_i = float(c["rsi"])
    macd_h_i, macd_h_p = float(c["macd_hist"]), float(p["macd_hist"])
    bb_u_i, bb_l_i = float(c["bb_upper"]), float(c["bb_lower"])
    bb_u_p, bb_l_p = float(p["bb_upper"]), float(p["bb_lower"])
    hi8, lo8 = float(c["hi8"]), float(c["lo8"])
    hi16, lo16 = float(c["hi16"]), float(c["lo16"])
    liq_hi10, liq_lo10 = float(c["hi10_prev"]), float(c["lo10_prev"])

    # Định vị Xu Hướng Đa Tầng Thực Chiến (True Dynamic Multi-TF Trend Alignment):
    # Khắc phục triệt để độ trễ của H1 EMA50/200 khi thị trường đảo chiều mạnh trong ngày:
    # - Chỉ BUY khi Giá H1 nằm trên H1 EMA50 VÀ cấu trúc khung vào lệnh đang hướng lên (ema21 >= ema50).
    # - Chỉ SELL khi Giá H1 nằm dưới H1 EMA50 VÀ cấu trúc khung vào lệnh đang hướng xuống (ema21 <= ema50).
    bull_regime = (h1_c >= h1_50) and (ema21_i >= ema50_i)
    bear_regime = (h1_c <= h1_50) and (ema21_i <= ema50_i)

    h1_trend = "SIDEWAY"
    if bull_regime or (h1_c > h1_50 and h1_50 >= h1_200):
        h1_trend = "BULLISH"
    elif bear_regime or (h1_c < h1_50 and h1_50 <= h1_200):
        h1_trend = "BEARISH"

    adx_bonus = min(10, int(max(0.0, adx_i - 20.0) * 0.6))
    tf_mode = entry_tf.upper()

    sig = 0
    score = 0
    reason = ""
    sub_method_tag = strategy_method
    consensus_count = 1

    if strategy_method == "AI_SUPER_SYNTHESIS":
        # 👑 Phương Pháp 0 (SIÊU PHƯƠNG PHÁP TỔNG HỢP AI — Đồng bộ Xu Hướng Động Chống Ngược Sóng Trong Ngày):
        buy_subs = []
        sell_subs = []

        if bull_regime and (c_i > o_i or pa_bull_pin):
            if (
                ema9_i >= ema21_i
                and (l_i <= ema21_i or l_p <= ema21_p)
                and c_i > ema9_i
                and c_i > o_i
                and plus_di_i > minus_di_i
                and macd_h_i >= macd_h_p
                and 40.0 <= rsi_i <= 66.0
            ):
                buy_subs.append(("SCALP_EMA_RIBBON_M5", "EMA Ribbon 9/21"))
            if c_i > hi8 and c_p <= hi8 and c_i > o_i and plus_di_i > minus_di_i and macd_h_i > macd_h_p and adx_i >= 18.0:
                buy_subs.append(("MICRO_BREAKOUT_M1_M5", "Breakout 8 Nến"))
            if c_i > hi16 and c_p <= hi16 and c_i > o_i and adx_i >= 21.0 and plus_di_i > minus_di_i and macd_h_i >= macd_h_p:
                buy_subs.append(("VOLATILITY_BREAKOUT", "Donchian 16"))
            if (
                ema50_i >= ema200_i
                and (l_p < bb_l_p or l_i <= bb_l_i)
                and c_i > bb_l_i
                and c_i > h_p
                and c_i > o_i
                and macd_h_i >= macd_h_p
                and rsi_i <= 46.0
            ):
                buy_subs.append(("BB_RSI_SNIPER_SCALP", "BB-RSI Sniper"))
            if ema21_i > ema50_i and l_i <= ema21_i and c_i > ema21_i and c_i > o_i and plus_di_i > minus_di_i and adx_i >= 20.0:
                buy_subs.append(("TREND_PULLBACK_EMA", "Trend Pullback"))
            if (
                (pa_bull_pin or pa_bull_engulf or pa_bull_fakey)
                and (l_i <= ema21_i * 1.0005 or abs(l_i - ema21_i) <= 0.65 * atr_cur or c_i > hi8)
                and plus_di_i >= minus_di_i
                and rsi_i <= 65.5
            ):
                pa_lbl = "Pin Bar Tăng" if pa_bull_pin else ("Nhấn Chìm Engulfing" if pa_bull_engulf else "Inside/Fakey Tăng")
                buy_subs.append(("PRICE_ACTION_SNIPER", f"PA {pa_lbl}"))

        elif bear_regime and (c_i < o_i or pa_bear_pin):
            if (
                ema9_i <= ema21_i
                and (h_i >= ema21_i or h_p >= ema21_p)
                and c_i < ema9_i
                and c_i < o_i
                and minus_di_i > plus_di_i
                and macd_h_i <= macd_h_p
                and 34.0 <= rsi_i <= 60.0
            ):
                sell_subs.append(("SCALP_EMA_RIBBON_M5", "EMA Ribbon 9/21"))
            if c_i < lo8 and c_p >= lo8 and c_i < o_i and minus_di_i > plus_di_i and macd_h_i < macd_h_p and adx_i >= 18.0:
                sell_subs.append(("MICRO_BREAKOUT_M1_M5", "Breakdown 8 Nến"))
            if c_i < lo16 and c_p >= lo16 and c_i < o_i and adx_i >= 21.0 and minus_di_i > plus_di_i and macd_h_i <= macd_h_p:
                sell_subs.append(("VOLATILITY_BREAKOUT", "Donchian 16"))
            if (
                ema50_i <= ema200_i
                and (h_p > bb_u_p or h_i >= bb_u_i)
                and c_i < bb_u_i
                and c_i < l_p
                and c_i < o_i
                and macd_h_i <= macd_h_p
                and rsi_i >= 54.0
            ):
                sell_subs.append(("BB_RSI_SNIPER_SCALP", "BB-RSI Sniper"))
            if ema21_i < ema50_i and h_i >= ema21_i and c_i < ema21_i and c_i < o_i and minus_di_i > plus_di_i and adx_i >= 20.0:
                sell_subs.append(("TREND_PULLBACK_EMA", "Trend Pullback"))
            if (
                (pa_bear_pin or pa_bear_engulf or pa_bear_fakey)
                and (h_i >= ema21_i * 0.9995 or abs(h_i - ema21_i) <= 0.65 * atr_cur or c_i < lo8)
                and minus_di_i >= plus_di_i
                and rsi_i >= 34.5
            ):
                pa_lbl = "Pin Bar Giảm" if pa_bear_pin else ("Nhấn Chìm Engulfing" if pa_bear_engulf else "Inside/Fakey Giảm")
                sell_subs.append(("PRICE_ACTION_SNIPER", f"PA {pa_lbl}"))

        def _sub_fam(code: str) -> str:
            if code in ("SCALP_EMA_RIBBON_M5", "TREND_PULLBACK_EMA"):
                return "EMA_PULLBACK"
            if code in ("MICRO_BREAKOUT_M1_M5", "VOLATILITY_BREAKOUT"):
                return "CHANNEL_BREAKOUT"
            return code

        if buy_subs:
            sig = 1
            uniq_fams = len({_sub_fam(x[0]) for x in buy_subs})
            same_fam_extra = max(0, len(buy_subs) - uniq_fams)
            consensus_count = uniq_fams
            sub_method_tag = buy_subs[0][0]
            names_joined = " + ".join(x[1] for x in buy_subs)
            score = 78 + (adx_bonus // 2) + (uniq_fams - 1) * 5 + min(2, same_fam_extra * 2)
            reason = f"[👑 Siêu Tổng Hợp AI #{tf_mode}: {names_joined}] (ADX={adx_i:.0f}, RSI={rsi_i:.0f})"
        elif sell_subs:
            sig = -1
            uniq_fams = len({_sub_fam(x[0]) for x in sell_subs})
            same_fam_extra = max(0, len(sell_subs) - uniq_fams)
            consensus_count = uniq_fams
            sub_method_tag = sell_subs[0][0]
            names_joined = " + ".join(x[1] for x in sell_subs)
            score = 78 + (adx_bonus // 2) + (uniq_fams - 1) * 5 + min(2, same_fam_extra * 2)
            reason = f"[👑 Siêu Tổng Hợp AI #{tf_mode}: {names_joined}] (ADX={adx_i:.0f}, RSI={rsi_i:.0f})"

    elif strategy_method == "TURBO_MULTI_WAVE_SCALPER":
        if bull_regime and c_i > o_i:
            if c_i > hi8 and c_p <= hi8 and plus_di_i > minus_di_i and macd_h_i > macd_h_p:
                sig = 1
                score = 80 + (adx_bonus // 2)
                reason = f"[Turbo Scalp #{tf_mode}] Đột phá đỉnh 8 nến + MACD tăng (ADX={adx_i:.0f})"
            elif ema9_i >= ema21_i and l_i <= ema21_i and c_i > ema9_i and plus_di_i > minus_di_i and macd_h_i >= macd_h_p:
                sig = 1
                score = 79 + (adx_bonus // 2)
                reason = f"[Turbo Scalp #{tf_mode}] Sóng hồi nhanh EMA 9/21 rút chân (RSI={rsi_i:.0f})"
            elif l_p < bb_l_p and c_i > bb_l_i and c_i > h_p and macd_h_i >= macd_h_p:
                sig = 1
                score = 80
                reason = f"[Turbo Scalp #{tf_mode}] Quét thanh khoản BB Lower đảo chiều nhanh (RSI={rsi_i:.0f})"
        elif bear_regime and c_i < o_i:
            if c_i < lo8 and c_p >= lo8 and minus_di_i > plus_di_i and macd_h_i < macd_h_p:
                sig = -1
                score = 80 + (adx_bonus // 2)
                reason = f"[Turbo Scalp #{tf_mode}] Đột phá đáy 8 nến + MACD giảm (ADX={adx_i:.0f})"
            elif ema9_i <= ema21_i and h_i >= ema21_i and c_i < ema9_i and minus_di_i > plus_di_i and macd_h_i <= macd_h_p:
                sig = -1
                score = 79 + (adx_bonus // 2)
                reason = f"[Turbo Scalp #{tf_mode}] Sóng hồi nhanh EMA 9/21 rút râu (RSI={rsi_i:.0f})"
            elif h_p > bb_u_p and c_i < bb_u_i and c_i < l_p and macd_h_i <= macd_h_p:
                sig = -1
                score = 80
                reason = f"[Turbo Scalp #{tf_mode}] Quét thanh khoản BB Upper đảo chiều nhanh (RSI={rsi_i:.0f})"

    elif strategy_method == "SCALP_EMA_RIBBON_M5":
        if (
            bull_regime
            and ema9_i >= ema21_i
            and (l_i <= ema21_i or l_p <= ema21_p)
            and c_i > ema9_i
            and c_i > o_i
            and plus_di_i > minus_di_i
            and 40.0 <= rsi_i <= 66.0
        ):
            sig = 1
            score = 79 + (adx_bonus // 2) + (2 if macd_h_i > macd_h_p else 0)
            reason = f"[EMA Ribbon #{tf_mode}] Hồi chạm dải EMA 9/21 bật tăng (RSI={rsi_i:.0f})"
        elif (
            bear_regime
            and ema9_i <= ema21_i
            and (h_i >= ema21_i or h_p >= ema21_p)
            and c_i < ema9_i
            and c_i < o_i
            and minus_di_i > plus_di_i
            and 34.0 <= rsi_i <= 60.0
        ):
            sig = -1
            score = 79 + (adx_bonus // 2) + (2 if macd_h_i < macd_h_p else 0)
            reason = f"[EMA Ribbon #{tf_mode}] Hồi chạm dải EMA 9/21 bật giảm (RSI={rsi_i:.0f})"

    elif strategy_method == "MICRO_BREAKOUT_M1_M5":
        if (
            c_i > hi8
            and c_p <= hi8
            and bull_regime
            and plus_di_i > minus_di_i
            and macd_h_i > macd_h_p
            and adx_i >= 18.0
        ):
            sig = 1
            score = 79 + (adx_bonus // 2) + (2 if h1_50 > h1_200 else 0)
            reason = f"[Micro Breakout #{tf_mode}] Phá đỉnh vi mô 8 nến (ADX={adx_i:.0f})"
        elif (
            c_i < lo8
            and c_p >= lo8
            and bear_regime
            and minus_di_i > plus_di_i
            and macd_h_i < macd_h_p
            and adx_i >= 18.0
        ):
            sig = -1
            score = 79 + (adx_bonus // 2) + (2 if h1_50 < h1_200 else 0)
            reason = f"[Micro Breakdown #{tf_mode}] Phá đáy vi mô 8 nến (ADX={adx_i:.0f})"

    elif strategy_method == "BB_RSI_SNIPER_SCALP":
        if bull_regime and (
            (l_p <= bb_l_p and c_i > bb_l_i and c_i > h_p and macd_h_i >= macd_h_p and rsi_i < 48.0)
            or (c_i > bb_u_i and c_p <= bb_u_p and plus_di_i > minus_di_i and adx_i >= 22.0)
        ):
            sig = 1
            score = 79 + (adx_bonus // 2)
            reason = f"[BB Sniper #{tf_mode}] Bắn tỉa Bollinger BUY thuận cấu trúc (RSI={rsi_i:.0f})"
        elif bear_regime and (
            (h_p >= bb_u_p and c_i < bb_u_i and c_i < l_p and macd_h_i <= macd_h_p and rsi_i > 52.0)
            or (c_i < bb_l_i and c_p >= bb_l_p and minus_di_i > plus_di_i and adx_i >= 22.0)
        ):
            sig = -1
            score = 79 + (adx_bonus // 2)
            reason = f"[BB Sniper #{tf_mode}] Bắn tỉa Bollinger SELL thuận cấu trúc (RSI={rsi_i:.0f})"

    elif strategy_method == "SMC_ICT_LIQUIDITY":
        if (
            bull_regime
            and (l_p <= liq_lo10 or l_p < bb_l_p)
            and c_i > o_i
            and c_i > h_p
            and macd_h_i > macd_h_p
            and 36.0 <= rsi_i <= 58.0
        ):
            sig = 1
            score = 79 + int(max(0.0, 52.0 - rsi_i) * 0.5) + (adx_bonus // 2)
            reason = f"[SMC Sweep #{tf_mode}] Quét thanh khoản đáy 10 nến + Nến Reclaim tăng (RSI={rsi_i:.0f})"
        elif (
            bear_regime
            and (h_p >= liq_hi10 or h_p > bb_u_p)
            and c_i < o_i
            and c_i < l_p
            and macd_h_i < macd_h_p
            and 42.0 <= rsi_i <= 64.0
        ):
            sig = -1
            score = 79 + int(max(0.0, rsi_i - 48.0) * 0.5) + (adx_bonus // 2)
            reason = f"[SMC Sweep #{tf_mode}] Quét thanh khoản đỉnh 10 nến + Nến Reclaim giảm (RSI={rsi_i:.0f})"

    elif strategy_method == "TREND_PULLBACK_EMA":
        if (
            bull_regime
            and ema21_i > ema50_i
            and l_i <= ema21_i
            and c_i > ema21_i
            and c_i > o_i
            and plus_di_i >= minus_di_i
        ):
            sig = 1
            score = 77 + adx_bonus + (3 if macd_h_i > macd_h_p else 0)
            reason = f"[EMA Pullback #{tf_mode}] Thuận Uptrend + Hồi chạm EMA21 rút chân (ADX={adx_i:.0f})"
        elif (
            bear_regime
            and ema21_i < ema50_i
            and h_i >= ema21_i
            and c_i < ema21_i
            and c_i < o_i
            and minus_di_i >= plus_di_i
        ):
            sig = -1
            score = 77 + adx_bonus + (3 if macd_h_i < macd_h_p else 0)
            reason = f"[EMA Pullback #{tf_mode}] Thuận Downtrend + Hồi chạm EMA21 rút râu (ADX={adx_i:.0f})"

    elif strategy_method == "VOLATILITY_BREAKOUT":
        if (
            ((c_i > hi16 and c_p <= hi16) or (c_i > bb_u_i and c_p <= bb_u_p))
            and bull_regime
            and adx_i > 21
            and plus_di_i > minus_di_i
            and macd_h_i > macd_h_p
        ):
            sig = 1
            score = 78 + adx_bonus + (2 if h1_50 > h1_200 else 0)
            reason = f"[Volatility Breakout #{tf_mode}] Phá đỉnh kênh 16 nến / BB Upper (ADX={adx_i:.0f})"
        elif (
            ((c_i < lo16 and c_p >= lo16) or (c_i < bb_l_i and c_p >= bb_l_p))
            and bear_regime
            and adx_i > 21
            and minus_di_i > plus_di_i
            and macd_h_i < macd_h_p
        ):
            sig = -1
            score = 78 + adx_bonus + (2 if h1_50 < h1_200 else 0)
            reason = f"[Volatility Breakdown #{tf_mode}] Phá đáy kênh 16 nến / BB Lower (ADX={adx_i:.0f})"

    elif strategy_method == "MACD_RSI_MOMENTUM":
        if (
            bull_regime
            and ema21_i >= ema50_i
            and c_i > hi8
            and c_p <= hi8
            and macd_h_i > macd_h_p
            and 52.0 <= rsi_i <= 70.0
            and adx_i >= 20.0
            and plus_di_i > minus_di_i
        ):
            sig = 1
            score = 78 + adx_bonus + (3 if macd_h_i > 0 else 0)
            reason = f"[Momentum Matrix #{tf_mode}] Phá đỉnh 8 nến + MACD tăng + RSI={rsi_i:.0f}"
        elif (
            bear_regime
            and ema21_i <= ema50_i
            and c_i < lo8
            and c_p >= lo8
            and macd_h_i < macd_h_p
            and 30.0 <= rsi_i <= 48.0
            and adx_i >= 20.0
            and minus_di_i > plus_di_i
        ):
            sig = -1
            score = 78 + adx_bonus + (3 if macd_h_i < 0 else 0)
            reason = f"[Momentum Matrix #{tf_mode}] Phá đáy 8 nến + MACD giảm + RSI={rsi_i:.0f}"

    elif strategy_method == "MEAN_REVERSION_BB":
        if (
            (l_p < bb_l_p or l_i < bb_l_i)
            and c_i > bb_l_i
            and c_i > o_i
            and c_i > h_p
            and macd_h_i >= macd_h_p
            and rsi_i < 44.0
            and (bull_regime or rsi_i < 30.0)
        ):
            sig = 1
            score = 78 + int(max(0.0, 45.0 - rsi_i) * 0.7)
            reason = f"[Mean Reversion #{tf_mode}] Rút chân tái nhập BB Lower (RSI={rsi_i:.0f})"
        elif (
            (h_p > bb_u_p or h_i > bb_u_i)
            and c_i < bb_u_i
            and c_i < o_i
            and c_i < l_p
            and macd_h_i <= macd_h_p
            and rsi_i > 56.0
            and (bear_regime or rsi_i > 70.0)
        ):
            sig = -1
            score = 78 + int(max(0.0, rsi_i - 55.0) * 0.7)
            reason = f"[Mean Reversion #{tf_mode}] Rút râu tái nhập BB Upper (RSI={rsi_i:.0f})"

    elif strategy_method == "PRICE_ACTION_SNIPER":
        if bull_regime and (pa_bull_pin or pa_bull_engulf or pa_bull_fakey) and plus_di_i >= minus_di_i and rsi_i <= 65.5:
            sig = 1
            pa_lbl = "Pin Bar Rút Chân" if pa_bull_pin else ("Nhấn Chìm Engulfing" if pa_bull_engulf else "Inside Bar / Fakey")
            score = 81 + (adx_bonus // 2) + (3 if swing_structure == "HH_HL" else 0)
            reason = f"[🕯️ Price Action #{tf_mode}] {pa_lbl} thuận cấu trúc {swing_structure}"
        elif bear_regime and (pa_bear_pin or pa_bear_engulf or pa_bear_fakey) and minus_di_i >= plus_di_i and rsi_i >= 34.5:
            sig = -1
            pa_lbl = "Shooting Star / Pin Bar" if pa_bear_pin else ("Nhấn Chìm Engulfing" if pa_bear_engulf else "Inside Bar / Fakey")
            score = 81 + (adx_bonus // 2) + (3 if swing_structure == "LH_LL" else 0)
            reason = f"[🕯️ Price Action #{tf_mode}] {pa_lbl} thuận cấu trúc {swing_structure}"

    else:
        # HYBRID_AI_ENSEMBLE (Đồng nhất 100% với backtest_engine.py)
        if s == "EURUSD":
            if bull_regime and plus_di_i >= minus_di_i:
                if c_i > hi16 and c_p <= hi16 and adx_i > 21:
                    sig = 1
                    score = 78 + adx_bonus
                    reason = f"[Hybrid #{tf_mode}] EURUSD Uptrend + Phá vỡ đỉnh 16 nến (ADX={adx_i:.0f})"
                elif ema21_i > ema50_i and l_i <= ema21_i and c_i > ema21_i and c_i > o_i:
                    sig = 1
                    score = 76 + adx_bonus
                    reason = f"[Hybrid #{tf_mode}] EURUSD Uptrend + Pullback EMA21 rút chân (ADX={adx_i:.0f})"
            elif bear_regime and minus_di_i >= plus_di_i:
                if c_i < lo16 and c_p >= lo16 and adx_i > 21:
                    sig = -1
                    score = 78 + adx_bonus
                    reason = f"[Hybrid #{tf_mode}] EURUSD Downtrend + Phá vỡ đáy 16 nến (ADX={adx_i:.0f})"
                elif ema21_i < ema50_i and h_i >= ema21_i and c_i < ema21_i and c_i < o_i:
                    sig = -1
                    score = 76 + adx_bonus
                    reason = f"[Hybrid #{tf_mode}] EURUSD Downtrend + Pullback EMA21 rút râu (ADX={adx_i:.0f})"

        elif s == "GBPUSD":
            if c_i > bb_u_i and c_p <= bb_u_p and bull_regime and plus_di_i > minus_di_i and macd_h_i > macd_h_p:
                sig = 1
                score = 78 + (adx_bonus // 2) + (3 if h1_50 > h1_200 else 0)
                reason = f"[Hybrid #{tf_mode}] GBPUSD Volatility Expansion vượt BB Upper"
            elif c_i < bb_l_i and c_p >= bb_l_p and bear_regime and minus_di_i > plus_di_i and macd_h_i < macd_h_p:
                sig = -1
                score = 78 + (adx_bonus // 2) + (3 if h1_50 < h1_200 else 0)
                reason = f"[Hybrid #{tf_mode}] GBPUSD Volatility Expansion thủng BB Lower"

        elif s == "USDJPY":
            if c_i > bb_u_i and c_p <= bb_u_p and bull_regime and ema50_i > ema200_i and plus_di_i > minus_di_i:
                sig = 1
                score = 79 + (adx_bonus // 2) + (3 if h1_50 > h1_200 else 0)
                reason = f"[Hybrid #{tf_mode}] USDJPY Killzone Volatility Breakout"
            elif c_i < bb_l_i and c_p >= bb_l_p and bear_regime and ema50_i < ema200_i and minus_di_i > plus_di_i:
                sig = -1
                score = 79 + (adx_bonus // 2) + (3 if h1_50 < h1_200 else 0)
                reason = f"[Hybrid #{tf_mode}] USDJPY Killzone Volatility Breakdown"

        else:
            if bull_regime and (
                (l_p < bb_l_p and c_i > bb_l_i and c_i > h_p and rsi_i < 46)
                or (c_i > hi16 and c_p <= hi16 and plus_di_i > minus_di_i and adx_i > 22)
            ):
                sig = 1
                score = 79 + int(max(0.0, 48.0 - rsi_i) * 0.5) + (adx_bonus // 2)
                reason = f"[Hybrid #{tf_mode}] {canon_sym} SMC Sweep / Breakout Thuận Xu Hướng Tăng"
            elif bear_regime and (
                (h_p > bb_u_p and c_i < bb_u_i and c_i < l_p and rsi_i > 54)
                or (c_i < lo16 and c_p >= lo16 and minus_di_i > plus_di_i and adx_i > 22)
            ):
                sig = -1
                score = 79 + int(max(0.0, rsi_i - 52.0) * 0.5) + (adx_bonus // 2)
                reason = f"[Hybrid #{tf_mode}] {canon_sym} SMC Sweep / Breakdown Thuận Xu Hướng Giảm"

    buy_score = 0
    sell_score = 0
    reasons = []
    matched_sub_labels = []

    if sig == 1:
        buy_score = min(96, score)
        reasons = [reason]
        matched_sub_labels = [reason]
    elif sig == -1:
        sell_score = min(96, score)
        reasons = [reason]
        matched_sub_labels = [reason]
    else:
        # Điểm chờ trên Radar Live khi nến hiện tại chưa đóng điểm kích hoạt
        if h1_trend == "BULLISH":
            buy_score = 45 + (8 if ema9_i >= ema21_i else 0) + (5 if plus_di_i > minus_di_i else 0) + (4 if macd_h_i >= macd_h_p else 0)
            reasons = [f"Canh BUY #{tf_mode} thuận H1 (ADX={adx_i:.1f}, RSI={rsi_i:.1f})"]
        elif h1_trend == "BEARISH":
            sell_score = 45 + (8 if ema9_i <= ema21_i else 0) + (5 if minus_di_i > plus_di_i else 0) + (4 if macd_h_i <= macd_h_p else 0)
            reasons = [f"Canh SELL #{tf_mode} thuận H1 (ADX={adx_i:.1f}, RSI={rsi_i:.1f})"]
        else:
            buy_score = 40 + (6 if ema21_i >= ema50_i else 0) + (4 if plus_di_i > minus_di_i else 0)
            sell_score = 40 + (6 if ema21_i <= ema50_i else 0) + (4 if minus_di_i > plus_di_i else 0)
            reasons = [f"Thị trường tích lũy/lệch pha #{tf_mode} (ADX={adx_i:.1f}, RSI={rsi_i:.1f})"]

    # Công thức SL/TP chống quét nhiễu theo đúng đặc tính từng loại tài sản (Forex / Gold / NAS100 / US500 / US30 / BTC)
    cat = spec.get("category", "FOREX")
    spec_min_sl = float(spec.get("min_sl", 9.5))
    spec_max_sl = float(spec.get("max_sl", 28.0))
    if tf_mode == "M1":
        tf_floor_scale = 0.7
        tf_cap_scale = 0.55
    elif tf_mode == "M5":
        tf_floor_scale = 0.85 if cat != "FOREX" else 1.0
        tf_cap_scale = 0.62 if cat in ("GOLD", "INDEX") else 1.0
    else:
        tf_floor_scale = 1.0
        tf_cap_scale = 1.0
    min_sl_pips_tf = round(spec_min_sl * tf_floor_scale, 1)
    min_sl_pips_eff = min_sl_pips_tf if cat != "FOREX" else max(min_sl_pips_tf, min_sl_pips)
    atr_val = float(c["atr"])
    atr_pips = atr_val / pip_size
    max_cap_base = spec_max_sl if cat != "FOREX" else max(spec_max_sl, max_sl_pips)
    max_cap = round(max_cap_base * tf_cap_scale, 1)
    atr_mult_eff = atr_sl_mult * (
        0.72 if (tf_mode == "M5" and cat == "GOLD") else (0.85 if (tf_mode == "M5" and cat == "INDEX") else 1.0)
    )
    sl_pips = round(float(np.clip(max(min_sl_pips_eff, atr_pips * atr_mult_eff), min_sl_pips_eff, max_cap)), 1)
    entry_px_est = float(live["close"])
    pa_buf_pips = max(1.5, round(float(spec.get("typical_spread", 1.0)) * 2.0, 1))
    if sig == 1 and (pa_bull_pin or pa_bull_engulf or pa_bull_fakey):
        pa_tail_sl = round(((entry_px_est - min(l_i, l_p if pa_bull_engulf else l_i)) / pip_size) + pa_buf_pips, 1)
        if min_sl_pips_eff <= pa_tail_sl < sl_pips:
            sl_pips = pa_tail_sl
    elif sig == -1 and (pa_bear_pin or pa_bear_engulf or pa_bear_fakey):
        pa_tail_sl = round(((max(h_i, h_p if pa_bear_engulf else h_i) - entry_px_est) / pip_size) + pa_buf_pips, 1)
        if min_sl_pips_eff <= pa_tail_sl < sl_pips:
            sl_pips = pa_tail_sl
    tp_pips = round(sl_pips * rr_ratio, 1)

    # Chặn bẫy "Bán sát đáy hộp / Mua sát đỉnh hộp nén 16 nến" (Tight 16-Bar Box Floor/Ceiling Trap):
    # Ví dụ USDCAD đi ngang 4-5 tiếng trong hộp hẹp 13 pips (1.42500 - 1.42631), nến đóng ở 1.42516 chưa phá đáy hộp 1.42500
    # mà chỉ còn cách đáy hộp 1.6p ➔ Không được chấm điểm cao hay SELL ngay đáy hỗ trợ, phải chờ nến đóng phá hẳn đáy hộp!
    box16_pips = round(max(0.0, hi16 - lo16) / pip_size, 1)
    box_edge_trap_note = ""
    if sig == 1 and box16_pips < sl_pips * 1.65:
        room_up_pips = (hi16 - c_i) / pip_size
        if 0.0 <= room_up_pips <= max(2.2, sl_pips * 0.25):
            sig = 0
            buy_score = min(buy_score, 65)
            box_edge_trap_note = (
                f"Chặn MUA sát đỉnh hộp tích lũy 16 nến (biên hẹp {box16_pips:.1f}p, cách cản {hi16:.5g} chỉ {room_up_pips:.1f}p — chờ phá hẳn đỉnh hộp)"
            )
    elif sig == -1 and box16_pips < sl_pips * 1.65:
        room_dn_pips = (c_i - lo16) / pip_size
        if 0.0 <= room_dn_pips <= max(2.2, sl_pips * 0.25):
            sig = 0
            sell_score = min(sell_score, 65)
            box_edge_trap_note = (
                f"Chặn BÁN sát đáy hộp tích lũy 16 nến (biên hẹp {box16_pips:.1f}p, cách đáy {lo16:.5g} chỉ {room_dn_pips:.1f}p — chờ phá hẳn đáy hộp)"
            )

    # ==================== LỌC BẪY HÀNH ĐỘNG GIÁ (3 PRICE ACTION ANTI-TRAPS) ====================
    pa_trap_note = ""
    if sig == 1:
        dist_sr_raw = (sw_hi12 - c_i) / pip_size
        # 1. Nến Doji / Con Xoay lưỡng lự (thân mỏng < 26% không phải Pin Bar, hoặc thân < 36% mà râu 2 đầu đều dài >= 26%)
        if not pa_bull_pin and (body_rat_i < 0.26 or (body_rat_i < 0.36 and up_wick_i >= 0.26 and dn_wick_i >= 0.26)):
            sig = 0
            buy_score = min(buy_score, 64)
            pa_trap_note = f"Price Action Chặn BUY: Nến Con Xoay/Doji lưỡng lự (Thân {body_rat_i*100:.0f}%, Râu trên {up_wick_i*100:.0f}%/dưới {dn_wick_i*100:.0f}%)"
        # 2. Đánh ngược cây Bearish Pin Bar / Shooting Star liền trước chưa phá đỉnh râu
        elif up_wick_p >= 0.58 and rng_p >= 0.75 * atr_cur and c_i < (h_p - 0.22 * rng_p):
            sig = 0
            buy_score = min(buy_score, 64)
            pa_trap_note = f"Price Action Chặn BUY: Nến liền trước là Shooting Star/Pin Bar xả mạnh (râu trên {up_wick_p*100:.0f}%) chưa bị phá đỉnh"
        # 3. Nến giãn mạnh kiệt sức đâm thẳng sát dưới tường Kháng cự đỉnh Swing 12 nến mà chưa đóng cửa phá cản
        elif 0.0 <= dist_sr_raw <= max(2.2, sl_pips * 0.16) and (rng_i / atr_cur) >= 1.35:
            sig = 0
            buy_score = min(buy_score, 65)
            pa_trap_note = f"Price Action Chặn BUY: Nến giật dài ({rng_i/atr_cur:.1f}x ATR) đâm sát tường Kháng cự đỉnh cũ (còn {dist_sr_raw:.1f}p) dễ sập ngược"
    elif sig == -1:
        dist_sr_raw = (c_i - sw_lo12) / pip_size
        if not pa_bear_pin and (body_rat_i < 0.26 or (body_rat_i < 0.36 and up_wick_i >= 0.26 and dn_wick_i >= 0.26)):
            sig = 0
            sell_score = min(sell_score, 64)
            pa_trap_note = f"Price Action Chặn SELL: Nến Con Xoay/Doji lưỡng lự (Thân {body_rat_i*100:.0f}%, Râu trên {up_wick_i*100:.0f}%/dưới {dn_wick_i*100:.0f}%)"
        elif dn_wick_p >= 0.58 and rng_p >= 0.75 * atr_cur and c_i > (l_p + 0.22 * rng_p):
            sig = 0
            sell_score = min(sell_score, 64)
            pa_trap_note = f"Price Action Chặn SELL: Nến liền trước là Bullish Pin Bar rút chân đỡ giá mạnh ({dn_wick_p*100:.0f}%) chưa bị phá đáy"
        elif 0.0 <= dist_sr_raw <= max(2.2, sl_pips * 0.16) and (rng_i / atr_cur) >= 1.35:
            sig = 0
            sell_score = min(sell_score, 65)
            pa_trap_note = f"Price Action Chặn SELL: Nến giật dài ({rng_i/atr_cur:.1f}x ATR) đâm sát tường Hỗ trợ đáy cũ (còn {dist_sr_raw:.1f}p) dễ bật ngược"

    entry_price = float(live["close"])
    direction = "NEUTRAL"
    final_score = max(buy_score, sell_score)

    if sig == 1 and buy_score >= min_score:
        direction = "BUY"
        final_score = buy_score
        sl_price = entry_price - sl_pips * pip_size
        tp_price = entry_price + tp_pips * pip_size
    elif sig == -1 and sell_score >= min_score:
        direction = "SELL"
        final_score = sell_score
        sl_price = entry_price + sl_pips * pip_size
        tp_price = entry_price - tp_pips * pip_size
    else:
        sl_price = entry_price - sl_pips * pip_size
        tp_price = entry_price + tp_pips * pip_size

    atr_safe = max(atr_val, 1e-8)
    ema_stretch_atr = round(abs(c_i - ema21_i) / atr_safe, 2)
    eval_buy = (sig == 1) or (sig == 0 and (bull_regime or (h1_trend != "BEARISH" and buy_score >= sell_score)))
    candidate_dir = "BUY" if eval_buy else "SELL"
    macd_accel = 1 if ((macd_h_i >= macd_h_p) if eval_buy else (macd_h_i <= macd_h_p)) else -1
    di_spread = round((plus_di_i - minus_di_i) if eval_buy else (minus_di_i - plus_di_i), 1)
    candle_rng = max(h_i - l_i, 1e-8)
    body_ratio = round(abs(c_i - o_i) / candle_rng, 2)
    vol_ratio = round(float(c.get("vol_ratio", 1.0)), 2)
    raw_bar_mf = float(c.get("bar_mf", 0.0))
    raw_mf_8 = float(c.get("mf_8", 0.0))
    dir_bar_mf = round(raw_bar_mf if eval_buy else -raw_bar_mf, 2)
    dir_mf_8 = round(raw_mf_8 if eval_buy else -raw_mf_8, 2)
    opp_wick_ratio = round(
        ((h_i - max(o_i, c_i)) / candle_rng) if eval_buy else ((min(o_i, c_i) - l_i) / candle_rng), 2
    )
    if eval_buy:
        dist_to_sr_pips = round((sw_hi12 - c_i) / pip_size, 1)
        if pa_bull_engulf:
            pa_pattern = "BULL_ENGULFING"
        elif pa_bull_pin:
            pa_pattern = "BULL_PIN_BAR"
        elif pa_bull_fakey:
            pa_pattern = "BULL_FAKEY_INSIDE"
        elif pa_bull_marubozu:
            pa_pattern = "BULL_MARUBOZU"
        elif body_rat_i < 0.28:
            pa_pattern = "INDECISION_DOJI"
        else:
            pa_pattern = "STANDARD_CANDLE"
    else:
        dist_to_sr_pips = round((c_i - sw_lo12) / pip_size, 1)
        if pa_bear_engulf:
            pa_pattern = "BEAR_ENGULFING"
        elif pa_bear_pin:
            pa_pattern = "BEAR_PIN_BAR"
        elif pa_bear_fakey:
            pa_pattern = "BEAR_FAKEY_INSIDE"
        elif pa_bear_marubozu:
            pa_pattern = "BEAR_MARUBOZU"
        elif body_rat_i < 0.28:
            pa_pattern = "INDECISION_DOJI"
        else:
            pa_pattern = "STANDARD_CANDLE"

    candle_story_short, candle_story_list, seq_bonus, seq_trap = decode_candle_by_candle_story(m15, candidate_dir)
    if seq_trap and sig != 0:
        sig = 0
        direction = "NEUTRAL"
        if eval_buy:
            buy_score = min(buy_score, 65)
        else:
            sell_score = min(sell_score, 65)
        final_score = max(buy_score, sell_score)
        if not pa_trap_note:
            pa_trap_note = seq_trap

    pa_bonus = 3 if ("ENGULFING" in pa_pattern or "PIN_BAR" in pa_pattern or "FAKEY" in pa_pattern) else (
        2 if "MARUBOZU" in pa_pattern else 0
    )
    struct_bonus = 2 if ((eval_buy and swing_structure == "HH_HL") or (not eval_buy and swing_structure == "LH_LL")) else 0
    vsa_bonus = 3 if (dir_bar_mf >= 0.25 and vol_ratio >= 1.05) else 0
    if sig != 0 and (pa_bonus + struct_bonus + vsa_bonus + seq_bonus) > 0:
        tot_b = min(7, pa_bonus + struct_bonus + vsa_bonus + (seq_bonus // 2))
        final_score = min(98, final_score + tot_b)
        if sig == 1:
            buy_score = min(98, buy_score + tot_b)
        elif sig == -1:
            sell_score = min(98, sell_score + tot_b)

    # ==================== PHÂN TÍCH ĐẦY ĐỦ MỌI CHỈ SỐ & LÝ DO ĐẠT / KHÔNG ĐẠT ====================
    digits = 3 if "JPY" in canon_sym or cat == "ENERGY" else (2 if cat in ("GOLD", "INDEX", "CRYPTO") else 5)
    passed_factors: List[str] = []
    failed_factors: List[str] = []

    # 1. Trend H1 & Cấu trúc EMA
    if candidate_dir == "BUY":
        if h1_c >= h1_50:
            passed_factors.append(f"Trend H1 TĂNG (H1={h1_c:.{digits}f} > EMA50={h1_50:.{digits}f})")
        else:
            failed_factors.append(f"Trend H1 chưa tăng (H1={h1_c:.{digits}f} < EMA50={h1_50:.{digits}f})")
        if ema21_i >= ema50_i:
            passed_factors.append(f"Cấu trúc {tf_mode} thuận TĂNG (EMA9 {ema9_i:.{digits}f} / EMA21 {ema21_i:.{digits}f} >= EMA50 {ema50_i:.{digits}f})")
        else:
            failed_factors.append(f"Cấu trúc {tf_mode} ngược/yếu (EMA21={ema21_i:.{digits}f} < EMA50={ema50_i:.{digits}f})")
    else:
        if h1_c <= h1_50:
            passed_factors.append(f"Trend H1 GIẢM (H1={h1_c:.{digits}f} < EMA50={h1_50:.{digits}f})")
        else:
            failed_factors.append(f"Trend H1 chưa giảm (H1={h1_c:.{digits}f} > EMA50={h1_50:.{digits}f})")
        if ema21_i <= ema50_i:
            passed_factors.append(f"Cấu trúc {tf_mode} thuận GIẢM (EMA9 {ema9_i:.{digits}f} / EMA21 {ema21_i:.{digits}f} <= EMA50 {ema50_i:.{digits}f})")
        else:
            failed_factors.append(f"Cấu trúc {tf_mode} ngược/yếu (EMA21={ema21_i:.{digits}f} > EMA50={ema50_i:.{digits}f})")

    # 2. Cường độ sóng ADX & Dòng tiền +DI/-DI
    if adx_i >= 20.0:
        passed_factors.append(f"ADX={adx_i:.1f} >= 20 (Có lực xu hướng)")
    elif adx_i >= 18.0:
        passed_factors.append(f"ADX={adx_i:.1f} >= 18 (Đủ ngưỡng vi mô)")
    else:
        failed_factors.append(f"ADX={adx_i:.1f} < 18.0 (Thị trường sideway/thiếu lực)")

    if di_spread > 0:
        passed_factors.append(f"DI thuận {candidate_dir} (+DI={plus_di_i:.1f} vs -DI={minus_di_i:.1f}, chênh +{di_spread:.1f})")
    else:
        failed_factors.append(f"DI ngược {candidate_dir} (+DI={plus_di_i:.1f} vs -DI={minus_di_i:.1f}, chênh {di_spread:.1f})")

    # 3. Xung lực MACD Histogram & RSI(14)
    if macd_accel >= 0:
        passed_factors.append(f"MACD Hist đang tăng tốc thuận {candidate_dir} ({macd_h_p:+.5f} ➔ {macd_h_i:+.5f})")
    else:
        failed_factors.append(f"MACD Hist hụt xung lực ngược {candidate_dir} ({macd_h_p:+.5f} ➔ {macd_h_i:+.5f})")

    dir_rsi = rsi_i if candidate_dir == "BUY" else (100.0 - rsi_i)
    if 40.0 <= dir_rsi <= 65.0:
        passed_factors.append(f"RSI(14)={rsi_i:.1f} (Vùng đẹp cho {candidate_dir}, thuận chiều={dir_rsi:.0f})")
    elif dir_rsi > 68.0:
        failed_factors.append(f"RSI(14)={rsi_i:.1f} quá nóng (thuận chiều={dir_rsi:.0f} > 68 — dễ bẫy FOMO)")
    elif dir_rsi < 34.0:
        failed_factors.append(f"RSI(14)={rsi_i:.1f} yếu xung lực {candidate_dir} (thuận chiều={dir_rsi:.0f} < 34)")
    else:
        passed_factors.append(f"RSI(14)={rsi_i:.1f} (Trung tính chấp nhận được)")

    # 4. Nến đóng, Độ giãn EMA21/ATR, Bollinger Bands & Kênh 8/16 nến
    candle_bull = c_i > o_i
    if (candidate_dir == "BUY" and candle_bull) or (candidate_dir == "SELL" and not candle_bull):
        passed_factors.append(f"Nến {tf_mode} vừa đóng thuận {candidate_dir} (Thân nến {body_ratio*100:.0f}%)")
    else:
        c_lbl = "TĂNG" if candle_bull else "GIẢM"
        failed_factors.append(f"Nến {tf_mode} vừa đóng là nến {c_lbl} ngược chiều {candidate_dir}")

    if ema_stretch_atr <= 1.75:
        passed_factors.append(f"Vị trí giá sát EMA21 ({ema_stretch_atr:.2f}x ATR <= 1.75x — không FOMO)")
    else:
        failed_factors.append(f"Giá giãn quá xa EMA21 ({ema_stretch_atr:.2f}x ATR > 1.75x — rủi ro hồi giật)")

    # 5. Khối lượng giao dịch (Tick Volume) & Dòng tiền tổ chức (Smart Money Flow / VSA)
    if dir_bar_mf >= 0.15 and vol_ratio >= 0.90:
        passed_factors.append(
            f"Volume & Dòng Tiền ủng hộ {candidate_dir}: Vol={vol_ratio:.2f}x TB20 | Dòng tiền nến={dir_bar_mf:+.2f} | 8 nến={dir_mf_8:+.2f}"
        )
    elif dir_bar_mf < -0.05:
        failed_factors.append(
            f"Ngược Dòng Tiền Volume: Nến {tf_mode} có dòng tiền hấp thụ ngược {candidate_dir} (BarMF={dir_bar_mf:+.2f}, Vol={vol_ratio:.2f}x)"
        )
    elif (opp_wick_ratio >= 0.45 and vol_ratio >= 1.15) or opp_wick_ratio >= 0.55:
        failed_factors.append(
            f"Bẫy Hấp Thụ VSA: Râu nến cản ngược chiều dài {opp_wick_ratio*100:.0f}% kèm Volume {vol_ratio:.2f}x"
        )
    else:
        passed_factors.append(
            f"Volume & Dòng Tiền trung tính (Vol={vol_ratio:.2f}x TB20 | Dòng tiền nến={dir_bar_mf:+.2f} | 8 nến={dir_mf_8:+.2f})"
        )

    if c_i >= bb_u_i:
        bb_pos = "TRÊN BB Upper"
    elif c_i <= bb_l_i:
        bb_pos = "DƯỚI BB Lower"
    elif abs(c_i - bb_u_i) <= atr_safe * 0.45:
        bb_pos = "SÁT BB Upper"
    elif abs(c_i - bb_l_i) <= atr_safe * 0.45:
        bb_pos = "SÁT BB Lower"
    else:
        bb_pos = "GIỮA dải BB"

    if pa_trap_note:
        failed_factors.insert(0, pa_trap_note)
    elif pa_bonus > 0:
        passed_factors.append(
            f"Hành Động Giá (Price Action) đẹp: {pa_pattern} | Cấu trúc sóng={swing_structure} | Cách cản Swing={dist_to_sr_pips:+.1f}p"
        )

    if candle_story_short:
        passed_factors.append(f"Câu chuyện chuỗi nến: {candle_story_short}")

    if sig != 0 and direction in ("BUY", "SELL"):
        passed_factors.append(f"Kích hoạt mô hình ({consensus_count} họ đồng thuận): {matched_sub_labels[0]}")
        passed_factors.append(f"Điểm Hội Tụ đạt {final_score}/100 (>= ngưỡng {min_score}/100)")
    elif pa_trap_note:
        failed_factors.append(f"Điểm Hội Tụ điều chỉnh còn {final_score}/100 (< ngưỡng {min_score}/100 do lỗi Price Action)")
    elif box_edge_trap_note:
        failed_factors.insert(0, box_edge_trap_note)
        failed_factors.append(f"Điểm Hội Tụ điều chỉnh còn {final_score}/100 (< ngưỡng {min_score}/100 do sát biên hộp hẹp)")
    elif sig != 0:
        passed_factors.append(f"Mô hình thô chạm {matched_sub_labels[0]}")
        failed_factors.append(f"Điểm Hội Tụ {final_score}/100 chưa đạt ngưỡng {min_score}/100")
    else:
        if candidate_dir == "BUY":
            trig_hint = f"Chưa chạm hồi EMA21 ({ema21_i:.{digits}f}) & chưa phá đỉnh 8/16 nến ({hi8:.{digits}f} / {hi16:.{digits}f})"
        else:
            trig_hint = f"Chưa chạm hồi EMA21 ({ema21_i:.{digits}f}) & chưa phá đáy 8/16 nến ({lo8:.{digits}f} / {lo16:.{digits}f})"
        failed_factors.append(f"Chưa có điểm kích hoạt nến {tf_mode}: {trig_hint}")
        failed_factors.append(f"Điểm Hội Tụ {final_score}/100 < ngưỡng vào lệnh {min_score}/100")

    indicator_snapshot = {
        "tf": tf_mode,
        "h1_trend": h1_trend,
        "h1_close": round(h1_c, digits),
        "h1_ema50": round(h1_50, digits),
        "h1_ema200": round(h1_200, digits),
        "ema9": round(ema9_i, digits),
        "ema21": round(ema21_i, digits),
        "ema50": round(ema50_i, digits),
        "ema200": round(ema200_i, digits),
        "entry_regime": "BULL" if bull_regime else ("BEAR" if bear_regime else "CONFLICT"),
        "adx": round(adx_i, 1),
        "plus_di": round(plus_di_i, 1),
        "minus_di": round(minus_di_i, 1),
        "di_spread": di_spread,
        "rsi": round(rsi_i, 1),
        "macd_hist": round(macd_h_i, 6),
        "macd_slope": "TĂNG TỐC" if macd_accel >= 0 else "SUY GIẢM",
        "atr_pips": round(atr_pips, 1),
        "ema_stretch_atr": ema_stretch_atr,
        "bb_upper": round(bb_u_i, digits),
        "bb_lower": round(bb_l_i, digits),
        "bb_pos": bb_pos,
        "hi8": round(hi8, digits),
        "lo8": round(lo8, digits),
        "hi16": round(hi16, digits),
        "lo16": round(lo16, digits),
        "close_closed": round(c_i, digits),
        "candle_dir": "NẾN TĂNG" if candle_bull else "NẾN GIẢM",
        "body_ratio": body_ratio,
        "vol_ratio": vol_ratio,
        "bar_money_flow": dir_bar_mf,
        "money_flow_8": dir_mf_8,
        "opp_wick_ratio": opp_wick_ratio,
        "pa_pattern": pa_pattern,
        "swing_structure": swing_structure,
        "dist_to_sr_pips": dist_to_sr_pips,
        "candle_story": candle_story_short,
        "consensus_count": consensus_count,
    }

    return SignalResult(
        symbol=symbol,
        direction=direction,
        confluence_score=int(final_score),
        buy_score=int(min(100, buy_score)),
        sell_score=int(min(100, sell_score)),
        h1_trend=h1_trend,
        adx_value=round(adx_i, 1),
        rsi_m15=round(rsi_i, 1),
        atr_pips=round(atr_pips, 1),
        sl_pips=sl_pips,
        tp_pips=tp_pips,
        entry_price=entry_price,
        sl_price=sl_price,
        tp_price=tp_price,
        reasons=reasons,
        sub_method=sub_method_tag,
        consensus_count=consensus_count,
        entry_tf=tf_mode,
        ema_stretch_atr=ema_stretch_atr,
        macd_accel=macd_accel,
        di_spread=di_spread,
        body_ratio=body_ratio,
        vol_ratio=vol_ratio,
        bar_money_flow=dir_bar_mf,
        money_flow_8=dir_mf_8,
        opp_wick_ratio=opp_wick_ratio,
        pa_pattern=pa_pattern,
        swing_structure=swing_structure,
        dist_to_sr_pips=dist_to_sr_pips,
        candle_story=candle_story_short,
        candidate_direction=candidate_dir,
        passed_factors=passed_factors,
        failed_factors=failed_factors,
        indicator_snapshot=indicator_snapshot,
    )


def format_trade_decision_report(
    symbol: str,
    tf_used: str,
    decision_label: str,
    direction_label: str,
    score: int,
    price: float,
    est_winrate: float,
    winrate_detail: str,
    snap: Dict,
    spread_pips: float,
    max_spread_pips: float,
    sl_pips: float,
    tp_pips: float,
    lot: float,
    risk_usd: float,
    rr_ratio: float,
    passed_factors: List[str],
    failed_factors: List[str],
) -> str:
    """Tạo báo cáo phân tích đầy đủ tất cả chỉ số, trend, yếu tố đạt/chặn và tỉ lệ Win % dự kiến."""
    breakeven_wr = round(100.0 / (1.0 + max(0.5, float(rr_ratio))), 1)
    h1_t = snap.get("h1_trend", "SIDEWAY")
    h1_c = snap.get("h1_close", price)
    h1_e50 = snap.get("h1_ema50", price)
    reg = snap.get("entry_regime", "CONFLICT")
    e9 = snap.get("ema9", price)
    e21 = snap.get("ema21", price)
    e50 = snap.get("ema50", price)
    adx_v = snap.get("adx", 0.0)
    pdi = snap.get("plus_di", 0.0)
    mdi = snap.get("minus_di", 0.0)
    rsi_v = snap.get("rsi", 50.0)
    macd_v = snap.get("macd_hist", 0.0)
    macd_sl = snap.get("macd_slope", "TRUNG TÍNH")
    atr_p = snap.get("atr_pips", 0.0)
    stretch = snap.get("ema_stretch_atr", 0.0)
    bb_pos = snap.get("bb_pos", "GIỮA dải BB")
    lo8 = snap.get("lo8", 0)
    hi8 = snap.get("hi8", 0)
    c_dir = snap.get("candle_dir", "NẾN")
    b_rat = float(snap.get("body_ratio", 0.5)) * 100.0
    v_rat = float(snap.get("vol_ratio", 1.0))
    b_mf = float(snap.get("bar_money_flow", 0.0))
    mf8 = float(snap.get("money_flow_8", 0.0))
    ow_rat = float(snap.get("opp_wick_ratio", 0.0)) * 100.0
    mf_tag = "ĐỒNG THUẬN ĐẨY GIÁ" if b_mf >= 0.15 else ("HẤP THỤ NGƯỢC CHIỀU ⚠️" if b_mf < -0.05 else "TRUNG TÍNH")
    pa_pat = snap.get("pa_pattern", "STANDARD_CANDLE")
    sw_st = snap.get("swing_structure", "MIXED")
    d_sr = float(snap.get("dist_to_sr_pips", 0.0))
    c_story = snap.get("candle_story", "")
    s30_note = snap.get("s30_xray_summary", "Đang chờ nến kích hoạt để chụp X-Quang S30")
    cas_sum = snap.get("cascade_summary", "")
    cas_macro = snap.get("cascade_macro_line", "")
    cas_micro = snap.get("cascade_micro_line", "")
    sniper_st = snap.get("sniper_status", "")
    ict_b2_st = snap.get("ict_b2_summary", "")
    eff_rr_disp = round(tp_pips / max(0.1, sl_pips), 1)
    breakeven_wr = round(100.0 / (1.0 + max(0.5, eff_rr_disp)), 1)

    lines = [
        f"════════════════════════════════════════════════════════════════════════",
        f"📌 {symbol} [{tf_used}]  |  {decision_label}  |  Hướng: {direction_label} (Điểm: {score}/100)",
        f"🎯 TỈ LỆ WIN DỰ KIẾN NẾU VÀO: {est_winrate:.1f}%  (R:R thực tế 1:{eff_rr_disp:g} ➔ chỉ cần Win > {breakeven_wr}% là có lãi!)",
        f"   └─ Thống kê AI: {winrate_detail}",
        f"📊 HỢP NHẤT ĐA TẦNG: CHỈ SỐ CŨ + PRICE ACTION + VSA + ICT-B2 + ĐA KHUNG (H4 ➔ S30):",
    ]
    if sniper_st:
        lines.append(f"   • Chế Độ Bắn Tỉa Điểm Vào (Sniper M1/S30 ➔ TP Khung Lớn): {sniper_st}")
    if ict_b2_st:
        lines.append(f"   • Cảm Biến [ICT-B2] & Bể Thanh Khoản Khung Lớn (DOL): {ict_b2_st}")
    lines.extend(
        [
            f"   • Trend Đa Khung: H1={h1_t} (Close {h1_c} vs EMA50 {h1_e50}) | Cấu trúc {tf_used}={reg} (EMA9={e9}, EMA21={e21}, EMA50={e50})",
            f"   • Hành Động Giá ({tf_used}): Mẫu nến={pa_pat} ({c_dir}, Thân {b_rat:.0f}%) | Cấu trúc Swing={sw_st} | Cách cản Swing={d_sr:+.1f}p",
            f"   • Chuỗi 4 Cây Nến ({tf_used}): {c_story}",
        ]
    )
    if cas_sum:
        lines.append(f"   • Soi Tất Cả Khung Nến (H4➔H1➔M30➔M15➔M5➔M1➔S30): {cas_sum}")
        if cas_macro:
            lines.append(f"      ├─ Khung Lớn & Trung (H4/H1/M30/M15): {cas_macro}")
        if cas_micro:
            lines.append(f"      └─ Khung Nhỏ & Siêu Vi (M5/M1/S30): {cas_micro}")
    else:
        lines.append(f"   • X-Quang Ruột Nến Nhỏ S30 (30 Giây): {s30_note}")
    lines.extend(
        [
            f"   • Sóng & Xung Lực: ADX={adx_v} (+DI={pdi} / -DI={mdi}) | RSI(14)={rsi_v} | MACD={macd_v:+.5f} ({macd_sl})",
            f"   • Volume & Dòng Tiền (VSA): TickVol={v_rat:.2f}x TB20 | Dòng tiền nến={b_mf:+.2f} ({mf_tag}) | Dòng tiền 8 nến={mf8:+.2f} | Râu cản={ow_rat:.0f}%",
            f"   • Biến Động & Kênh: ATR={atr_p}p | Cách EMA21={stretch}x ATR | BB: {bb_pos} | Kênh 8 nến [{lo8} .. {hi8}]",
            f"   • Rủi Ro & Khớp Lệnh: Giá={price} | Spread={spread_pips}p (max {max_spread_pips}p) | SL={sl_pips}p / TP={tp_pips}p | Lot={lot:.2f} (~${risk_usd:.2f})",
        ]
    )
    lines.append(f"✅ YẾU TỐ ĐÃ ĐẠT ({len(passed_factors)}):")
    if passed_factors:
        for pf in passed_factors:
            lines.append(f"   ✓ {pf}")
    else:
        lines.append("   (Chưa có yếu tố đạt chuẩn)")

    if failed_factors:
        lines.append(f"⛔ NGUYÊN NHÂN CHƯA VÀO ĐƯỢC ({len(failed_factors)}):")
        for ff in failed_factors:
            lines.append(f"   ✗ {ff}")
    else:
        lines.append("🚀 TẤT CẢ ĐIỀU KIỆN ĐÃ THÔNG QUA — ĐỦ CHUẨN VÀO LỆNH!")

    return "\n".join(lines)
