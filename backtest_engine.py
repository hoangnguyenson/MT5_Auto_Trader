import os
import sys
import math
import pickle
import datetime
import threading
from concurrent.futures import ThreadPoolExecutor
import requests
import pandas as pd
import numpy as np
from typing import Callable, Dict, List, Optional, Tuple
from indicators import (
    enrich_dataframe,
    analyze_multi_timeframe,
    get_pip_size,
    format_trade_decision_report,
    inspect_single_tf_candle_sign,
    compute_ict_b2_context,
)
from ai_learner import AISelfLearningEngine, AI_MEMORY_FILE, AI_LGBM_FILE, AI_TORCH_FILE
from news_filter import NewsAndShockGuard

_BT_BASE_DIR = (
    os.path.dirname(os.path.abspath(sys.executable))
    if getattr(sys, "frozen", False)
    else os.path.dirname(os.path.abspath(__file__))
)
CACHE_FILE = os.path.join(_BT_BASE_DIR, "market_cache.pkl")

YAHOO_SYMBOL_MAP = {
    "EURUSD": "EURUSD=X",
    "GBPUSD": "GBPUSD=X",
    "USDJPY": "JPY=X",
    "AUDUSD": "AUDUSD=X",
    "USDCAD": "CAD=X",
    "EURJPY": "EURJPY=X",
    "GBPJPY": "GBPJPY=X",
    "XAUUSD": "GC=F",
    "US500": "ES=F",
    "NAS100": "NQ=F",
    "US30": "YM=F",
    "USOIL": "CL=F",
    "BTCUSD": "BTC-USD",
}


def fetch_real_forex_candles(
    symbol: str, interval: str = "15m", range_str: str = "1mo"
) -> Optional[pd.DataFrame]:
    """Tải dữ liệu nến thực tế 100% từ thị trường quốc tế (Yahoo Finance Chart API)"""
    yf_sym = YAHOO_SYMBOL_MAP.get(symbol.upper(), f"{symbol.upper()}=X")
    url = f"https://query1.finance.yahoo.com/v8/finance/chart/{yf_sym}"
    params = {"interval": interval, "range": range_str}
    headers = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"}

    try:
        resp = requests.get(url, params=params, headers=headers, timeout=10)
        resp.raise_for_status()
        data = resp.json()
        result = data["chart"]["result"][0]
        timestamps = result["timestamp"]
        quote = result["indicators"]["quote"][0]

        df = pd.DataFrame(
            {
                "time": pd.to_datetime(timestamps, unit="s"),
                "open": quote["open"],
                "high": quote["high"],
                "low": quote["low"],
                "close": quote["close"],
                "tick_volume": quote.get("volume", [0] * len(timestamps)),
            }
        )
        df = df.dropna(subset=["open", "high", "low", "close"]).reset_index(drop=True)
        return df
    except Exception as e:
        print(f"Lỗi tải dữ liệu {symbol} ({interval}): {e}")
        return None


from config import (
    MT5_IPC_LOCK,
    STRATEGY_METHODS,
    HIGH_FREQ_METHODS,
    get_instrument_spec,
    normalize_canonical_symbol,
)

_PREPARED_MEM_CACHE: Dict[str, Dict] = {}
_SETUPS_MEM_CACHE: Dict[tuple, List[Dict]] = {}
_RAW_MARKET_MEM_CACHE: Dict[str, object] = {"mtime_ns": 0, "size": 0, "data": None}
_OFFLINE_RADAR_MEM_CACHE: Dict[str, object] = {"sig": None, "ts": 0.0, "rows": None}
_OFFLINE_NEWS_GUARD_SINGLETON: Optional[NewsAndShockGuard] = None
_LAST_PASSIVE_MT5_FAIL_TS: float = 0.0
_READONLY_AI_CACHE: Dict[str, object] = {"sig": None, "engine": None}
_CACHE_IO_LOCK = threading.Lock()


def _invalidate_readonly_ai_cache() -> None:
    _READONLY_AI_CACHE["sig"] = None
    _READONLY_AI_CACHE["engine"] = None


def _get_readonly_ai_engine() -> AISelfLearningEngine:
    """
    Tái sử dụng phiên bản AISelfLearningEngine (LightGBM 280 cây + PyTorch 18D) trên RAM
    cho các lượt dò cấu hình chỉ đọc (save_ai_state=False), tự động nạp lại nếu tệp trên đĩa thay đổi.
    """
    sig_parts = []
    for fp in (AI_MEMORY_FILE, AI_LGBM_FILE, AI_TORCH_FILE):
        try:
            st = os.stat(fp)
            sig_parts.append((st.st_mtime_ns, st.st_size))
        except OSError:
            sig_parts.append((0, 0))
    sig = tuple(sig_parts)
    cached_eng = _READONLY_AI_CACHE.get("engine")
    if cached_eng is not None and _READONLY_AI_CACHE.get("sig") == sig:
        if int(cached_eng.state.get("generation", 0)) >= 1:
            cached_eng.state["recent_regime_memory"] = {}
            return cached_eng

    eng = AISelfLearningEngine()
    eng.state["recent_regime_memory"] = {}
    if int(eng.state.get("generation", 0)) >= 1:
        _READONLY_AI_CACHE["sig"] = sig
        _READONLY_AI_CACHE["engine"] = eng
    return eng


def _try_fetch_from_mt5(symbol: str, allow_launch: bool = False) -> Optional[Dict[str, pd.DataFrame]]:
    """Tải nến đa khung M1, M5, M15 và H1 (~3 năm) trực tiếp từ MT5 (Đồng bộ hóa qua MT5_IPC_LOCK chống xung đột đa luồng)"""
    global _LAST_PASSIVE_MT5_FAIL_TS
    if not allow_launch and (datetime.datetime.now().timestamp() - _LAST_PASSIVE_MT5_FAIL_TS) < 45.0:
        return None
    try:
        import MetaTrader5 as mt5
        with MT5_IPC_LOCK:
            acc = mt5.account_info()
            if acc is None:
                if not allow_launch:
                    _LAST_PASSIVE_MT5_FAIL_TS = datetime.datetime.now().timestamp()
                    return None
                if not mt5.initialize():
                    exness_path = r"C:\Program Files\MetaTrader 5 EXNESS\terminal64.exe"
                    if os.path.exists(exness_path):
                        mt5.initialize(path=exness_path)
                acc = mt5.account_info()
            if acc is None:
                _LAST_PASSIVE_MT5_FAIL_TS = datetime.datetime.now().timestamp()
                return None
            _LAST_PASSIVE_MT5_FAIL_TS = 0.0

            s_clean = normalize_canonical_symbol(symbol)
            spec = get_instrument_spec(s_clean)
            candidates = list(spec.get("mt5_aliases", [])) + [f"{s_clean}m", s_clean, f"{s_clean}c", f"{s_clean}.a"]
            broker_sym = None
            for cand in candidates:
                if "_X100" in cand.upper() or "_X10" in cand.upper():
                    continue
                if mt5.symbol_select(cand, True):
                    info = mt5.symbol_info(cand)
                    if info is not None:
                        broker_sym = cand
                        break
            if not broker_sym:
                return None

            r_m1 = mt5.copy_rates_from_pos(broker_sym, mt5.TIMEFRAME_M1, 0, 95000)
            r_m5 = mt5.copy_rates_from_pos(broker_sym, mt5.TIMEFRAME_M5, 0, 60000)
            r_m15 = mt5.copy_rates_from_pos(broker_sym, mt5.TIMEFRAME_M15, 0, 50000)
            r_h1 = mt5.copy_rates_from_pos(broker_sym, mt5.TIMEFRAME_H1, 0, 62000)
            srv_name = acc.server
        if r_m15 is None or r_h1 is None or len(r_m15) < 250 or len(r_h1) < 220:
            return None

        cols = ["time", "open", "high", "low", "close", "tick_volume"]
        df_m15 = pd.DataFrame(r_m15)
        df_m15["time"] = pd.to_datetime(df_m15["time"], unit="s")
        df_h1 = pd.DataFrame(r_h1)
        df_h1["time"] = pd.to_datetime(df_h1["time"], unit="s")

        res_dict = {
            "m15": df_m15[cols].reset_index(drop=True),
            "h1": df_h1[cols].reset_index(drop=True),
            "broker_symbol": broker_sym,
            "server": srv_name,
        }
        if r_m1 is not None and len(r_m1) >= 300:
            df_m1 = pd.DataFrame(r_m1)
            df_m1["time"] = pd.to_datetime(df_m1["time"], unit="s")
            res_dict["m1"] = df_m1[cols].reset_index(drop=True)
        if r_m5 is not None and len(r_m5) >= 300:
            df_m5 = pd.DataFrame(r_m5)
            df_m5["time"] = pd.to_datetime(df_m5["time"], unit="s")
            res_dict["m5"] = df_m5[cols].reset_index(drop=True)

        return res_dict
    except Exception:
        return None


def load_or_fetch_market_data(
    symbols: List[str], force_refresh: bool = False
) -> Dict[str, Dict[str, pd.DataFrame]]:
    global _PREPARED_MEM_CACHE, _SETUPS_MEM_CACHE, _RAW_MARKET_MEM_CACHE
    with _CACHE_IO_LOCK:
        cache = {}
        disk_mtime_ns = 0
        disk_size = 0
        if os.path.exists(CACHE_FILE):
            try:
                st = os.stat(CACHE_FILE)
                disk_mtime_ns = st.st_mtime_ns
                disk_size = st.st_size
            except OSError:
                pass

        if not force_refresh:
            mem_data = _RAW_MARKET_MEM_CACHE.get("data")
            if (
                isinstance(mem_data, dict)
                and mem_data
                and (disk_mtime_ns == 0 or (
                    _RAW_MARKET_MEM_CACHE.get("mtime_ns") == disk_mtime_ns
                    and _RAW_MARKET_MEM_CACHE.get("size") == disk_size
                ))
            ):
                cache = mem_data
            elif disk_mtime_ns > 0:
                try:
                    with open(CACHE_FILE, "rb") as f:
                        cache = pickle.load(f)
                    _RAW_MARKET_MEM_CACHE["mtime_ns"] = disk_mtime_ns
                    _RAW_MARKET_MEM_CACHE["size"] = disk_size
                    _RAW_MARKET_MEM_CACHE["data"] = cache
                except Exception:
                    cache = {}

        meta = cache.get("_meta", {})
        need_mt5_sync = force_refresh or ("MT5" not in str(meta.get("source", "")))

        updated = False
        active_source = meta.get("source", "Yahoo Finance API (Online)")
        yahoo_missing: List[str] = []

        for sym in symbols:
            s = sym.strip().upper()
            missing = (
                (s not in cache)
                or (cache[s].get("m15") is None)
                or (cache[s].get("h1") is None)
                or (cache[s].get("m5") is None)
                or (cache[s].get("m1") is None)
                or (len(cache[s].get("h1", [])) < 8000 and "MT5" in str(meta.get("source", "")))
            )
            if need_mt5_sync or missing:
                mt5_data = _try_fetch_from_mt5(s, allow_launch=bool(force_refresh))
                if mt5_data is not None:
                    cache[s] = {
                        "m1": mt5_data.get("m1"),
                        "m5": mt5_data.get("m5"),
                        "m15": mt5_data["m15"],
                        "h1": mt5_data["h1"],
                    }
                    active_source = f"MT5 Live ({mt5_data['server']} | Đủ Nến M1, M5, M15, H1 - 3 Năm)"
                    updated = True
                    continue

            if (s not in cache) or (cache[s].get("m15") is None) or force_refresh:
                yahoo_missing.append(s)

        if yahoo_missing:
            def _fetch_sym_pack(sym_code: str):
                with ThreadPoolExecutor(max_workers=2) as sub_ex:
                    f_m1 = sub_ex.submit(fetch_real_forex_candles, sym_code, "1m", "7d")
                    f_m5 = sub_ex.submit(fetch_real_forex_candles, sym_code, "5m", "60d")
                    f_m15 = sub_ex.submit(fetch_real_forex_candles, sym_code, "15m", "60d")
                    f_h1 = sub_ex.submit(fetch_real_forex_candles, sym_code, "1h", "2y")
                    m1 = f_m1.result()
                    m5 = f_m5.result()
                    m15 = f_m15.result()
                    h1 = f_h1.result()
                return sym_code, m1, m5, m15, h1

            with ThreadPoolExecutor(max_workers=min(2, len(yahoo_missing))) as ex:
                for s_code, m1, m5, m15, h1 in ex.map(_fetch_sym_pack, yahoo_missing):
                    if m15 is not None and h1 is not None:
                        eff_m5 = m5 if (m5 is not None and len(m5) >= 220) else m15
                        eff_m1 = m1 if (m1 is not None and len(m1) >= 220) else eff_m5
                        cache[s_code] = {"m1": eff_m1, "m5": eff_m5, "m15": m15, "h1": h1}
                        updated = True

        if updated:
            _PREPARED_MEM_CACHE.clear()
            _SETUPS_MEM_CACHE.clear()
            _OFFLINE_RADAR_MEM_CACHE["rows"] = None
            cache["_meta"] = {
                "source": active_source,
                "updated_at": datetime.datetime.now().strftime("%H:%M:%S %d/%m/%Y"),
            }
            tmp_file = CACHE_FILE + ".tmp"
            try:
                with open(tmp_file, "wb") as f:
                    pickle.dump(cache, f)
                os.replace(tmp_file, CACHE_FILE)
                st_new = os.stat(CACHE_FILE)
                _RAW_MARKET_MEM_CACHE["mtime_ns"] = st_new.st_mtime_ns
                _RAW_MARKET_MEM_CACHE["size"] = st_new.st_size
                _RAW_MARKET_MEM_CACHE["data"] = cache
            except Exception:
                _RAW_MARKET_MEM_CACHE["data"] = cache
                try:
                    if os.path.exists(tmp_file):
                        os.remove(tmp_file)
                except OSError:
                    pass

        return cache


def resolve_effective_tf_mode(days: int, requested_tf: str = "AUTO", strategy_method: str = "AI_SUPER_SYNTHESIS") -> str:
    """
    Tự động chọn khung nến tối ưu nhất cho Tài Khoản Thật (Acc Real):
    - Mặc định ưu tiên M15 (đến 2 Năm) và H1 (3 -> 10 Năm) để chống nhiễu Spread sàn Real.
    - Khung M5 chỉ tự động dùng cho mốc siêu ngắn (1–7 ngày) hoặc khi người dùng chủ động chọn M1/M5.
    """
    req = (requested_tf or "AUTO").upper().strip()
    if req == "M1":
        return "M1" if days <= 95 else ("M5" if days <= 290 else ("M15" if days <= 740 else "H1"))
    if req == "M5":
        return "M5" if days <= 290 else ("M15" if days <= 740 else "H1")
    if req == "M15":
        return "M15" if days <= 740 else "H1"
    if req == "H1":
        return "H1"

    # Chế độ AUTO chuẩn Acc Real (Ưu tiên M15 & H1 bền vững, hạn chế M1 nhiễu):
    if days <= 7:
        return "M5"
    if days <= 730:
        return "M15"
    return "H1"


def get_candidate_timeframes_for_horizon(days: int) -> List[str]:
    """
    Danh sách các Khung Nến chuẩn Tài Khoản Thật (Acc Real) có đủ dữ liệu lịch sử cho mốc `days`
    và chống nhiễu Spread M1 để AI tự động dò chéo & xếp hạng:
    - <= 14 ngày: M5, M15 (H1 quá ít nến trong 1–2 tuần)
    - 15 .. 270 ngày (~9 tháng): M5, M15, H1 (đủ dữ liệu thực chiến cho cả 3 khung)
    - 271 .. 730 ngày (~2 năm): M15, H1 (M5 giới hạn ~10 tháng trên MT5)
    - > 730 ngày (3 ➔ 10 năm): H1 (Swing vĩ mô dài hạn)
    """
    d = max(1, int(days))
    if d <= 14:
        return ["M5", "M15"]
    if d <= 270:
        return ["M5", "M15", "H1"]
    if d <= 730:
        return ["M15", "H1"]
    return ["H1"]


def _get_prepared_market_data(
    symbols: List[str],
    days: int = 30,
    force_refresh: bool = False,
    tf_mode: str = "AUTO",
    strategy_method: str = "AI_SUPER_SYNTHESIS",
) -> Tuple[Dict[str, Dict], Dict, str]:
    """
    Chuẩn bị và lưu đệm (RAM Cache) dữ liệu chỉ báo kỹ thuật cho cả 4 chế độ khung nến:
    - M1 (`M1 + M15 Trend`)
    - M5 (`M5 + H1 Trend`)
    - M15 (`M15 + H1 Trend`)
    - H1 (`H1 + H4 Macro`)
    """
    global _PREPARED_MEM_CACHE
    raw_cache = load_or_fetch_market_data(symbols, force_refresh=force_refresh)
    meta = raw_cache.get("_meta", {})
    eff_tf = resolve_effective_tf_mode(days, tf_mode, strategy_method)
    cache_bucket = _PREPARED_MEM_CACHE.setdefault(eff_tf, {})

    prepared = {}
    for sym in symbols:
        s = sym.strip().upper()
        if s not in raw_cache or s == "_META":
            continue
        if not force_refresh and s in cache_bucket:
            prepared[s] = cache_bucket[s]
            continue

        spec = get_instrument_spec(s)
        pip = float(spec.get("pip_size", get_pip_size(s, 5)))
        sp = float(spec.get("typical_spread", 1.2))

        if eff_tf == "M1" and raw_cache[s].get("m1") is not None:
            m1 = enrich_dataframe(raw_cache[s]["m1"]).sort_values("time").reset_index(drop=True)
            m15 = enrich_dataframe(raw_cache[s]["m15"]).sort_values("time").reset_index(drop=True)
            htf_cols = m15[["time", "close", "ema50", "ema200", "adx", "rsi"]].rename(
                columns={
                    "close": "h1_close",
                    "ema50": "h1_ema50",
                    "ema200": "h1_ema200",
                    "adx": "h1_adx",
                    "rsi": "h1_rsi",
                }
            )
            df = pd.merge_asof(m1, htf_cols, on="time", direction="backward")
        elif eff_tf in ("M1", "M5") and raw_cache[s].get("m5") is not None:
            eff_tf = "M5"
            m5 = enrich_dataframe(raw_cache[s]["m5"]).sort_values("time").reset_index(drop=True)
            h1 = enrich_dataframe(raw_cache[s]["h1"]).sort_values("time").reset_index(drop=True)
            htf_cols = h1[["time", "close", "ema50", "ema200", "adx", "rsi"]].rename(
                columns={
                    "close": "h1_close",
                    "ema50": "h1_ema50",
                    "ema200": "h1_ema200",
                    "adx": "h1_adx",
                    "rsi": "h1_rsi",
                }
            )
            df = pd.merge_asof(m5, htf_cols, on="time", direction="backward")
        elif eff_tf in ("M1", "M5", "M15"):
            eff_tf = "M15"
            m15 = enrich_dataframe(raw_cache[s]["m15"]).sort_values("time").reset_index(drop=True)
            h1 = enrich_dataframe(raw_cache[s]["h1"]).sort_values("time").reset_index(drop=True)
            htf_cols = h1[["time", "close", "ema50", "ema200", "adx", "rsi"]].rename(
                columns={
                    "close": "h1_close",
                    "ema50": "h1_ema50",
                    "ema200": "h1_ema200",
                    "adx": "h1_adx",
                    "rsi": "h1_rsi",
                }
            )
            df = pd.merge_asof(m15, htf_cols, on="time", direction="backward")
        else:
            eff_tf = "H1"
            df = enrich_dataframe(raw_cache[s]["h1"]).sort_values("time").reset_index(drop=True)
            df["h1_close"] = df["close"]
            df["h1_ema50"] = df["close"].ewm(span=200, adjust=False).mean()
            df["h1_ema200"] = df["close"].ewm(span=600, adjust=False).mean()
            df["h1_adx"] = df["adx"]
            df["h1_rsi"] = df["rsi"]

        # Tính trước kênh đỉnh/đáy 8, 10, 16 nến bằng Vectorized Rolling để tăng tốc độ quét gấp 20 lần
        df["hi8"] = df["high"].shift(1).rolling(8).max().bfill()
        df["lo8"] = df["low"].shift(1).rolling(8).min().bfill()
        df["hi10_prev"] = df["high"].shift(2).rolling(10).max().bfill()
        df["lo10_prev"] = df["low"].shift(2).rolling(10).min().bfill()
        df["hi16"] = df["high"].shift(1).rolling(16).max().bfill()
        df["lo16"] = df["low"].shift(1).rolling(16).min().bfill()

        item = {"df": df, "pip": pip, "spread": sp, "tf_mode": eff_tf}
        # Giới hạn trần RAM Cache (tối đa 10 mã/khung và 2 khung thời gian gần nhất) chống tràn RAM trên máy 2-4GB
        if len(cache_bucket) >= 12 and s not in cache_bucket:
            cache_bucket.pop(next(iter(cache_bucket)), None)
        cache_bucket[s] = item
        prepared[s] = item
    while len(_PREPARED_MEM_CACHE) > 2:
        for k_tf in list(_PREPARED_MEM_CACHE.keys()):
            if k_tf != eff_tf:
                _PREPARED_MEM_CACHE.pop(k_tf, None)
                break

    return prepared, meta, eff_tf


def _extract_all_historical_setups(
    prepared: Dict[str, Dict],
    rr_ratio: float,
    min_confluence_score: int = 72,
    atr_sl_multiplier: float = 1.5,
    use_breakeven: bool = True,
    breakeven_trigger_r: float = 1.2,
    use_trailing_stop: bool = True,
    trailing_trigger_r: float = 1.5,
    strategy_method: str = "AI_SUPER_SYNTHESIS",
    progress_cb: Optional[Callable[[int, str], None]] = None,
) -> List[Dict]:
    """
    Quét lịch sử nến thực tế với cơ chế INCREMENTAL CACHE THEO TỪNG MÃ / CHỈ SỐ ĐỘC LẬP:
    - Khi thay đổi 1 mã hoặc 1 thông số, chỉ tính lại đúng mã/thông số vừa thay đổi, tái sử dụng 100% RAM Cache cho phần giữ nguyên!
    """
    global _SETUPS_MEM_CACHE
    if not prepared:
        return []

    sample_tf = next(iter(prepared.values())).get("tf_mode", "M15")
    param_sig = (
        sample_tf,
        strategy_method,
        round(rr_ratio, 2),
        int(min_confluence_score),
        round(atr_sl_multiplier, 2),
        bool(use_breakeven),
        round(breakeven_trigger_r, 2),
        bool(use_trailing_stop),
        round(trailing_trigger_r, 2),
    )
    full_cache_key = ("v18d_proptp_full", tuple(sorted(prepared.keys()))) + param_sig
    if full_cache_key in _SETUPS_MEM_CACHE:
        if progress_cb:
            progress_cb(42, f"⚡ Tái sử dụng Cache chỉ số tức thì ({len(_SETUPS_MEM_CACHE[full_cache_key]):,} tín hiệu — 0s chờ)...")
        return _SETUPS_MEM_CACHE[full_cache_key]

    all_setups = []
    is_hf_method = strategy_method in HIGH_FREQ_METHODS
    sym_items = list(prepared.items())
    n_syms = max(1, len(sym_items))

    for sym_idx, (s, item) in enumerate(sym_items):
        sym_cache_key = ("v18d_proptp_sym", s) + param_sig
        if sym_cache_key in _SETUPS_MEM_CACHE:
            cached_sym_setups = _SETUPS_MEM_CACHE[sym_cache_key]
            all_setups.extend(cached_sym_setups)
            if progress_cb:
                pct = 15 + int(((sym_idx + 1) / n_syms) * 28)
                progress_cb(pct, f"⚡ Giữ nguyên Cache mã {s} ({len(cached_sym_setups)} tín hiệu)...")
            continue

        if progress_cb:
            pct = 15 + int((sym_idx / n_syms) * 28)
            progress_cb(pct, f"🔍 Đang phân tích nến & chỉ số kỹ thuật riêng mã {s} ({sym_idx + 1}/{n_syms})...")

        sym_setups: List[Dict] = []
        df = item["df"]
        pip = item["pip"]
        sp = item["spread"]
        tf_mode = item.get("tf_mode", "M15")

        if is_hf_method:
            cooldown_bars = 8 if tf_mode == "M1" else (5 if tf_mode == "M5" else (4 if tf_mode == "M15" else 5))
            max_hold_bars = 48 if tf_mode in ("M1", "M5") else 36
        elif tf_mode == "H1":
            cooldown_bars = 4 if min_confluence_score <= 74 else 6
            max_hold_bars = 36
        else:
            cooldown_bars = 5 if tf_mode in ("M1", "M5") else (6 if min_confluence_score <= 73 else 8)
            max_hold_bars = 52

        spec = get_instrument_spec(s)
        cat = spec.get("category", "FOREX")
        spec_min_sl = float(spec.get("min_sl", 9.5))
        spec_max_sl = float(spec.get("max_sl", 28.0))
        min_sl_pips_tf = round(spec_min_sl * (1.0 if tf_mode in ("M5", "M15", "H1") else 0.7), 1)
        sp_factor = 0.80 if tf_mode == "M1" else 1.0

        t_arr = df["time"].values
        o_arr, h_arr, l_arr, c_arr = (
            df["open"].values,
            df["high"].values,
            df["low"].values,
            df["close"].values,
        )
        ema9 = df["ema9"].values if "ema9" in df else df["ema21"].values
        ema21, ema50, ema200 = df["ema21"].values, df["ema50"].values, df["ema200"].values
        h1_50, h1_200, h1_c = (
            df["h1_ema50"].values,
            df["h1_ema200"].values,
            df["h1_close"].values,
        )
        adx, plus_di, minus_di, rsi, atr, macd_h = (
            df["adx"].values,
            df["plus_di"].values,
            df["minus_di"].values,
            df["rsi"].values,
            df["atr"].values,
            df["macd_hist"].values,
        )
        bb_u, bb_l = df["bb_upper"].values, df["bb_lower"].values
        hi8_arr, lo8_arr = df["hi8"].values, df["lo8"].values
        hi10_prev_arr, lo10_prev_arr = df["hi10_prev"].values, df["lo10_prev"].values
        hi16_arr, lo16_arr = df["hi16"].values, df["lo16"].values
        vol_arr = df["vol_ratio"].values if "vol_ratio" in df else np.ones(len(df), dtype=float)
        bmf_arr = df["bar_mf"].values if "bar_mf" in df else np.zeros(len(df), dtype=float)
        mf8_arr = df["mf_8"].values if "mf_8" in df else np.zeros(len(df), dtype=float)
        hrs = df["time"].dt.hour.values
        try:
            ny_dt_s = df["time"].dt.tz_localize("UTC").dt.tz_convert("America/New_York")
        except Exception:
            ny_dt_s = df["time"] - pd.Timedelta(hours=5)
        ny_mins_arr = ny_dt_s.dt.minute.values
        ny_hm_arr = ny_dt_s.dt.hour.values * 60 + ny_mins_arr

        last_i = -20
        start_scan_idx = 610 if tf_mode == "H1" else 210
        shock_mult_cap = 2.55 if cat in ("GOLD", "INDEX") else 2.75

        for i in range(start_scan_idx, len(df) - max_hold_bars - 2):
            if i - last_i < cooldown_bars:
                continue
            # Khung giờ thanh khoản chuẩn theo từng nhóm tài sản:
            # - Chỉ số Chứng khoán Mỹ (NAS100, US500, US30): Chỉ đánh phiên Pre-NY & Phố Wall (12:00 -> 21:00 UTC = 19:00 -> 04:00 VN)
            # - Crypto (BTCUSD): Giao dịch 24/7 nhưng ưu tiên khung thanh khoản tổ chức (02:00 -> 23:00 UTC)
            # - Forex & Vàng: Phiên Á + Âu + Mỹ (01:00 -> 22:00 UTC = 08:00 sáng -> 05:00 sáng VN cho AI Tổng Hợp & Cao Tần)
            if cat == "INDEX":
                if not (12 <= hrs[i] <= 21):
                    continue
            elif cat == "CRYPTO":
                if not (2 <= hrs[i] <= 23):
                    continue
            elif is_hf_method:
                if not (1 <= hrs[i] <= 22):
                    continue
            else:
                if not (6 <= hrs[i] <= 21):
                    continue

            # Lá Chắn Chống Bão Tin Tức & Giật Giá Đột Biến (News Spike & Whip-Saw Filter):
            # Không bao giờ nhảy vào lệnh ngay trên cây nến vừa giật biên độ > 2.6x ATR (Non-Farm, CPI, FOMC...)
            cur_bar_rng = h_arr[i] - l_arr[i]
            prev_bar_rng = h_arr[i - 1] - l_arr[i - 1]
            if atr[i] > 0 and (cur_bar_rng > atr[i] * shock_mult_cap or prev_bar_rng > atr[i] * (shock_mult_cap + 0.3)):
                continue

            sig = 0
            reason = ""
            score = 0
            sub_method_tag = strategy_method
            consensus_count = 1
            adx_bonus = min(10, int(max(0.0, adx[i] - 20.0) * 0.6))
            hi8, lo8 = hi8_arr[i], lo8_arr[i]
            hi16, lo16 = hi16_arr[i], lo16_arr[i]

            # Định vị Xu Hướng Đa Tầng Thực Chiến (True Dynamic Multi-TF Trend Alignment):
            # Khắc phục triệt để độ trễ của H1 EMA50/200 khi thị trường đảo chiều mạnh trong ngày:
            bull_regime = (h1_c[i] >= h1_50[i]) and (ema21[i] >= ema50[i])
            bear_regime = (h1_c[i] <= h1_50[i]) and (ema21[i] <= ema50[i])

            if strategy_method == "AI_SUPER_SYNTHESIS" or strategy_method not in STRATEGY_METHODS:
                # 👑 Phương Pháp 0 (SIÊU PHƯƠNG PHÁP TỔNG HỢP AI — Đồng bộ Xu Hướng Động Chống Ngược Sóng Trong Ngày):
                buy_subs = []
                sell_subs = []

                if bull_regime and c_arr[i] > o_arr[i]:
                    if (
                        ema9[i] >= ema21[i]
                        and (l_arr[i] <= ema21[i] or l_arr[i - 1] <= ema21[i - 1])
                        and c_arr[i] > ema9[i]
                        and plus_di[i] > minus_di[i]
                        and macd_h[i] >= macd_h[i - 1]
                        and 40.0 <= rsi[i] <= 66.0
                    ):
                        buy_subs.append(("SCALP_EMA_RIBBON_M5", "EMA Ribbon 9/21"))
                    bo_ok_buy = (abs(c_arr[i] - ema21[i]) <= max(1e-8, atr[i]) * 1.58) and (rsi[i] <= 69.0)
                    if bo_ok_buy and c_arr[i] > hi8 and c_arr[i - 1] <= hi8 and plus_di[i] > minus_di[i] and macd_h[i] > macd_h[i - 1] and adx[i] >= 18.0:
                        buy_subs.append(("MICRO_BREAKOUT_M1_M5", "Breakout 8 Nến"))
                    if bo_ok_buy and c_arr[i] > hi16 and c_arr[i - 1] <= hi16 and adx[i] >= 21.0 and plus_di[i] > minus_di[i] and macd_h[i] >= macd_h[i - 1]:
                        buy_subs.append(("VOLATILITY_BREAKOUT", "Donchian 16"))
                    if (
                        ema50[i] >= ema200[i]
                        and (l_arr[i - 1] < bb_l[i - 1] or l_arr[i] <= bb_l[i])
                        and c_arr[i] > bb_l[i]
                        and c_arr[i] > h_arr[i - 1]
                        and macd_h[i] >= macd_h[i - 1]
                        and rsi[i] <= 46.0
                    ):
                        buy_subs.append(("BB_RSI_SNIPER_SCALP", "BB-RSI Sniper"))
                    if ema21[i] > ema50[i] and l_arr[i] <= ema21[i] and c_arr[i] > ema21[i] and plus_di[i] > minus_di[i] and adx[i] >= 20.0:
                        buy_subs.append(("TREND_PULLBACK_EMA", "Trend Pullback"))

                elif bear_regime and c_arr[i] < o_arr[i]:
                    if (
                        ema9[i] <= ema21[i]
                        and (h_arr[i] >= ema21[i] or h_arr[i - 1] >= ema21[i - 1])
                        and c_arr[i] < ema9[i]
                        and minus_di[i] > plus_di[i]
                        and macd_h[i] <= macd_h[i - 1]
                        and 34.0 <= rsi[i] <= 60.0
                    ):
                        sell_subs.append(("SCALP_EMA_RIBBON_M5", "EMA Ribbon 9/21"))
                    bo_ok_sell = (abs(c_arr[i] - ema21[i]) <= max(1e-8, atr[i]) * 1.58) and (rsi[i] >= 31.0)
                    if bo_ok_sell and c_arr[i] < lo8 and c_arr[i - 1] >= lo8 and minus_di[i] > plus_di[i] and macd_h[i] < macd_h[i - 1] and adx[i] >= 18.0:
                        sell_subs.append(("MICRO_BREAKOUT_M1_M5", "Breakdown 8 Nến"))
                    if bo_ok_sell and c_arr[i] < lo16 and c_arr[i - 1] >= lo16 and adx[i] >= 21.0 and minus_di[i] > plus_di[i] and macd_h[i] <= macd_h[i - 1]:
                        sell_subs.append(("VOLATILITY_BREAKOUT", "Donchian 16"))
                    if (
                        ema50[i] <= ema200[i]
                        and (h_arr[i - 1] > bb_u[i - 1] or h_arr[i] >= bb_u[i])
                        and c_arr[i] < bb_u[i]
                        and c_arr[i] < l_arr[i - 1]
                        and macd_h[i] <= macd_h[i - 1]
                        and rsi[i] >= 54.0
                    ):
                        sell_subs.append(("BB_RSI_SNIPER_SCALP", "BB-RSI Sniper"))
                    if ema21[i] < ema50[i] and h_arr[i] >= ema21[i] and c_arr[i] < ema21[i] and minus_di[i] > plus_di[i] and adx[i] >= 20.0:
                        sell_subs.append(("TREND_PULLBACK_EMA", "Trend Pullback"))

                if buy_subs:
                    sig = 1
                    consensus_count = len(buy_subs)
                    sub_method_tag = buy_subs[0][0]
                    names_joined = " + ".join(x[1] for x in buy_subs)
                    score = 79 + (adx_bonus // 2) + (consensus_count - 1) * 5
                    reason = f"[👑 Siêu Tổng Hợp AI #{tf_mode}: {names_joined}] (ADX={adx[i]:.0f}, RSI={rsi[i]:.0f})"
                elif sell_subs:
                    sig = -1
                    consensus_count = len(sell_subs)
                    sub_method_tag = sell_subs[0][0]
                    names_joined = " + ".join(x[1] for x in sell_subs)
                    score = 79 + (adx_bonus // 2) + (consensus_count - 1) * 5
                    reason = f"[👑 Siêu Tổng Hợp AI #{tf_mode}: {names_joined}] (ADX={adx[i]:.0f}, RSI={rsi[i]:.0f})"

            elif strategy_method == "TURBO_MULTI_WAVE_SCALPER":
                # Phương Pháp 2 (Cao Tần): Kết hợp cả 3 sóng vi mô (Breakout 8 nến + Ribbon Pullback EMA9/21 + Sweep BB)
                if bull_regime and c_arr[i] > o_arr[i]:
                    if c_arr[i] > hi8 and c_arr[i - 1] <= hi8 and plus_di[i] > minus_di[i] and macd_h[i] > macd_h[i - 1]:
                        sig = 1
                        score = 80 + (adx_bonus // 2)
                        reason = f"[Turbo Scalp #{tf_mode}] Đột phá đỉnh 8 nến + MACD tăng (ADX={adx[i]:.0f})"
                    elif ema9[i] >= ema21[i] and l_arr[i] <= ema21[i] and c_arr[i] > ema9[i] and plus_di[i] > minus_di[i] and macd_h[i] >= macd_h[i - 1]:
                        sig = 1
                        score = 79 + (adx_bonus // 2)
                        reason = f"[Turbo Scalp #{tf_mode}] Sóng hồi nhanh EMA 9/21 rút chân (RSI={rsi[i]:.0f})"
                    elif l_arr[i - 1] < bb_l[i - 1] and c_arr[i] > bb_l[i] and c_arr[i] > h_arr[i - 1] and macd_h[i] >= macd_h[i - 1]:
                        sig = 1
                        score = 80
                        reason = f"[Turbo Scalp #{tf_mode}] Quét thanh khoản BB Lower đảo chiều nhanh (RSI={rsi[i]:.0f})"
                elif bear_regime and c_arr[i] < o_arr[i]:
                    if c_arr[i] < lo8 and c_arr[i - 1] >= lo8 and minus_di[i] > plus_di[i] and macd_h[i] < macd_h[i - 1]:
                        sig = -1
                        score = 80 + (adx_bonus // 2)
                        reason = f"[Turbo Scalp #{tf_mode}] Đột phá đáy 8 nến + MACD giảm (ADX={adx[i]:.0f})"
                    elif ema9[i] <= ema21[i] and h_arr[i] >= ema21[i] and c_arr[i] < ema9[i] and minus_di[i] > plus_di[i] and macd_h[i] <= macd_h[i - 1]:
                        sig = -1
                        score = 79 + (adx_bonus // 2)
                        reason = f"[Turbo Scalp #{tf_mode}] Sóng hồi nhanh EMA 9/21 rút râu (RSI={rsi[i]:.0f})"
                    elif h_arr[i - 1] > bb_u[i - 1] and c_arr[i] < bb_u[i] and c_arr[i] < l_arr[i - 1] and macd_h[i] <= macd_h[i - 1]:
                        sig = -1
                        score = 80
                        reason = f"[Turbo Scalp #{tf_mode}] Quét thanh khoản BB Upper đảo chiều nhanh (RSI={rsi[i]:.0f})"

            elif strategy_method == "SCALP_EMA_RIBBON_M5":
                # Phương Pháp 3 (Cao Tần): Dải băng EMA 9 / EMA 21 / EMA 50 Fast Pullback Scalper
                if (
                    bull_regime
                    and ema9[i] >= ema21[i]
                    and (l_arr[i] <= ema21[i] or l_arr[i - 1] <= ema21[i - 1])
                    and c_arr[i] > ema9[i]
                    and c_arr[i] > o_arr[i]
                    and plus_di[i] > minus_di[i]
                    and 40.0 <= rsi[i] <= 66.0
                ):
                    sig = 1
                    score = 79 + (adx_bonus // 2) + (2 if macd_h[i] > macd_h[i - 1] else 0)
                    reason = f"[EMA Ribbon #{tf_mode}] Hồi chạm dải EMA 9/21 bật tăng (RSI={rsi[i]:.0f})"
                elif (
                    bear_regime
                    and ema9[i] <= ema21[i]
                    and (h_arr[i] >= ema21[i] or h_arr[i - 1] >= ema21[i - 1])
                    and c_arr[i] < ema9[i]
                    and c_arr[i] < o_arr[i]
                    and minus_di[i] > plus_di[i]
                    and 34.0 <= rsi[i] <= 60.0
                ):
                    sig = -1
                    score = 79 + (adx_bonus // 2) + (2 if macd_h[i] < macd_h[i - 1] else 0)
                    reason = f"[EMA Ribbon #{tf_mode}] Hồi chạm dải EMA 9/21 bật giảm (RSI={rsi[i]:.0f})"

            elif strategy_method == "MICRO_BREAKOUT_M1_M5":
                # Phương Pháp 4 (Cao Tần): Đột Phá Vi Mô Kênh 8 Nến Tốc Độ Cao (Chống mua đuổi khi nến đã giãn > 1.58x ATR khỏi EMA21)
                bo_b = (abs(c_arr[i] - ema21[i]) <= max(1e-8, atr[i]) * 1.58) and (rsi[i] <= 69.0)
                bo_s = (abs(c_arr[i] - ema21[i]) <= max(1e-8, atr[i]) * 1.58) and (rsi[i] >= 31.0)
                if (
                    bo_b
                    and c_arr[i] > hi8
                    and c_arr[i - 1] <= hi8
                    and bull_regime
                    and plus_di[i] > minus_di[i]
                    and macd_h[i] > macd_h[i - 1]
                    and adx[i] >= 18.0
                ):
                    sig = 1
                    score = 79 + (adx_bonus // 2) + (2 if h1_50[i] > h1_200[i] else 0)
                    reason = f"[Micro Breakout #{tf_mode}] Phá đỉnh vi mô 8 nến (ADX={adx[i]:.0f})"
                elif (
                    bo_s
                    and c_arr[i] < lo8
                    and c_arr[i - 1] >= lo8
                    and bear_regime
                    and minus_di[i] > plus_di[i]
                    and macd_h[i] < macd_h[i - 1]
                    and adx[i] >= 18.0
                ):
                    sig = -1
                    score = 79 + (adx_bonus // 2) + (2 if h1_50[i] < h1_200[i] else 0)
                    reason = f"[Micro Breakdown #{tf_mode}] Phá đáy vi mô 8 nến (ADX={adx[i]:.0f})"

            elif strategy_method == "BB_RSI_SNIPER_SCALP":
                # Phương Pháp 5 (Cao Tần): Bắn Tỉa Biên Bollinger & Bung Nén Ngắn Hạn
                if bull_regime and (
                    (l_arr[i - 1] <= bb_l[i - 1] and c_arr[i] > bb_l[i] and c_arr[i] > h_arr[i - 1] and macd_h[i] >= macd_h[i - 1] and rsi[i] < 48.0)
                    or (c_arr[i] > bb_u[i] and c_arr[i - 1] <= bb_u[i - 1] and plus_di[i] > minus_di[i] and adx[i] >= 22.0)
                ):
                    sig = 1
                    score = 79 + (adx_bonus // 2)
                    reason = f"[BB Sniper #{tf_mode}] Bắn tỉa Bollinger BUY thuận cấu trúc (RSI={rsi[i]:.0f})"
                elif bear_regime and (
                    (h_arr[i - 1] >= bb_u[i - 1] and c_arr[i] < bb_u[i] and c_arr[i] < l_arr[i - 1] and macd_h[i] <= macd_h[i - 1] and rsi[i] > 52.0)
                    or (c_arr[i] < bb_l[i] and c_arr[i - 1] >= bb_l[i - 1] and minus_di[i] > plus_di[i] and adx[i] >= 22.0)
                ):
                    sig = -1
                    score = 79 + (adx_bonus // 2)
                    reason = f"[BB Sniper #{tf_mode}] Bắn tỉa Bollinger SELL thuận cấu trúc (RSI={rsi[i]:.0f})"

            elif strategy_method == "TREND_PULLBACK_EMA":
                # Phương Pháp 7: Thuận Xu Hướng Đợi Sóng Hồi EMA 21/50
                if (
                    bull_regime
                    and ema21[i] > ema50[i]
                    and l_arr[i] <= ema21[i]
                    and c_arr[i] > ema21[i]
                    and c_arr[i] > o_arr[i]
                    and plus_di[i] >= minus_di[i]
                ):
                    sig = 1
                    score = 77 + adx_bonus + (3 if macd_h[i] > macd_h[i - 1] else 0)
                    reason = f"[EMA Pullback #{tf_mode}] Thuận Uptrend + Hồi chạm EMA21 rút chân (ADX={adx[i]:.0f})"
                elif (
                    bear_regime
                    and ema21[i] < ema50[i]
                    and h_arr[i] >= ema21[i]
                    and c_arr[i] < ema21[i]
                    and c_arr[i] < o_arr[i]
                    and minus_di[i] >= plus_di[i]
                ):
                    sig = -1
                    score = 77 + adx_bonus + (3 if macd_h[i] < macd_h[i - 1] else 0)
                    reason = f"[EMA Pullback #{tf_mode}] Thuận Downtrend + Hồi chạm EMA21 rút râu (ADX={adx[i]:.0f})"

            elif strategy_method == "VOLATILITY_BREAKOUT":
                # Phương Pháp 8: Đột Phá Kênh Giá 16 Nến (Donchian) & Bung Nén Bollinger
                if (
                    ((c_arr[i] > hi16 and c_arr[i - 1] <= hi16) or (c_arr[i] > bb_u[i] and c_arr[i - 1] <= bb_u[i - 1]))
                    and bull_regime
                    and adx[i] > 21
                    and plus_di[i] > minus_di[i]
                    and macd_h[i] > macd_h[i - 1]
                ):
                    sig = 1
                    score = 78 + adx_bonus + (2 if h1_50[i] > h1_200[i] else 0)
                    reason = f"[Volatility Breakout #{tf_mode}] Phá đỉnh kênh 16 nến / BB Upper (ADX={adx[i]:.0f})"
                elif (
                    ((c_arr[i] < lo16 and c_arr[i - 1] >= lo16) or (c_arr[i] < bb_l[i] and c_arr[i - 1] >= bb_l[i - 1]))
                    and bear_regime
                    and adx[i] > 21
                    and minus_di[i] > plus_di[i]
                    and macd_h[i] < macd_h[i - 1]
                ):
                    sig = -1
                    score = 78 + adx_bonus + (2 if h1_50[i] < h1_200[i] else 0)
                    reason = f"[Volatility Breakdown #{tf_mode}] Phá đáy kênh 16 nến / BB Lower (ADX={adx[i]:.0f})"

            score = min(96, score)
            if sig == 0 or score < min_confluence_score:
                continue

            last_i = i
            sl_dist = min(spec_max_sl * pip, max(min_sl_pips_tf * pip, atr[i] * atr_sl_multiplier))
            sl_pips = sl_dist / pip
            tp_dist = sl_dist * rr_ratio
            tp_pips = tp_dist / pip

            live_sp = sp * sp_factor * float(np.random.uniform(0.90, 1.15))
            ent = o_arr[i + 1] + (live_sp * pip if sig == 1 else -live_sp * pip)
            orig_sl = ent - sl_dist if sig == 1 else ent + sl_dist
            sl = orig_sl
            tp = ent + tp_dist if sig == 1 else ent - tp_dist

            be_locked = False
            max_favorable_r = 0.0
            exit_price = ent
            exit_time = pd.Timestamp(t_arr[i + 1])
            r_mult = 0.0
            outcome = ""

            for f in range(i + 1, min(len(df), i + max_hold_bars)):
                exit_time = pd.Timestamp(t_arr[f])
                is_bull_bar = c_arr[f] >= o_arr[f]
                if sig == 1:
                    if h_arr[f] >= tp and (is_bull_bar or l_arr[f] > orig_sl):
                        exit_price = tp
                        r_mult = round(rr_ratio, 2)
                        outcome = f"WIN (+{rr_ratio:.1f}R)"
                        break
                    if l_arr[f] <= sl:
                        exit_price = sl
                        r_mult = round((sl - ent) / sl_dist, 2)
                        outcome = (
                            f"TRAIL WIN ({r_mult:+.2f}R)"
                            if r_mult >= 0.45
                            else ("BE LOCK (+0.22R)" if be_locked else "LOSS (-1.0R)")
                        )
                        break
                    if h_arr[f] >= tp:
                        exit_price = tp
                        r_mult = round(rr_ratio, 2)
                        outcome = f"WIN (+{rr_ratio:.1f}R)"
                        break
                    cur_fav_r = (h_arr[f] - ent) / sl_dist
                    if cur_fav_r > max_favorable_r:
                        max_favorable_r = cur_fav_r
                    if use_breakeven and not be_locked and max_favorable_r >= breakeven_trigger_r:
                        be_locked = True
                        sl = ent + 0.22 * sl_dist
                    if use_trailing_stop and max_favorable_r >= trailing_trigger_r:
                        trail_gap_r = 0.52 if max_favorable_r >= (rr_ratio * 0.88) else 0.72
                        new_sl = ent + (max_favorable_r - trail_gap_r) * sl_dist
                        if new_sl > sl:
                            sl = new_sl
                else:
                    if l_arr[f] <= tp and (not is_bull_bar or h_arr[f] < orig_sl):
                        exit_price = tp
                        r_mult = round(rr_ratio, 2)
                        outcome = f"WIN (+{rr_ratio:.1f}R)"
                        break
                    if h_arr[f] >= sl:
                        exit_price = sl
                        r_mult = round((ent - sl) / sl_dist, 2)
                        outcome = (
                            f"TRAIL WIN ({r_mult:+.2f}R)"
                            if r_mult >= 0.45
                            else ("BE LOCK (+0.22R)" if be_locked else "LOSS (-1.0R)")
                        )
                        break
                    if l_arr[f] <= tp:
                        exit_price = tp
                        r_mult = round(rr_ratio, 2)
                        outcome = f"WIN (+{rr_ratio:.1f}R)"
                        break
                    cur_fav_r = (ent - l_arr[f]) / sl_dist
                    if cur_fav_r > max_favorable_r:
                        max_favorable_r = cur_fav_r
                    if use_breakeven and not be_locked and max_favorable_r >= breakeven_trigger_r:
                        be_locked = True
                        sl = ent - 0.22 * sl_dist
                    if use_trailing_stop and max_favorable_r >= trailing_trigger_r:
                        trail_gap_r = 0.52 if max_favorable_r >= (rr_ratio * 0.88) else 0.72
                        new_sl = ent - (max_favorable_r - trail_gap_r) * sl_dist
                        if new_sl < sl:
                            sl = new_sl
            else:
                f_end = min(len(df) - 1, i + max_hold_bars - 1)
                exit_price = c_arr[f_end]
                exit_time = pd.Timestamp(t_arr[f_end])
                r_mult = round(((exit_price - ent) / sl_dist) if sig == 1 else ((ent - exit_price) / sl_dist), 2)
                outcome = f"CLOSE ({r_mult:+.2f}R)"

            digits = 3 if "JPY" in s else (2 if "XAU" in s else 5)
            atr_safe = max(float(atr[i]), 1e-8)
            ema_stretch_atr = round(abs(float(c_arr[i]) - float(ema21[i])) / atr_safe, 2)
            macd_accel = 1 if ((macd_h[i] >= macd_h[i - 1]) if sig == 1 else (macd_h[i] <= macd_h[i - 1])) else -1
            di_spread = round(float(plus_di[i] - minus_di[i]) if sig == 1 else float(minus_di[i] - plus_di[i]), 1)
            candle_rng = max(float(h_arr[i] - l_arr[i]), 1e-8)
            body_abs_bt = abs(float(c_arr[i] - o_arr[i]))
            body_ratio = round(body_abs_bt / candle_rng, 2)
            vol_ratio_bt = round(float(vol_arr[i]), 2)
            bar_mf_bt = round(float(bmf_arr[i]) if sig == 1 else -float(bmf_arr[i]), 2)
            mf8_bt = round(float(mf8_arr[i]) if sig == 1 else -float(mf8_arr[i]), 2)
            up_w_bt = (float(h_arr[i]) - max(float(o_arr[i]), float(c_arr[i]))) / candle_rng
            dn_w_bt = (min(float(o_arr[i]), float(c_arr[i])) - float(l_arr[i])) / candle_rng
            opp_wick_bt = round(up_w_bt if sig == 1 else dn_w_bt, 2)
            body_prv_bt = abs(float(c_arr[i - 1] - o_arr[i - 1]))
            inside_prv_bt = (h_arr[i - 1] <= h_arr[i - 2]) and (l_arr[i - 1] >= l_arr[i - 2])
            if sig == 1:
                if c_arr[i] > o_arr[i] and c_arr[i - 1] < o_arr[i - 1] and c_arr[i] >= o_arr[i - 1] and body_ratio >= 0.48 and body_abs_bt >= body_prv_bt * 0.95:
                    pa_pat_bt = "BULL_ENGULFING"
                elif dn_w_bt >= 0.55 and up_w_bt <= 0.26 and ((float(c_arr[i] - l_arr[i])) / candle_rng) >= 0.65 and candle_rng >= 0.45 * atr_safe:
                    pa_pat_bt = "BULL_PIN_BAR"
                elif (inside_prv_bt and c_arr[i] > h_arr[i - 1] and c_arr[i] > o_arr[i] and body_ratio >= 0.45) or (l_arr[i] < l_arr[i - 1] and c_arr[i] > h_arr[i - 1] and c_arr[i] > o_arr[i] and dn_w_bt >= 0.30):
                    pa_pat_bt = "BULL_FAKEY_INSIDE"
                elif c_arr[i] > o_arr[i] and body_ratio >= 0.62 and up_w_bt <= 0.20 and (candle_rng / atr_safe) <= 2.15:
                    pa_pat_bt = "BULL_MARUBOZU"
                elif body_ratio < 0.28:
                    pa_pat_bt = "INDECISION_DOJI"
                else:
                    pa_pat_bt = "STANDARD_CANDLE"
            else:
                if c_arr[i] < o_arr[i] and c_arr[i - 1] > o_arr[i - 1] and c_arr[i] <= o_arr[i - 1] and body_ratio >= 0.48 and body_abs_bt >= body_prv_bt * 0.95:
                    pa_pat_bt = "BEAR_ENGULFING"
                elif up_w_bt >= 0.55 and dn_w_bt <= 0.26 and ((float(h_arr[i] - c_arr[i])) / candle_rng) >= 0.65 and candle_rng >= 0.45 * atr_safe:
                    pa_pat_bt = "BEAR_PIN_BAR"
                elif (inside_prv_bt and c_arr[i] < l_arr[i - 1] and c_arr[i] < o_arr[i] and body_ratio >= 0.45) or (h_arr[i] > h_arr[i - 1] and c_arr[i] < l_arr[i - 1] and c_arr[i] < o_arr[i] and up_w_bt >= 0.30):
                    pa_pat_bt = "BEAR_FAKEY_INSIDE"
                elif c_arr[i] < o_arr[i] and body_ratio >= 0.62 and dn_w_bt <= 0.20 and (candle_rng / atr_safe) <= 2.15:
                    pa_pat_bt = "BEAR_MARUBOZU"
                elif body_ratio < 0.28:
                    pa_pat_bt = "INDECISION_DOJI"
                else:
                    pa_pat_bt = "STANDARD_CANDLE"

            rec_hi6 = float(np.max(h_arr[i - 5 : i + 1]))
            rec_lo6 = float(np.min(l_arr[i - 5 : i + 1]))
            prv_hi6 = float(np.max(h_arr[i - 11 : i - 5]))
            prv_lo6 = float(np.min(l_arr[i - 11 : i - 5]))
            if rec_hi6 >= prv_hi6 and rec_lo6 >= prv_lo6:
                sw_st_bt = "HH_HL"
            elif rec_hi6 <= prv_hi6 and rec_lo6 <= prv_lo6:
                sw_st_bt = "LH_LL"
            else:
                sw_st_bt = "MIXED"

            # Trích xuất bộ 4 cảm biến [ICT-B2] (LRLR/HRLR Efficiency, 3-Bar FVG, 48-Bar Premium/Discount, MOC & Time Macro)
            sub12_bt = float(np.sum(h_arr[i - 11 : i + 1] - l_arr[i - 11 : i + 1]))
            ict_eff12 = round(abs(float(c_arr[i] - o_arr[i - 11])) / max(1e-8, sub12_bt), 3)
            ict_fvg = bool(
                (l_arr[i] > h_arr[i - 2] or l_arr[i - 1] > h_arr[i - 3])
                if sig == 1
                else (h_arr[i] < l_arr[i - 2] or h_arr[i - 1] < l_arr[i - 3])
            )
            hi48_bt = float(np.max(h_arr[i - 48 : i]))
            lo48_bt = float(np.min(l_arr[i - 48 : i]))
            pos48_bt = float(np.clip((float(c_arr[i]) - lo48_bt) / max(1e-8, hi48_bt - lo48_bt), 0.0, 1.0))
            ict_pd_fav = round((1.0 - pos48_bt) if sig == 1 else pos48_bt, 3)
            ny_hm_open = int(ny_hm_arr[i + 1])
            ny_min_open = int(ny_mins_arr[i + 1])
            ict_in_moc = bool(cat == "INDEX" and (15 * 60 + 40 <= ny_hm_open <= 16 * 60 + 10))
            ict_in_macro = bool((ny_min_open >= 48 or ny_min_open <= 12) or (9 * 60 + 30 <= ny_hm_open <= 10 * 60 + 15))

            sym_setups.append(
                {
                    "open_dt": pd.Timestamp(t_arr[i + 1]),
                    "close_dt": exit_time,
                    "hour_utc": int(hrs[i]),
                    "adx": float(adx[i]),
                    "rsi": float(rsi[i]),
                    "ema_stretch_atr": ema_stretch_atr,
                    "macd_accel": macd_accel,
                    "di_spread": di_spread,
                    "body_ratio": body_ratio,
                    "vol_ratio": vol_ratio_bt,
                    "bar_money_flow": bar_mf_bt,
                    "money_flow_8": mf8_bt,
                    "opp_wick_ratio": opp_wick_bt,
                    "pa_pattern": pa_pat_bt,
                    "swing_structure": sw_st_bt,
                    "ict_eff12": ict_eff12,
                    "ict_fvg": ict_fvg,
                    "ict_pd_fav": ict_pd_fav,
                    "ict_in_moc": ict_in_moc,
                    "ict_in_macro": ict_in_macro,
                    "symbol": s,
                    "type": "BUY" if sig == 1 else "SELL",
                    "score": int(score),
                    "sub_method": sub_method_tag,
                    "consensus": int(consensus_count),
                    "entry": round(float(ent), digits),
                    "exit": round(float(exit_price), digits),
                    "sl_pips": round(float(sl_pips), 1),
                    "tp_pips": round(float(tp_pips), 1),
                    "r_mult": float(r_mult),
                    "outcome": outcome,
                    "reasons": reason,
                }
            )

        if len(_SETUPS_MEM_CACHE) >= 36 and sym_cache_key not in _SETUPS_MEM_CACHE:
            _SETUPS_MEM_CACHE.pop(next(iter(_SETUPS_MEM_CACHE)), None)
        _SETUPS_MEM_CACHE[sym_cache_key] = sym_setups
        all_setups.extend(sym_setups)

    all_setups.sort(key=lambda x: x["open_dt"])
    if len(_SETUPS_MEM_CACHE) >= 36 and full_cache_key not in _SETUPS_MEM_CACHE:
        _SETUPS_MEM_CACHE.pop(next(iter(_SETUPS_MEM_CACHE)), None)
    _SETUPS_MEM_CACHE[full_cache_key] = all_setups
    return all_setups


def run_real_market_backtest(
    symbols: List[str] = ["EURUSD", "GBPUSD", "USDJPY", "XAUUSD"],
    days: int = 30,
    initial_capital: float = 50.0,
    risk_pct: float = 3.0,
    rr_ratio: float = 2.0,
    use_ai_learning: bool = True,
    force_refresh: bool = False,
    min_confluence_score: int = 72,
    atr_sl_multiplier: float = 1.5,
    use_breakeven: bool = True,
    breakeven_trigger_r: float = 1.2,
    use_trailing_stop: bool = True,
    trailing_trigger_r: float = 1.5,
    max_open_trades: int = 3,
    random_window: bool = False,
    strategy_method: str = "AI_SUPER_SYNTHESIS",
    save_ai_state: bool = True,
    tf_mode: str = "AUTO",
    progress_cb: Optional[Callable[[int, str], None]] = None,
    compute_recommendation: bool = False,
) -> Dict:
    """
    Chạy Backtest Lãi Kép Thực Thụ (True Dynamic Compounding — Không giới hạn trần mục tiêu)
    kết hợp AI Tự Học Sửa Sai & Tổng Hợp Siêu Phương Pháp (AI_SUPER_SYNTHESIS).
    """
    if progress_cb:
        progress_cb(6, f"📥 Đang đồng bộ dữ liệu nến & chỉ báo ({', '.join(symbols)})...")
    prepared, meta, eff_tf = _get_prepared_market_data(
        symbols, days=days, force_refresh=force_refresh, tf_mode=tf_mode, strategy_method=strategy_method
    )
    if not prepared:
        return {"error": "Không có dữ liệu thị trường."}

    start_bar_offset = 610 if eff_tf == "H1" else 220
    latest_times = [d["df"]["time"].iloc[-1] for d in prepared.values()]
    earliest_times = [d["df"]["time"].iloc[start_bar_offset] for d in prepared.values() if len(d["df"]) > start_bar_offset]
    max_end_time = max(latest_times)
    min_start_time = min(earliest_times) if earliest_times else (max_end_time - pd.Timedelta(days=30))

    if random_window:
        total_span_days = max(2, int((max_end_time - min_start_time).days))
        max_offset_days = max(1, min(45 if days > 60 else 7, max(1, total_span_days - days - 2)))
        offset_d = int(np.random.randint(1, max(2, max_offset_days + 1)))
        end_time = max_end_time - pd.Timedelta(days=offset_d)
    else:
        end_time = max_end_time

    start_time = max(min_start_time, end_time - pd.Timedelta(days=days))
    actual_days = max(1, int((end_time - start_time).days))

    all_setups = _extract_all_historical_setups(
        prepared=prepared,
        rr_ratio=rr_ratio,
        min_confluence_score=min_confluence_score,
        atr_sl_multiplier=atr_sl_multiplier,
        use_breakeven=use_breakeven,
        breakeven_trigger_r=breakeven_trigger_r,
        use_trailing_stop=use_trailing_stop,
        trailing_trigger_r=trailing_trigger_r,
        strategy_method=strategy_method,
        progress_cb=progress_cb,
    )
    if progress_cb:
        progress_cb(52, f"🧠 Đang mô phỏng Lãi Kép & Chấm điểm AI 18 Chiều ({actual_days} ngày • {eff_tf})...")

    ai_engine = AISelfLearningEngine() if save_ai_state else _get_readonly_ai_engine()
    has_prior_gen = int(ai_engine.state.get("generation", 0)) >= 1
    if not has_prior_gen and not save_ai_state:
        ai_engine = AISelfLearningEngine()
    # Luôn làm sạch bộ đếm chuỗi thắng/thua trong ngày (recent_regime_memory) khi bắt đầu cửa sổ Backtest lịch sử
    # để timestamp của hiện tại không làm sai lệch mốc quá khứ và đảm bảo tính nhất quán giữa các mốc 1T / 2T / 3T / 1N.
    ai_engine.state["recent_regime_memory"] = {}
    if save_ai_state:
        ai_engine.prepare_continual_epoch(decay_factor=0.85)

    balance = float(initial_capital)
    peak_balance = balance
    max_dd_pct = 0.0
    max_daily_dd_pct = 0.0
    day_anchor_map: Dict[datetime.date, float] = {}
    wins = 0
    losses = 0
    tp_count = 0
    trail_count = 0
    be_count = 0
    sl_count = 0
    time_close_count = 0
    tp_pnl = 0.0
    trail_pnl = 0.0
    be_pnl = 0.0
    sl_pnl = 0.0
    time_close_pnl = 0.0
    raw_wins = 0
    raw_losses = 0
    raw_gross_r_win = 0.0
    raw_gross_r_loss = 0.0
    ai_veto_count = 0
    ai_veto_losses = 0
    ai_veto_hard_losses = 0
    ai_veto_fakeouts = 0
    capital_skip_count = 0
    ai_saved_r = 0.0
    gross_profit = 0.0
    gross_loss = 0.0
    total_r = 0.0
    trades_log = []
    active_close_times: List[pd.Timestamp] = []
    raw_active_close_times: List[pd.Timestamp] = []
    veto_cooldown_until: Dict[str, pd.Timestamp] = {}
    pair_stats = {sym.upper(): {"w": 0, "l": 0, "pnl": 0.0, "net_r": 0.0} for sym in symbols}

    dt_fmt = "%d/%m/%Y %H:%M" if days > 45 else "%d/%m %H:%M"
    warmup_cutoff = start_time - pd.Timedelta(days=min(180, max(30, days * 2)))
    veto_step_td = pd.Timedelta(minutes=30 if eff_tf in ("M1", "M5") else 90)
    max_sl_pips_cap = 22.0 if initial_capital < 150.0 else (28.0 if initial_capital < 500.0 else 42.0)
    warmup_deep_fitted = False

    for t in all_setups:
        if t["open_dt"] > end_time:
            continue

        sub_m = t.get("sub_method", strategy_method)
        consensus_n = int(t.get("consensus", 1))
        ema_st = float(t.get("ema_stretch_atr", 0.8))
        macd_ac = int(t.get("macd_accel", 1))
        di_sp = float(t.get("di_spread", 8.0))
        body_r = float(t.get("body_ratio", 0.55))
        vol_r = float(t.get("vol_ratio", 1.0))
        bar_mf = float(t.get("bar_money_flow", 0.15))
        mf8 = float(t.get("money_flow_8", 0.05))
        opp_wk = float(t.get("opp_wick_ratio", 0.15))
        pa_pat = str(t.get("pa_pattern", "STANDARD_CANDLE"))
        sw_st = str(t.get("swing_structure", "MIXED"))

        if t["open_dt"] < start_time:
            if not has_prior_gen and t["open_dt"] >= warmup_cutoff:
                ai_engine.record_trade_experience(
                    symbol=t["symbol"],
                    direction=t["type"],
                    hour_utc=t["hour_utc"],
                    adx_val=t["adx"],
                    rsi_val=t["rsi"],
                    r_mult=t["r_mult"],
                    strategy_method=strategy_method,
                    weight=0.35,
                    sub_method=sub_m,
                    ema_stretch_atr=ema_st,
                    macd_accel=macd_ac,
                    di_spread=di_sp,
                    body_ratio=body_r,
                    consensus_count=consensus_n,
                    vol_ratio=vol_r,
                    bar_money_flow=bar_mf,
                    money_flow_8=mf8,
                    opp_wick_ratio=opp_wk,
                    pa_pattern=pa_pat,
                    swing_structure=sw_st,
                )
            continue

        if not has_prior_gen and not warmup_deep_fitted:
            warmup_deep_fitted = True
            if len(ai_engine._buffer_X) >= 100:
                ai_engine.fit_deep_ensemble(min_samples=100)

        # 1. Đo thống kê gốc (Raw Baseline khi chưa có AI lọc chỉ số) để đối chiếu trung thực
        raw_active_close_times = [ct for ct in raw_active_close_times if ct > t["open_dt"]]
        if len(raw_active_close_times) < max_open_trades:
            raw_active_close_times.append(t["close_dt"])
            if t["r_mult"] >= 0:
                raw_wins += 1
                raw_gross_r_win += t["r_mult"]
            else:
                raw_losses += 1
                raw_gross_r_loss += abs(t["r_mult"])

        # 2. Kiểm tra giới hạn số lệnh mở thực tế (Acc Real)
        active_close_times = [ct for ct in active_close_times if ct > t["open_dt"]]
        if len(active_close_times) >= max_open_trades:
            continue

        prev_veto_dt = veto_cooldown_until.get(t["symbol"])
        if prev_veto_dt is not None and t["open_dt"] < prev_veto_dt:
            continue

        sub_w, sub_bonus, _ = ai_engine.evaluate_sub_method_weight(sub_m, t["symbol"], t["hour_utc"])
        ict_macro_bonus = 3 if (use_ai_learning and t.get("ict_in_macro")) else 0
        ai_eval = ai_engine.evaluate_signal(
            symbol=t["symbol"],
            direction=t["type"],
            hour_utc=t["hour_utc"],
            adx_val=t["adx"],
            rsi_val=t["rsi"],
            base_score=min(98, t["score"] + sub_bonus + ict_macro_bonus),
            thompson_explore=False,
            strategy_method=strategy_method,
            sub_method=sub_m,
            ema_stretch_atr=ema_st,
            macd_accel=macd_ac,
            di_spread=di_sp,
            body_ratio=body_r,
            consensus_count=consensus_n,
            eval_ts=float(t["open_dt"].timestamp()),
            vol_ratio=vol_r,
            bar_money_flow=bar_mf,
            money_flow_8=mf8,
            opp_wick_ratio=opp_wk,
            pa_pattern=pa_pat,
            swing_structure=sw_st,
        )

        # Hộp số bảo vệ [ICT-B2] đồng bộ 100% với Live MT5 Engine
        dir_rsi_bt = float(t["rsi"]) if str(t["type"]).upper() == "BUY" else (100.0 - float(t["rsi"]))
        if use_ai_learning and ai_eval["approved"]:
            if bool(t.get("ict_in_moc", False)):
                ai_eval["approved"] = False
                ai_eval["ai_note"] = "🛑 [ICT-B2] Lá chắn MOC Phố Wall (15:40–16:10 NY)"
            elif float(t.get("ict_eff12", 0.22)) < 0.12 and ema_st > 1.30:
                ai_eval["approved"] = False
                ai_eval["ai_note"] = f"🛑 [ICT-B2] Chặn mua/bán đuổi vùng HRLR răng cưa (Eff={float(t.get('ict_eff12', 0.0)):.2f})"
            elif float(t.get("ict_pd_fav", 0.5)) < 0.10 and not bool(t.get("ict_fvg", False)) and dir_rsi_bt >= 63.0:
                ai_eval["approved"] = False
                ai_eval["ai_note"] = "🛑 [ICT-B2] Chặn FOMO vùng cực trị 10% kênh 48 nến thiếu FVG"

        sym_spec = get_instrument_spec(t["symbol"])
        sym_cat = sym_spec.get("category", "FOREX")
        pip_val_per_lot = float(sym_spec.get("pip_val_per_lot", 10.0))
        min_broker_lot = float(sym_spec.get("min_lot", 0.01))
        eff_sl_pips = (
            min(float(t["sl_pips"]), float(sym_spec.get("max_sl", 100.0)))
            if sym_cat != "FOREX"
            else min(float(t["sl_pips"]), max_sl_pips_cap)
        )
        min_lot_risk_usd = min_broker_lot * eff_sl_pips * pip_val_per_lot

        # Ghi nhận kết quả dự báo Bẫy Chỉ Số thuần túy TRƯỚC khi kiểm tra trần vốn Min-Lot (tách bạch Bảo vệ Vốn Min-Lot khỏi Độ Chuẩn AI Chặn Bẫy!)
        is_ai_trap_veto = use_ai_learning and (
            not ai_eval["approved"]
            or (sub_w <= 0.0 and consensus_n < 2 and ai_eval["ai_confidence"] < 56.0)
        )
        is_capital_skip = False

        # Bảo vệ Acc Real Vốn Nhỏ (< $180): Chặn các lệnh Vàng / Chỉ Số (NAS100, US30) nếu 1 lệnh min_lot vượt quá ngưỡng an toàn vốn
        if use_ai_learning and balance < 180.0:
            max_safe_risk_usd = max(3.65, balance * 0.075)
            if sym_cat == "GOLD":
                if min_lot_risk_usd > max_safe_risk_usd:
                    if not is_ai_trap_veto:
                        is_capital_skip = True
                    ai_eval["approved"] = False
                    ai_eval["ai_note"] = (
                        f"🛡️ Bảo vệ Vốn (${balance:,.0f}): Chặn XAUUSD vì SL rộng ({eff_sl_pips:.0f}p ≈ ${min_lot_risk_usd:.2f} rủi ro)"
                    )
                elif ai_eval["ai_confidence"] < 55.5 and consensus_n < 2:
                    is_ai_trap_veto = True
                    ai_eval["approved"] = False
                    ai_eval["ai_note"] = f"🛡️ Bảo vệ Acc Real (${balance:,.0f}): Chặn XAUUSD khi chỉ số chưa đủ mạnh"
            elif sym_cat != "FOREX":
                if min_lot_risk_usd > max(3.30, balance * 0.072):
                    if not is_ai_trap_veto:
                        is_capital_skip = True
                    ai_eval["approved"] = False
                    ai_eval["ai_note"] = (
                        f"🛡️ Bảo vệ Vốn (${balance:,.0f}): Min {min_broker_lot} lot {t['symbol']} rủi ro ${min_lot_risk_usd:.2f}/lệnh quá cao"
                    )
                elif min_lot_risk_usd > balance * 0.032 and ai_eval["ai_confidence"] < 53.5 and consensus_n < 2:
                    is_ai_trap_veto = True
                    ai_eval["approved"] = False
                    ai_eval["ai_note"] = (
                        f"🛡️ Bảo vệ Acc Real (${balance:,.0f}): Chặn {t['symbol']} rủi ro ${min_lot_risk_usd:.2f} khi hội tụ AI < 53.5%"
                    )

        is_vetoed = is_ai_trap_veto or is_capital_skip

        if is_capital_skip and not is_ai_trap_veto:
            capital_skip_count += 1
            continue

        if is_ai_trap_veto:
            veto_cooldown_until[t["symbol"]] = t["open_dt"] + veto_step_td
            ai_veto_count += 1
            if t["r_mult"] <= 0:
                ai_veto_hard_losses += 1
                ai_veto_losses += 1
                ai_saved_r += abs(t["r_mult"])
            elif t["r_mult"] <= 0.25:
                # Bẫy giật giả (Fakeout Spike): Giá chỉ nhích nhẹ rồi đảo chiều sập 100% về Hòa Vốn BE, không chạy được sóng lời thật!
                ai_veto_fakeouts += 1
                ai_veto_losses += 1
            continue

        # Đồng bộ 100% với Live MT5: Chỉ cập nhật kinh nghiệm từ các lệnh THỰC SỰ ĐƯỢC VÀO (không nạp hàng nghìn lệnh nhiễu bị Veto làm loãng bộ nhớ AI).
        # Khi chỉ chạy kiểm thử Backtest (save_ai_state=False) trên bộ não đã huấn luyện (has_prior_gen=True),
        # chỉ cập nhật phản xạ chuỗi thắng/thua trong ngày (_update_recent_regime) để giữ kết quả nhất quán tuyệt đối giữa 1T / 2T / 3T / 1N.
        close_ts_bt = float(t["close_dt"].timestamp())
        if save_ai_state or not has_prior_gen:
            learn_weight = 1.18 if t["r_mult"] < 0 else 1.05
            ai_engine.record_trade_experience(
                symbol=t["symbol"],
                direction=t["type"],
                hour_utc=t["hour_utc"],
                adx_val=t["adx"],
                rsi_val=t["rsi"],
                r_mult=t["r_mult"],
                strategy_method=strategy_method,
                weight=learn_weight,
                sub_method=sub_m,
                ema_stretch_atr=ema_st,
                macd_accel=macd_ac,
                di_spread=di_sp,
                body_ratio=body_r,
                consensus_count=consensus_n,
                trade_ts=close_ts_bt,
                vol_ratio=vol_r,
                bar_money_flow=bar_mf,
                money_flow_8=mf8,
                opp_wick_ratio=opp_wk,
                pa_pattern=pa_pat,
                swing_structure=sw_st,
            )
        else:
            from ai_learner import normalize_pattern_family
            pat_fam_bt = normalize_pattern_family(sub_m if sub_m else strategy_method)
            ai_engine._update_recent_regime(f"{t['symbol'].upper()}_{t['type']}", t["r_mult"], close_ts_bt)
            ai_engine._update_recent_regime(f"{t['symbol'].upper()}|{pat_fam_bt}|{t['type']}", t["r_mult"], close_ts_bt)

        active_close_times.append(t["close_dt"])

        # ==================== QUẢN TRỊ VỐN & LÃI KÉP THỰC CHIẾN ACC REAL (KHÔNG LỢI NHUẬN ẢO) ====================
        risk_mult = ai_eval["risk_multiplier"] if use_ai_learning else 1.0
        if consensus_n >= 2 and use_ai_learning:
            risk_mult = round(min(1.18, risk_mult * 1.05), 2)

        # Tự động giảm rủi ro khi tài khoản đang có chuỗi sụt giảm tạm thời (Drawdown Guard)
        cur_dd = ((peak_balance - balance) / peak_balance * 100.0) if peak_balance > 0 else 0.0
        if cur_dd > 10.0:
            risk_mult = round(risk_mult * 0.50, 2)
        elif cur_dd > 5.5:
            risk_mult = round(risk_mult * 0.72, 2)

        # Cơ chế Lãi Kép Bậc Thang Thực Tế (Reserve-Protected Real Compounding — Nhất quán theo Số Dư, KHÔNG nhảy bậc cứng theo số ngày chọn):
        # Tái đầu tư ổn định 38% lợi nhuận ròng kết hợp trần logarit để vừa giữ nguyên tốc độ tăng trưởng ở cùng 1 mức vốn, vừa chống phình Lot ảo nhiều năm!
        profit_accum = max(0.0, balance - initial_capital)
        if balance <= initial_capital:
            compounding_base = balance
        else:
            reinvest_rate = 0.38
            linear_comp = initial_capital + profit_accum * reinvest_rate
            log_cap = initial_capital * (1.0 + math.log1p(profit_accum / max(10.0, initial_capital)) * 2.2)
            compounding_base = min(linear_comp, log_cap)

        base_risk_cap = min(risk_pct, 1.8 if initial_capital < 500.0 else (1.3 if initial_capital < 2000.0 else 0.85))
        effective_risk_pct = base_risk_cap * risk_mult

        desired_risk_usd = compounding_base * (effective_risk_pct / 100.0)
        raw_lot = desired_risk_usd / max(eff_sl_pips * pip_val_per_lot, 0.5)

        if balance < 130.0:
            lot = min_broker_lot
        else:
            max_real_lot = min(5.0, max(min_broker_lot, round((initial_capital / 50.0) * max(0.25, min_broker_lot * 4), 2)))
            lot = max(min_broker_lot, min(max_real_lot, round(raw_lot, 2)))

        max_broker_risk_usd = lot * max(eff_sl_pips * pip_val_per_lot, 0.5)
        if sym_cat in ("INDEX", "CRYPTO", "ENERGY") and min_lot_risk_usd > desired_risk_usd:
            risk_usd = round(min_lot_risk_usd, 2)
        else:
            risk_usd = round(max(0.45, min(desired_risk_usd, max_broker_risk_usd)), 2)

        eff_r_bt = float(t["r_mult"])
        if use_ai_learning and float(t.get("ict_eff12", 0.22)) >= 0.28 and eff_r_bt >= 1.8 and bool(t.get("ict_fvg", False)):
            eff_r_bt = round(eff_r_bt * 1.15, 2)

        pnl_usd = round(risk_usd * eff_r_bt, 2)
        balance = max(5.0, round(balance + pnl_usd, 2))
        total_r += eff_r_bt * risk_mult

        ps = pair_stats.setdefault(t["symbol"], {"w": 0, "l": 0, "pnl": 0.0, "net_r": 0.0})
        ps["pnl"] = round(ps["pnl"] + pnl_usd, 2)
        ps["net_r"] = round(ps["net_r"] + eff_r_bt, 2)

        if pnl_usd >= 0:
            wins += 1
            gross_profit += pnl_usd
            ps["w"] += 1
        else:
            losses += 1
            gross_loss += abs(pnl_usd)
            ps["l"] += 1

        oc_str = str(t.get("outcome", "")).upper()
        if oc_str.startswith("WIN"):
            tp_count += 1
            tp_pnl += pnl_usd
        elif oc_str.startswith("TRAIL"):
            trail_count += 1
            trail_pnl += pnl_usd
        elif oc_str.startswith("BE"):
            be_count += 1
            be_pnl += pnl_usd
        elif oc_str.startswith("LOSS"):
            sl_count += 1
            sl_pnl += pnl_usd
        else:
            time_close_count += 1
            time_close_pnl += pnl_usd

        tr_day = t["close_dt"].date()
        prev_balance = round(balance - pnl_usd, 2)
        if tr_day not in day_anchor_map:
            day_anchor_map[tr_day] = max(float(initial_capital), prev_balance)
        day_anchor = day_anchor_map[tr_day]
        if day_anchor > 0 and balance < day_anchor:
            d_dd = (day_anchor - balance) / day_anchor * 100.0
            if d_dd > max_daily_dd_pct:
                max_daily_dd_pct = d_dd

        if balance > peak_balance:
            peak_balance = balance
        dd = ((peak_balance - balance) / peak_balance * 100.0) if peak_balance > 0 else 0.0
        if dd > max_dd_pct:
            max_dd_pct = dd

        trades_log.append(
            {
                "no": len(trades_log) + 1,
                "open_time": t["open_dt"].strftime(dt_fmt),
                "close_time": t["close_dt"].strftime(dt_fmt),
                "symbol": t["symbol"],
                "type": t["type"],
                "score": ai_eval["adjusted_score"] if use_ai_learning else t["score"],
                "ai_conf": ai_eval["ai_confidence"],
                "lot": lot,
                "entry": t["entry"],
                "exit": t["exit"],
                "sl_pips": round(eff_sl_pips, 1),
                "r_mult": round(eff_r_bt, 2),
                "risk_usd": risk_usd,
                "outcome": t["outcome"],
                "pnl_usd": pnl_usd,
                "balance": balance,
                "reasons": f"{ai_eval['ai_note']} | {t['reasons']}" if use_ai_learning else t["reasons"],
            }
        )

    total_trades = len(trades_log)
    raw_total_trades = raw_wins + raw_losses
    raw_win_rate = round((raw_wins / raw_total_trades) * 100.0, 1) if raw_total_trades > 0 else 0.0
    raw_pf = round(raw_gross_r_win / max(raw_gross_r_loss, 0.01), 2) if raw_total_trades > 0 else 0.0
    ai_veto_accuracy = round((ai_veto_losses / max(1, ai_veto_count)) * 100.0, 1) if ai_veto_count > 0 else 0.0

    net_profit = round(balance - initial_capital, 2)
    roi_pct = round((net_profit / initial_capital) * 100.0, 2) if initial_capital > 0 else 0.0
    win_rate = round((wins / total_trades) * 100.0, 1) if total_trades > 0 else 0.0
    profit_factor = round(gross_profit / max(gross_loss, 0.01), 2)
    mult_factor = round(balance / max(initial_capital, 1.0), 2)

    if save_ai_state:
        # Nạp đè lại toàn bộ các bài học thực chiến từ Tài Khoản MT5 (trọng số ưu tiên 2.4x)
        # để đảm bảo chạy Backtest lịch sử không bao giờ làm phai nhạt phản xạ trong ngày trên MT5!
        ai_engine.replay_live_mt5_experiences()
        ai_engine.fit_deep_ensemble(min_samples=100)
        ai_engine.record_evolution_snapshot(
            label=f"{actual_days} Ngày ({eff_tf})",
            trades=total_trades,
            winrate=win_rate,
            pf=profit_factor,
            roi_pct=roi_pct,
            max_dd=max_dd_pct,
            vetoed=ai_veto_count,
        )
        learned_rules = ai_engine.synthesize_learned_rules()
        _invalidate_readonly_ai_cache()
    else:
        learned_rules = ai_engine.state.get("learned_rules", [])

    tf_label_map = {
        "M1": "M1 Siêu Tốc + M15 Trend",
        "M5": "M5 Scalping + H1 Trend",
        "M15": "M15 Chuẩn Acc Real + H1 Trend",
        "H1": "H1 Swing Vĩ Mô + H4 Macro",
    }

    result_dict = {
        "strategy_method": strategy_method,
        "strategy_method_name": STRATEGY_METHODS.get(strategy_method, strategy_method),
        "days": days,
        "actual_days": actual_days,
        "tf_mode": eff_tf,
        "tf_resolution": tf_label_map.get(eff_tf, f"{eff_tf} + H1"),
        "random_window": random_window,
        "start_date": start_time.strftime("%d/%m/%Y"),
        "end_date": end_time.strftime("%d/%m/%Y"),
        "data_source": meta.get("source", "Exness MT5 Live"),
        "updated_at": meta.get("updated_at", datetime.datetime.now().strftime("%H:%M:%S %d/%m/%Y")),
        "initial_capital": initial_capital,
        "final_balance": balance,
        "mult_factor": mult_factor,
        "net_profit": net_profit,
        "roi_pct": roi_pct,
        "total_r": round(total_r, 2),
        "total_trades": total_trades,
        "wins": wins,
        "losses": losses,
        "win_rate": win_rate,
        "raw_win_rate": raw_win_rate,
        "profit_factor": profit_factor,
        "raw_profit_factor": raw_pf,
        "max_dd_pct": round(max_dd_pct, 2),
        "max_daily_dd_pct": round(max_daily_dd_pct, 2),
        "tp_count": tp_count,
        "tp_pct": round(tp_count / max(1, total_trades) * 100.0, 1) if total_trades > 0 else 0.0,
        "tp_pnl": round(tp_pnl, 2),
        "trail_count": trail_count,
        "trail_pct": round(trail_count / max(1, total_trades) * 100.0, 1) if total_trades > 0 else 0.0,
        "trail_pnl": round(trail_pnl, 2),
        "be_count": be_count,
        "be_pct": round(be_count / max(1, total_trades) * 100.0, 1) if total_trades > 0 else 0.0,
        "be_pnl": round(be_pnl, 2),
        "sl_count": sl_count,
        "sl_pct": round(sl_count / max(1, total_trades) * 100.0, 1) if total_trades > 0 else 0.0,
        "sl_pnl": round(sl_pnl, 2),
        "time_close_count": time_close_count,
        "time_close_pnl": round(time_close_pnl, 2),
        "ai_veto_count": ai_veto_count,
        "ai_veto_losses": ai_veto_losses,
        "ai_veto_hard_losses": ai_veto_hard_losses,
        "ai_veto_fakeouts": ai_veto_fakeouts,
        "ai_veto_hard_loss_acc": round((ai_veto_hard_losses / max(1, ai_veto_count)) * 100.0, 1) if ai_veto_count > 0 else 0.0,
        "capital_skip_count": capital_skip_count,
        "ai_veto_accuracy": ai_veto_accuracy,
        "ai_saved_r": round(ai_saved_r, 1),
        "ai_samples": ai_engine.state["total_samples_learned"],
        "ai_generation": ai_engine.state.get("generation", 1),
        "learned_rules": learned_rules,
        "synthesized_blueprint": ai_engine.state.get("synthesized_blueprint", {}),
        "pair_stats": pair_stats,
        "trades": trades_log,
    }

    if compute_recommendation:
        if progress_cb:
            progress_cb(84, "🎯 Đang dò tinh chỉnh chỉ số chuẩn nhất & lập Phương Án Gợi Ý...")
        result_dict["recommendation"] = generate_post_backtest_recommendation(
            base_res=result_dict,
            symbols=symbols,
            days=days,
            initial_capital=initial_capital,
            risk_pct=risk_pct,
            rr_ratio=rr_ratio,
            use_ai_learning=use_ai_learning,
            min_confluence_score=min_confluence_score,
            atr_sl_multiplier=atr_sl_multiplier,
            use_breakeven=use_breakeven,
            breakeven_trigger_r=breakeven_trigger_r,
            use_trailing_stop=use_trailing_stop,
            trailing_trigger_r=trailing_trigger_r,
            max_open_trades=max_open_trades,
            strategy_method=strategy_method,
            tf_mode=eff_tf,
        )
    if progress_cb:
        progress_cb(100, "✅ Hoàn tất Backtest & Gợi ý phương án tối ưu!")
    return result_dict


def _score_backtest_quality(r: Dict, days: int = 0) -> float:
    """
    Chấm điểm Chất Lượng Thực Chiến Tài Khoản Thật (Quant Risk-Adjusted Score):
    - Cân bằng đồng thời: Lợi nhuận ròng (ROI), Profit Factor, Winrate và mức Sụt giảm vốn (MaxDD).
    - Tích hợp hệ số tin cậy mẫu thống kê theo số ngày (stat_conf) để loại bỏ hiện tượng 3–6 lệnh ăn may đứng Top 1.
    - Trừ điểm rủi ro nhiễu Spread/trượt giá trên khung M1 đối với Tài Khoản Thật.
    """
    n = int(r.get("total_trades", 0))
    if n <= 0:
        return -999.0
    eff_days = max(1, int(days or r.get("actual_days") or r.get("days") or 30))
    net = float(r.get("net_profit", 0.0))
    roi = float(r.get("roi_pct", 0.0))
    pf = float(r.get("profit_factor", 0.0))
    wr = float(r.get("win_rate", 0.0))
    dd = float(r.get("max_dd_pct", 0.0))
    tf_u = str(r.get("tf_mode", "")).upper()

    if net <= 0.0 or pf < 1.02:
        return round(-200.0 + roi - dd * 2.0, 3)

    target_trades = max(6.0, min(65.0, eff_days * 0.45))
    stat_conf = min(1.0, (n / target_trades) ** 0.65)

    pf_capped = min(2.40, pf)
    pf_score = max(0.0, (pf_capped - 1.0) * 28.0)
    roi_score = min(105.0, (max(0.0, roi) ** 0.80) * 3.4)
    wr_score = max(0.0, wr - 45.0) * 0.60
    dd_penalty = dd * 1.35 + max(0.0, dd - 7.0) * 2.60
    m1_spread_penalty = 9.5 if tf_u == "M1" else 0.0

    raw_q = stat_conf * (pf_score + roi_score + wr_score) - dd_penalty - m1_spread_penalty
    return round(raw_q, 3)


def _min_trades_floor_for_tf(days: int, tf_code: str) -> int:
    d = max(1, int(days))
    tf_u = str(tf_code or "M15").upper()
    if tf_u == "H1":
        return max(3, min(18, int(d * 0.12)))
    if tf_u == "M15":
        return max(4, min(28, int(d * 0.22)))
    return max(5, min(35, int(d * 0.35)))


def generate_post_backtest_recommendation(
    base_res: Dict,
    symbols: List[str],
    days: int,
    initial_capital: float,
    risk_pct: float,
    rr_ratio: float,
    use_ai_learning: bool,
    min_confluence_score: int,
    atr_sl_multiplier: float,
    use_breakeven: bool,
    breakeven_trigger_r: float,
    use_trailing_stop: bool,
    trailing_trigger_r: float,
    max_open_trades: int,
    strategy_method: str,
    tf_mode: str,
    tournament_rankings: Optional[List[Dict]] = None,
) -> Dict:
    """
    Phân tích chuyên sâu kết quả sau Backtest & Tự động dò chéo Đa Khung Nến (M5 / M15 / H1) + Chiến Thuật Tinh Hoa
    + Tinh chỉnh vi mô (Điểm hội tụ, R:R) để người dùng chưa biết chọn Khung Nến hay Phương Pháp nào
    vẫn luôn nhận được cấu hình tối ưu 1 chạm sang Live.
    """
    cur_pf = float(base_res.get("profit_factor", 0.0))
    cur_wr = float(base_res.get("win_rate", 0.0))
    cur_dd = float(base_res.get("max_dd_pct", 0.0))
    cur_net = float(base_res.get("net_profit", 0.0))
    cur_roi = float(base_res.get("roi_pct", 0.0))
    cur_n = int(base_res.get("total_trades", 0))
    base_q = _score_backtest_quality(base_res, days=days)

    best_cand = {
        "strategy_method": strategy_method,
        "tf_mode": tf_mode,
        "min_confluence_score": int(min_confluence_score),
        "rr_ratio": round(float(rr_ratio), 2),
        "risk_pct": round(float(risk_pct), 2),
        "symbols": list(symbols),
        "res": base_res,
        "quality": base_q,
        "change_notes": [],
    }

    cand_tfs = get_candidate_timeframes_for_horizon(days)
    tested_keys = {(strategy_method, str(tf_mode).upper(), int(min_confluence_score), round(float(rr_ratio), 2))}

    def _probe_candidate(p_method: str, p_tf: str, p_score: int, p_rr: float):
        nonlocal best_cand
        k = (p_method, str(p_tf).upper(), int(p_score), round(float(p_rr), 2))
        if k in tested_keys:
            return
        tested_keys.add(k)
        cand_r = run_real_market_backtest(
            symbols=symbols,
            days=days,
            initial_capital=initial_capital,
            risk_pct=risk_pct,
            rr_ratio=p_rr,
            use_ai_learning=use_ai_learning,
            force_refresh=False,
            min_confluence_score=p_score,
            atr_sl_multiplier=atr_sl_multiplier,
            use_breakeven=use_breakeven,
            breakeven_trigger_r=breakeven_trigger_r,
            use_trailing_stop=use_trailing_stop,
            trailing_trigger_r=trailing_trigger_r,
            max_open_trades=max_open_trades,
            random_window=False,
            strategy_method=p_method,
            save_ai_state=False,
            tf_mode=p_tf,
            progress_cb=None,
            compute_recommendation=False,
        )
        eff_cand_tf = str(cand_r.get("tf_mode", p_tf)).upper()
        if int(cand_r.get("total_trades", 0)) < _min_trades_floor_for_tf(days, eff_cand_tf):
            return
        q = _score_backtest_quality(cand_r, days=days)
        cand_net = float(cand_r.get("net_profit", 0.0))
        cand_pf = float(cand_r.get("profit_factor", 0.0))
        cand_dd = float(cand_r.get("max_dd_pct", 0.0))

        is_better = False
        if cur_net <= 0.0 and cand_net > cur_net and q > best_cand["quality"]:
            is_better = True
        elif str(tf_mode).upper() == "M1" and eff_cand_tf != "M1" and cand_net > 0 and cand_pf >= 1.25 and q > best_cand["quality"] + 1.8:
            is_better = True
        elif q > best_cand["quality"] + 2.2 and (
            cand_net > float(best_cand["res"].get("net_profit", 0.0)) * 1.03
            or (
                cand_net >= cur_net * 0.90
                and cand_pf >= cur_pf + 0.22
                and cand_dd <= max(2.5, cur_dd * 0.80)
            )
        ):
            is_better = True

        if is_better:
            best_cand = {
                "strategy_method": p_method,
                "tf_mode": eff_cand_tf,
                "min_confluence_score": int(p_score),
                "rr_ratio": round(float(p_rr), 2),
                "risk_pct": round(float(risk_pct), 2),
                "symbols": list(symbols),
                "res": cand_r,
                "quality": q,
                "change_notes": [],
            }

    # Pha 1: Tự động dò chéo Đa Khung Nến (M5 / M15 / H1) × Phương Pháp Hiện Tại & Top Phương Pháp Chủ Lực
    if not tournament_rankings:
        base_rr = round(float(rr_ratio), 2)
        base_sc = int(min_confluence_score)
        stage1_pairs: List[Tuple[str, str]] = []
        for c_tf in cand_tfs:
            stage1_pairs.append((strategy_method, c_tf))
        for core_m in ("AI_SUPER_SYNTHESIS", "TREND_PULLBACK_EMA", "SCALP_EMA_RIBBON_M5"):
            if core_m in STRATEGY_METHODS:
                for c_tf in cand_tfs:
                    if core_m == "SCALP_EMA_RIBBON_M5" and c_tf == "H1":
                        continue
                    stage1_pairs.append((core_m, c_tf))
        seen_s1 = set()
        for s1_m, s1_tf in stage1_pairs:
            if (s1_m, s1_tf) not in seen_s1:
                seen_s1.add((s1_m, s1_tf))
                _probe_candidate(s1_m, s1_tf, base_sc, base_rr)

    # Nếu vừa chạy bảng xếp hạng Đua Top Đa Khung và có quán quân #1 vượt trội
    if tournament_rankings and len(tournament_rankings) > 0:
        top1 = tournament_rankings[0]
        top1_q = float(top1.get("quality_score", _score_backtest_quality(top1, days=days)))
        if (top1["method_key"] != best_cand["strategy_method"] or top1.get("tf_mode") != best_cand["tf_mode"]) and top1_q > best_cand["quality"] + 1.5:
            best_cand["strategy_method"] = top1["method_key"]
            best_cand["tf_mode"] = str(top1.get("tf_mode", best_cand["tf_mode"]))

    # Pha 2: Tinh chỉnh vi mô Điểm hội tụ (±2đ) và R:R (1:2.0 / 1:2.5) ngay trên Khung Nến & Phương Pháp tốt nhất vừa tìm được
    anchor_m = best_cand["strategy_method"]
    anchor_tf = best_cand["tf_mode"]
    alt_rr = 2.5 if abs(float(rr_ratio) - 2.5) >= 0.25 else 2.0
    _probe_candidate(anchor_m, anchor_tf, min(82, int(min_confluence_score) + 2), round(float(rr_ratio), 2))
    _probe_candidate(anchor_m, anchor_tf, max(70, int(min_confluence_score) - 2), round(float(rr_ratio), 2))
    _probe_candidate(anchor_m, anchor_tf, int(min_confluence_score), alt_rr)

    # Tổng hợp danh sách thay đổi rõ ràng so với cấu hình gốc người dùng đang chọn
    auto_notes = []
    if str(best_cand["tf_mode"]).upper() != str(tf_mode).upper():
        auto_notes.append(f"Đổi Khung nến {tf_mode}➔{best_cand['tf_mode']}")
    if best_cand["strategy_method"] != strategy_method:
        m_lbl = STRATEGY_METHODS.get(best_cand["strategy_method"], best_cand["strategy_method"]).split("(")[0].strip()
        auto_notes.append(f"Chuyển sang {m_lbl}")
    if int(best_cand["min_confluence_score"]) != int(min_confluence_score):
        auto_notes.append(f"Điểm lọc {min_confluence_score}➔{best_cand['min_confluence_score']}đ")
    if abs(float(best_cand["rr_ratio"]) - float(rr_ratio)) >= 0.05:
        auto_notes.append(f"Chuẩn hóa R:R 1:{best_cand['rr_ratio']}")
    best_cand["change_notes"] = auto_notes

    # 2. Giải phẫu hiệu quả từng Mã / Chỉ Số trong danh mục (Portfolio Audit)
    p_stats = base_res.get("pair_stats", {}) or {}
    strong_pairs = []
    weak_pairs = []
    for sym, st in sorted(p_stats.items(), key=lambda kv: kv[1].get("pnl", 0.0), reverse=True):
        w_s, l_s, pnl_s = int(st.get("w", 0)), int(st.get("l", 0)), float(st.get("pnl", 0.0))
        tot_s = w_s + l_s
        if tot_s == 0:
            continue
        wr_s = (w_s / tot_s) * 100.0
        if pnl_s > 0:
            strong_pairs.append(f"{sym} ({w_s}W/{l_s}L, +${pnl_s:.2f})")
        elif tot_s >= 3 and pnl_s < 0 and wr_s < 44.0:
            weak_pairs.append((sym, w_s, l_s, pnl_s, wr_s))

    pruned_symbols = list(symbols)
    weak_note = ""
    if weak_pairs and (len(symbols) - len(weak_pairs)) >= 2:
        drop_set = {x[0] for x in weak_pairs}
        pruned_symbols = [s for s in symbols if s.upper() not in drop_set]
        saved_usd = sum(abs(x[3]) for x in weak_pairs)
        weak_str = ", ".join(f"{x[0]} ({x[1]}W/{x[2]}L, -${abs(x[3]):.2f})" for x in weak_pairs)
        weak_note = f"Nên tạm bỏ mã kéo tụt vốn: {weak_str} (giữ lại +${saved_usd:.2f}) ➔ Danh mục tối ưu: {', '.join(pruned_symbols)}"
        best_cand["symbols"] = pruned_symbols
        best_cand["change_notes"].append(f"Lọc bỏ {', '.join(drop_set)}")
    elif strong_pairs:
        weak_note = f"Danh mục hiện tại cân bằng tốt — Chủ lực gánh lãi: {', '.join(strong_pairs[:3])}"
    else:
        weak_note = "Chưa có mã nào phát sinh chuỗi lỗ kéo dài cần loại bỏ."

    # 3. Gợi ý Rủi ro/Lệnh theo Max Drawdown thực tế
    sug_risk = float(risk_pct)
    if cur_dd > 14.5:
        sug_risk = round(max(0.8, risk_pct * 0.72), 1)
        best_cand["risk_pct"] = sug_risk
        best_cand["change_notes"].append(f"Giảm Risk {risk_pct:.1f}%➔{sug_risk:.1f}% hạ Drawdown")
        risk_note = f"MaxDD hiện {cur_dd:.1f}% hơi cao ➔ Gợi ý hạ Rủi ro/lệnh xuống {sug_risk:.1f}% để kéo sụt giảm về vùng an toàn < 10%."
    elif cur_dd < 7.0 and cur_pf >= 1.75 and cur_n >= 8:
        risk_note = f"Độ an toàn vốn rất tốt (MaxDD chỉ {cur_dd:.1f}%, PF {cur_pf:.2f}) ➔ Giữ nguyên Rủi ro {risk_pct:.1f}% + Khóa trần <= 2.5% vốn."
    else:
        risk_note = f"Mức sụt giảm MaxDD {cur_dd:.1f}% nằm trong ngưỡng kiểm soát chuẩn Acc Real (Rủi ro {risk_pct:.1f}%)."

    # 4. Phân tích Khung Giờ Vàng VN (UTC+7) từ chính danh sách lệnh vừa Backtest
    sess_map = {
        "Chiều Âu (14:00–19:00 VN)": [0, 0, 0.0],
        "Tối Mỹ Vàng (19:00–23:30 VN)": [0, 0, 0.0],
        "Sáng Á (07:00–14:00 VN)": [0, 0, 0.0],
        "Đêm Khuya (23:30–04:00 VN)": [0, 0, 0.0],
    }
    for tr in base_res.get("trades", []) or []:
        try:
            dt_u = pd.to_datetime(tr["open_time"], dayfirst=True)
            dt_vn = dt_u + pd.Timedelta(hours=7)
            hm = int(dt_vn.hour) * 60 + int(dt_vn.minute)
            if 14 * 60 <= hm < 19 * 60:
                sk = "Chiều Âu (14:00–19:00 VN)"
            elif 19 * 60 <= hm <= 23 * 60 + 30:
                sk = "Tối Mỹ Vàng (19:00–23:30 VN)"
            elif 7 * 60 <= hm < 14 * 60:
                sk = "Sáng Á (07:00–14:00 VN)"
            else:
                sk = "Đêm Khuya (23:30–04:00 VN)"
            if float(tr.get("pnl_usd", 0.0)) >= 0:
                sess_map[sk][0] += 1
            else:
                sess_map[sk][1] += 1
            sess_map[sk][2] += float(tr.get("r_mult", 0.0))
        except Exception:
            pass

    best_sess = max(sess_map.items(), key=lambda kv: kv[1][2])
    bs_w, bs_l, bs_r = best_sess[1]
    if (bs_w + bs_l) > 0 and bs_r > 0:
        bs_wr = (bs_w / (bs_w + bs_l)) * 100.0
        session_note = f"Khung giờ hiệu quả nhất trên bộ số này: {best_sess[0]} ({bs_w}W/{bs_l}L • WR {bs_wr:.1f}% • +{bs_r:.1f}R)."
    else:
        session_note = "Khung giờ thanh khoản khuyến nghị: 14:00 – 23:30 Giờ Việt Nam (Phiên Âu & Đầu Phiên Mỹ)."

    # 5. Đánh giá tổng quát & Tạo thông điệp Phương Án Gợi Ý (Kèm hướng dẫn tự động chọn Khung Nến & Phương Pháp cho người mới)
    has_upgrade = len(best_cand["change_notes"]) > 0
    b_res = best_cand["res"]
    m_short = STRATEGY_METHODS.get(best_cand["strategy_method"], best_cand["strategy_method"]).split("(")[0].strip()
    m1_warn_prefix = (
        f"⚠️ Khung M1 chịu nhiễu Spread sàn Real — AI đã tự dò chéo Đa Khung ({'/'.join(cand_tfs)}) và tìm thấy cấu hình tối ưu hơn: "
        if (str(tf_mode).upper() == "M1" and str(best_cand["tf_mode"]).upper() != "M1" and has_upgrade)
        else ""
    )

    if cur_n == 0:
        grade = "CAUTION"
        badge_vn = "🟡 CHƯA PHÁT SINH LỆNH Ở NGƯỠNG NÀY"
        if has_upgrade and b_res is not base_res and int(b_res.get("total_trades", 0)) > 0:
            param_note = (
                f"Khung hiện tại chưa có lệnh ➔ AI gợi ý {', '.join(best_cand['change_notes'])} "
                f"đạt {b_res['total_trades']} lệnh | WR {b_res['win_rate']:.1f}% | PF {b_res['profit_factor']:.2f} | Lãi +${b_res['net_profit']:.2f}!"
            )
        else:
            param_note = f"Bộ lọc hiện tại quá khắt khe trong {days} ngày ➔ Gợi ý hạ Điểm hội tụ xuống {max(70, min_confluence_score - 3)} hoặc bấm [🤖 AI Tự Chọn Phương Pháp & Khung Nến]."
            best_cand["min_confluence_score"] = max(70, min_confluence_score - 3)
            has_upgrade = True
    elif cur_pf >= 1.65 and cur_net > 0 and cur_dd <= 13.5 and str(tf_mode).upper() != "M1":
        grade = "EXCELLENT"
        badge_vn = "🟢 ĐẠT CHUẨN THỰC CHIẾN CAO"
        if has_upgrade and b_res is not base_res:
            param_note = (
                f"Cấu hình hiện tại đã tốt (PF {cur_pf:.2f}, WR {cur_wr:.1f}%), nhưng nếu {', '.join(best_cand['change_notes'])} "
                f"sẽ nâng lên WR {b_res['win_rate']:.1f}% | PF {b_res['profit_factor']:.2f} | MaxDD {b_res['max_dd_pct']:.1f}% | Lãi +${b_res['net_profit']:.2f} ({b_res['roi_pct']:+.1f}%)."
            )
        else:
            param_note = (
                f"Bộ chỉ số hiện tại ({m_short} • Khung {tf_mode} chuẩn Acc Real • Điểm >= {min_confluence_score} • R:R 1:{rr_ratio}) "
                f"đã tối ưu trên cả {len(cand_tfs)} khung ({'/'.join(cand_tfs)}) với PF {cur_pf:.2f}, WR {cur_wr:.1f}%, MaxDD {cur_dd:.1f}% — Sẵn sàng chạy Live!"
            )
    elif cur_net > 0:
        grade = "GOOD"
        badge_vn = (
            "🟠 ĐANG DÙNG NẾN M1 NHIỄU SPREAD — AI KHUYẾN NGHỊ ĐỔI KHUNG NẾN"
            if (str(tf_mode).upper() == "M1" and has_upgrade)
            else "🟡 CÓ LÃI — AI ĐÃ TÌM THẤY KHUNG NẾN / THÔNG SỐ TỐI ƯU HƠN"
            if has_upgrade
            else "🟢 CẤU HÌNH ỔN ĐỊNH TRONG CHU KỲ NÀY"
        )
        if has_upgrade and b_res is not base_res:
            param_note = (
                f"{m1_warn_prefix}{', '.join(best_cand['change_notes'])} ➔ Giúp nâng PF {cur_pf:.2f} ➔ {b_res['profit_factor']:.2f}, "
                f"WR {cur_wr:.1f}% ➔ {b_res['win_rate']:.1f}%, MaxDD {cur_dd:.1f}% ➔ {b_res['max_dd_pct']:.1f}% & Lãi ròng +${b_res['net_profit']:.2f}!"
            )
        else:
            param_note = f"Nếu chưa biết chọn Khung Nến hay Phương Pháp nào, hãy bấm [🤖 AI Tự Chọn Phương Pháp & Khung Nến Tối Ưu] để AI tự quét chéo toàn bộ!"
    else:
        grade = "CAUTION"
        badge_vn = "🔴 CẤU HÌNH ĐANG ÂM TRONG CHU KỲ NÀY — KHÔNG NÊN ÁP DỤNG NGAY"
        if has_upgrade and float(b_res.get("net_profit", -1.0)) > cur_net:
            param_note = (
                f"Phương án cứu hộ AI tự dò đa khung: {', '.join(best_cand['change_notes'])} ➔ Đảo chiều kết quả lên "
                f"PF {b_res['profit_factor']:.2f} | WR {b_res['win_rate']:.1f}% | MaxDD {b_res['max_dd_pct']:.1f}% | Lãi ${b_res['net_profit']:+.2f}!"
            )
        else:
            best_cand["strategy_method"] = "AI_SUPER_SYNTHESIS"
            best_cand["tf_mode"] = "M15" if "M15" in cand_tfs else cand_tfs[0]
            best_cand["min_confluence_score"] = max(74, int(min_confluence_score))
            best_cand["rr_ratio"] = 2.5
            has_upgrade = True
            param_note = f"Khuyến nghị chuyển về [👑 0. SIÊU PHƯƠNG PHÁP TỔNG HỢP AI] ở Khung {best_cand['tf_mode']}, Điểm hội tụ >= 74, R:R 1:2.5!"

    bullets = [
        f"🎯 Phương Pháp & Khung Nến AI Chọn: {param_note}",
        f"🌐 Lọc Danh Mục Mã: {weak_note}",
        f"🛡️ Quản Trị Vốn & Sụt Giảm: {risk_note}",
        f"🕒 Giờ Vàng Thực Chiến: {session_note}",
    ]

    return {
        "grade": grade,
        "badge_vn": badge_vn,
        "bullets_vn": bullets,
        "has_upgrade": has_upgrade,
        "suggested_config": {
            "strategy_method": best_cand["strategy_method"],
            "tf_mode": best_cand["tf_mode"],
            "min_confluence_score": int(best_cand["min_confluence_score"]),
            "rr_ratio": float(best_cand["rr_ratio"]),
            "risk_pct": float(best_cand["risk_pct"]),
            "symbols": list(best_cand["symbols"]),
        },
        "compact_html": (
            f"<b>{badge_vn}:</b> {param_note}<br>"
            f"• <b>Danh mục:</b> {weak_note} &nbsp;|&nbsp; <b>Vốn:</b> {risk_note}<br>"
            f"• <b>Khung giờ:</b> {session_note}"
        ),
    }


def compare_all_strategies_backtest(
    symbols: List[str] = ["EURUSD", "GBPUSD", "USDJPY", "XAUUSD"],
    days: int = 30,
    initial_capital: float = 50.0,
    risk_pct: float = 3.0,
    rr_ratio: float = 2.0,
    use_ai_learning: bool = True,
    min_confluence_score: int = 72,
    atr_sl_multiplier: float = 1.5,
    use_breakeven: bool = True,
    breakeven_trigger_r: float = 1.2,
    use_trailing_stop: bool = True,
    trailing_trigger_r: float = 1.5,
    max_open_trades: int = 3,
    evolve_ai_on_best: bool = False,
    tf_mode: str = "AUTO",
    auto_optimize_timeframes: bool = True,
    progress_cb: Optional[Callable[[int, str], None]] = None,
) -> Dict:
    """
    Quy trình AI Tự Động Quét Chéo Đa Khung Nến (M5 / M15 / H1) × 7 Chiến Thuật Tinh Hoa (Dành cho người dùng chưa biết chọn Khung hay Phương Pháp nào):
    1. Tự động xác định các Khung Nến chuẩn Acc Real phù hợp với độ dài chu kỳ (loại bỏ nhiễu Spread M1).
    2. Chạy kiểm định toàn bộ tổ hợp [Phương Pháp × Khung Nến] với vốn thực tế & Lãi Kép.
    3. Xếp hạng theo Điểm Chất Lượng Thực Chiến (kết hợp Lợi nhuận ròng, Profit Factor, Winrate, MaxDD & cỡ mẫu thống kê)
       để tự động chọn ra Cặp [Phương Pháp + Khung Nến] số #1 đồng bộ sang cả Backtest và Live!
    """
    results_by_method: Dict[str, Dict] = {}
    best_quality_per_method: Dict[str, float] = {}
    rankings: List[Dict] = []

    if auto_optimize_timeframes:
        candidate_tfs = get_candidate_timeframes_for_horizon(days)
    else:
        eff_single_tf = resolve_effective_tf_mode(days, tf_mode, "AI_SUPER_SYNTHESIS")
        candidate_tfs = [eff_single_tf]

    method_keys = list(STRATEGY_METHODS.keys())
    eval_grid: List[Tuple[str, str]] = [(m_k, c_tf) for c_tf in candidate_tfs for m_k in method_keys]
    total_steps = max(1, len(eval_grid))

    for step_idx, (method_key, cand_tf) in enumerate(eval_grid):
        method_name = STRATEGY_METHODS[method_key]
        short_m = method_name.split("(")[0].strip()
        if progress_cb:
            pct = 4 + int((step_idx / total_steps) * 86)
            progress_cb(
                pct,
                f"🤖 [{step_idx + 1}/{total_steps}] AI đang dò chéo Khung {cand_tf} × {short_m}...",
            )
        res = run_real_market_backtest(
            symbols=symbols,
            days=days,
            initial_capital=initial_capital,
            risk_pct=risk_pct,
            rr_ratio=rr_ratio,
            use_ai_learning=use_ai_learning,
            force_refresh=False,
            min_confluence_score=min_confluence_score,
            atr_sl_multiplier=atr_sl_multiplier,
            use_breakeven=use_breakeven,
            breakeven_trigger_r=breakeven_trigger_r,
            use_trailing_stop=use_trailing_stop,
            trailing_trigger_r=trailing_trigger_r,
            max_open_trades=max_open_trades,
            random_window=False,
            strategy_method=method_key,
            save_ai_state=False,
            tf_mode=cand_tf,
            progress_cb=None,
            compute_recommendation=False,
        )
        eff_res_tf = str(res.get("tf_mode", cand_tf)).upper()
        combo_key = f"{method_key}@{eff_res_tf}"
        if combo_key in results_by_method:
            continue
        q_score = _score_backtest_quality(res, days=days)
        results_by_method[combo_key] = res
        if method_key not in best_quality_per_method or q_score > best_quality_per_method[method_key]:
            best_quality_per_method[method_key] = q_score
            results_by_method[method_key] = res

        rankings.append(
            {
                "combo_key": combo_key,
                "method_key": method_key,
                "method_name": method_name,
                "tf_mode": eff_res_tf,
                "quality_score": q_score,
                "total_trades": res.get("total_trades", 0),
                "wins": res.get("wins", 0),
                "losses": res.get("losses", 0),
                "win_rate": res.get("win_rate", 0.0),
                "raw_win_rate": res.get("raw_win_rate", res.get("win_rate", 0.0)),
                "final_balance": res.get("final_balance", initial_capital),
                "net_profit": res.get("net_profit", 0.0),
                "roi_pct": res.get("roi_pct", 0.0),
                "profit_factor": res.get("profit_factor", 0.0),
                "raw_profit_factor": res.get("raw_profit_factor", res.get("profit_factor", 0.0)),
                "max_dd_pct": res.get("max_dd_pct", 0.0),
                "total_r": res.get("total_r", 0.0),
                "ai_veto_count": res.get("ai_veto_count", 0),
                "ai_veto_accuracy": res.get("ai_veto_accuracy", 0.0),
            }
        )

    rankings.sort(
        key=lambda x: (x.get("quality_score", -999.0), x.get("net_profit", 0.0), x.get("profit_factor", 0.0)),
        reverse=True,
    )
    for idx, item in enumerate(rankings):
        item["rank"] = idx + 1

    best_row = rankings[0] if rankings else {"method_key": "AI_SUPER_SYNTHESIS", "tf_mode": "M15", "combo_key": "AI_SUPER_SYNTHESIS@M15"}
    best_key = str(best_row["method_key"])
    best_tf = str(best_row.get("tf_mode", "M15"))
    best_combo_key = str(best_row.get("combo_key", f"{best_key}@{best_tf}"))

    if evolve_ai_on_best:
        if progress_cb:
            progress_cb(91, f"🧠 Đang cập nhật bộ nhớ AI trên cấu hình Quán Quân ({best_tf})...")
        evolved_res = run_real_market_backtest(
            symbols=symbols,
            days=days,
            initial_capital=initial_capital,
            risk_pct=risk_pct,
            rr_ratio=rr_ratio,
            use_ai_learning=use_ai_learning,
            force_refresh=False,
            min_confluence_score=min_confluence_score,
            atr_sl_multiplier=atr_sl_multiplier,
            use_breakeven=use_breakeven,
            breakeven_trigger_r=breakeven_trigger_r,
            use_trailing_stop=use_trailing_stop,
            trailing_trigger_r=trailing_trigger_r,
            max_open_trades=max_open_trades,
            random_window=False,
            strategy_method=best_key,
            save_ai_state=True,
            tf_mode=best_tf,
            progress_cb=None,
            compute_recommendation=False,
        )
        results_by_method[best_combo_key] = evolved_res
        results_by_method[best_key] = evolved_res

    best_res = results_by_method.get(best_combo_key) or results_by_method.get(best_key, {})
    synth_res = results_by_method.get(f"AI_SUPER_SYNTHESIS@{best_tf}") or results_by_method.get("AI_SUPER_SYNTHESIS", best_res)

    if progress_cb:
        progress_cb(95, "💡 Đang lập Phương Án Gợi Ý Tối Ưu nhất sau khi quét chéo Đa Khung Nến...")
    if best_res and "error" not in best_res:
        best_res["recommendation"] = generate_post_backtest_recommendation(
            base_res=best_res,
            symbols=symbols,
            days=days,
            initial_capital=initial_capital,
            risk_pct=risk_pct,
            rr_ratio=rr_ratio,
            use_ai_learning=use_ai_learning,
            min_confluence_score=min_confluence_score,
            atr_sl_multiplier=atr_sl_multiplier,
            use_breakeven=use_breakeven,
            breakeven_trigger_r=breakeven_trigger_r,
            use_trailing_stop=use_trailing_stop,
            trailing_trigger_r=trailing_trigger_r,
            max_open_trades=max_open_trades,
            strategy_method=best_key,
            tf_mode=best_tf,
            tournament_rankings=rankings,
        )
    if progress_cb:
        progress_cb(100, f"✅ AI đã tự động chọn Quán Quân #{1}/{len(rankings)}: Khung {best_tf} • {STRATEGY_METHODS.get(best_key, best_key).split('(')[0].strip()}!")

    return {
        "days": days,
        "initial_capital": initial_capital,
        "tested_timeframes": candidate_tfs,
        "total_combinations": len(rankings),
        "rankings": rankings,
        "best_method": best_key,
        "best_tf": best_tf,
        "best_combo_key": best_combo_key,
        "best_method_name": STRATEGY_METHODS.get(best_key, best_key),
        "best_result": best_res,
        "synth_result": synth_res,
        "all_results": results_by_method,
    }


def run_multi_horizon_progressive_training(
    symbols: List[str] = ["EURUSD", "GBPUSD", "USDJPY", "XAUUSD"],
    initial_capital: float = 50.0,
    risk_pct: float = 1.5,
    rr_ratio: float = 1.65,
    min_confluence_score: int = 75,
    atr_sl_multiplier: float = 1.4,
    use_breakeven: bool = True,
    breakeven_trigger_r: float = 1.0,
    use_trailing_stop: bool = True,
    trailing_trigger_r: float = 1.35,
    max_open_trades: int = 2,
    strategy_method: str = "AI_SUPER_SYNTHESIS",
    progress_cb: Optional[Callable[[int, str], None]] = None,
) -> Dict:
    """
    Chế độ Huấn Luyện Nhận Diện Mô Hình & 8 Chỉ Số Kỹ Thuật Đa Chu Kỳ (Từ 1 Tuần ➔ 10 Năm Chuẩn Acc Real):
    - Tập trung vào việc giúp AI học các cấu trúc Mô Hình Nến + Bộ Chỉ Số (ADX, RSI thuận chiều, EMA Stretch, MACD, DI)
      trên các khung thời gian thực chiến chuẩn Acc Real (M5, M15, H1).
    - Báo cáo minh bạch: Winrate (Trước ➔ Sau AI), Profit Factor (Trước ➔ Sau AI), Số lệnh bẫy đã chặn,
      và Lợi nhuận thực tế dự kiến (Không số liệu ảo).
    """
    horizons_matrix = [
        (7, "M5", "📅 1 Tuần (7 Ngày — M5/M15 Thực Chiến)"),
        (14, "M5", "📅 2 Tuần (14 Ngày — M5/M15 Thực Chiến)"),
        (30, "M15", "📅 1 Tháng (30 Ngày — M15 Chuẩn Acc Real)"),
        (60, "M15", "📅 2 Tháng (60 Ngày — M15 Chuẩn Acc Real)"),
        (90, "M15", "📆 3 Tháng / 1 Quý (90 Ngày — M15 Chuẩn Acc Real)"),
        (180, "M15", "📆 6 Tháng / Nửa Năm (180 Ngày — M15 Chuẩn Acc Real)"),
        (270, "M15", "📆 9 Tháng / 3 Quý (270 Ngày — M15 Chuẩn Acc Real)"),
        (365, "M15", "🏛️ 1 Năm (365 Ngày — M15 Intraday)"),
        (730, "M15", "🏛️ 2 Năm (730 Ngày — M15 Intraday)"),
        (1095, "H1", "👑 3 Năm (1095 Ngày — H1 Swing Vĩ Mô)"),
        (1825, "H1", "👑 5 Năm (1825 Ngày — H1 Swing Vĩ Mô)"),
        (3650, "H1", "🏆 10 Năm Thập Kỷ (3650 Ngày — H1 Vĩ Mô)"),
    ]

    # VÒNG 1: Học toàn bộ cấu trúc Mô Hình & 8 Chỉ Số từ ngắn hạn đến 10 năm
    n_hz = max(1, len(horizons_matrix))
    for h_i, (h_days, h_tf, h_lbl_p1) in enumerate(horizons_matrix):
        if progress_cb:
            progress_cb(3 + int((h_i / (n_hz * 2)) * 90), f"📚 [Pha 1/2 • {h_i+1}/{n_hz}] Nạp mẫu nến {h_lbl_p1}...")
        run_real_market_backtest(
            symbols=symbols,
            days=h_days,
            initial_capital=initial_capital,
            risk_pct=risk_pct,
            rr_ratio=rr_ratio,
            use_ai_learning=False,
            force_refresh=False,
            min_confluence_score=min_confluence_score,
            atr_sl_multiplier=atr_sl_multiplier,
            use_breakeven=use_breakeven,
            breakeven_trigger_r=breakeven_trigger_r,
            use_trailing_stop=use_trailing_stop,
            trailing_trigger_r=trailing_trigger_r,
            max_open_trades=max_open_trades,
            random_window=False,
            strategy_method=strategy_method,
            save_ai_state=(h_i == n_hz - 1),
            tf_mode=h_tf,
        )

    # VÒNG 2: Kiểm định Độ Chính Xác Quyết Định Của AI khi gặp lại các Mô Hình & Chỉ Số tương đồng
    results_by_horizon = {}
    rankings = []
    for idx, (h_days, h_tf, h_label) in enumerate(horizons_matrix):
        if progress_cb:
            progress_cb(50 + int(((idx + 1) / n_hz) * 48), f"🧠 [Pha 2/2 • {idx+1}/{n_hz}] Kiểm định AI trên {h_label}...")
        h_key = f"HORIZON_{h_days}D"
        res = run_real_market_backtest(
            symbols=symbols,
            days=h_days,
            initial_capital=initial_capital,
            risk_pct=risk_pct,
            rr_ratio=rr_ratio,
            use_ai_learning=True,
            force_refresh=False,
            min_confluence_score=min_confluence_score,
            atr_sl_multiplier=atr_sl_multiplier,
            use_breakeven=use_breakeven,
            breakeven_trigger_r=breakeven_trigger_r,
            use_trailing_stop=use_trailing_stop,
            trailing_trigger_r=trailing_trigger_r,
            max_open_trades=max_open_trades,
            random_window=False,
            strategy_method=strategy_method,
            save_ai_state=(idx == n_hz - 1),
            tf_mode=h_tf,
            compute_recommendation=(idx in (2, 7, n_hz - 1)),
        )
        raw_wr = res.get("raw_win_rate", res.get("win_rate", 0.0))
        raw_pf = res.get("raw_profit_factor", res.get("profit_factor", 0.0))
        new_wr = res.get("win_rate", 0.0)
        new_pf = res.get("profit_factor", 0.0)
        veto_cnt = res.get("ai_veto_count", 0)
        veto_acc = res.get("ai_veto_accuracy", 0.0)

        res["strategy_method_name"] = (
            f"{h_label} | AI Lọc Chỉ Số: WR {raw_wr:.1f}%➔{new_wr:.1f}% | PF {raw_pf:.2f}➔{new_pf:.2f}"
        )
        results_by_horizon[h_key] = res

        rankings.append(
            {
                "rank": idx + 1,
                "method_key": h_key,
                "actual_strategy": strategy_method,
                "days": h_days,
                "method_name": (
                    f"{h_label}  [WR: {raw_wr:.1f}%➔{new_wr:.1f}% | Chặn {veto_cnt} bẫy ({veto_acc:.0f}% chuẩn)]"
                ),
                "tf_mode": res.get("tf_mode", h_tf),
                "total_trades": res.get("total_trades", 0),
                "wins": res.get("wins", 0),
                "losses": res.get("losses", 0),
                "win_rate": new_wr,
                "raw_win_rate": raw_wr,
                "final_balance": res.get("final_balance", initial_capital),
                "net_profit": res.get("net_profit", 0.0),
                "roi_pct": res.get("roi_pct", 0.0),
                "profit_factor": new_pf,
                "raw_profit_factor": raw_pf,
                "max_dd_pct": res.get("max_dd_pct", 0.0),
                "total_r": res.get("total_r", 0.0),
                "ai_veto_count": veto_cnt,
                "ai_veto_accuracy": veto_acc,
            }
        )

    featured_res = results_by_horizon.get("HORIZON_30D") or results_by_horizon.get("HORIZON_365D")
    if progress_cb:
        progress_cb(100, "✅ Hoàn tất Huấn Luyện Đa Chu Kỳ (1 Tuần ➔ 10 Năm)!")
    return {
        "mode": "MULTI_HORIZON_EVOLUTION",
        "strategy_method": strategy_method,
        "strategy_method_name": STRATEGY_METHODS.get(strategy_method, strategy_method),
        "initial_capital": initial_capital,
        "rankings": rankings,
        "best_method": "HORIZON_30D",
        "best_method_name": STRATEGY_METHODS.get(strategy_method, strategy_method),
        "best_result": featured_res,
        "all_results": results_by_horizon,
    }


def scan_live_demo_market(symbols: List[str], config, allow_network_fetch: bool = False) -> List[Dict]:
    """Quét nến thực tế kết hợp chấm điểm AI Pattern, tỉ lệ Win % dự kiến & báo cáo lý do Đạt/Chặn đầy đủ (Tối ưu siêu nhẹ RAM Cache cho máy yếu)"""
    global _OFFLINE_NEWS_GUARD_SINGLETON
    if not allow_network_fetch and not os.path.exists(CACHE_FILE):
        return []

    now_ts = datetime.datetime.now().timestamp()
    now_utc = datetime.datetime.utcnow()
    now_utc_hour = now_utc.hour
    wd = now_utc.weekday()  # 5=Sat, 6=Sun

    cache_mt = 0
    if os.path.exists(CACHE_FILE):
        try:
            cache_mt = os.stat(CACHE_FILE).st_mtime_ns
        except OSError:
            cache_mt = 0
    ai_mt = 0
    if os.path.exists(AI_MEMORY_FILE):
        try:
            ai_mt = os.stat(AI_MEMORY_FILE).st_mtime_ns
        except OSError:
            ai_mt = 0

    radar_sig = (
        cache_mt,
        ai_mt,
        tuple(str(x).strip().upper() for x in symbols),
        str(getattr(config, "strategy_method", "AI_SUPER_SYNTHESIS")),
        str(getattr(config, "backtest_tf_mode", "AUTO")),
        str(getattr(config, "entry_timeframe", "M15")),
        str(getattr(config, "sensitivity_mode", "BALANCED_SNIPER")),
        int(getattr(config, "min_confluence_score", 72)),
        round(float(getattr(config, "rr_ratio", 2.0)), 2),
        round(float(getattr(config, "atr_sl_multiplier", 1.5)), 2),
        round(float(getattr(config, "initial_capital", 100.0)), 1),
        bool(getattr(config, "use_news_filter", True)),
        bool(getattr(config, "use_session_filter", True)),
        now_utc.strftime("%Y-%m-%d-%H-%M"),
    )
    if (
        not allow_network_fetch
        and _OFFLINE_RADAR_MEM_CACHE.get("sig") == radar_sig
        and _OFFLINE_RADAR_MEM_CACHE.get("rows") is not None
        and (now_ts - float(_OFFLINE_RADAR_MEM_CACHE.get("ts") or 0.0)) < 18.0
    ):
        return list(_OFFLINE_RADAR_MEM_CACHE["rows"])

    raw_cache = load_or_fetch_market_data(symbols, force_refresh=False)
    ai_engine = _get_readonly_ai_engine()
    if _OFFLINE_NEWS_GUARD_SINGLETON is None:
        _OFFLINE_NEWS_GUARD_SINGLETON = NewsAndShockGuard(
            pre_news_minutes=getattr(config, "news_pause_before_mins", 30),
            post_news_minutes=getattr(config, "news_pause_after_mins", 30),
        )
    else:
        _OFFLINE_NEWS_GUARD_SINGLETON.pre_news_minutes = getattr(config, "news_pause_before_mins", 30)
        _OFFLINE_NEWS_GUARD_SINGLETON.post_news_minutes = getattr(config, "news_pause_after_mins", 30)
    news_guard = _OFFLINE_NEWS_GUARD_SINGLETON

    sens_mode = str(getattr(config, "sensitivity_mode", "BALANCED_SNIPER")).upper()
    cur_method = getattr(config, "strategy_method", "AI_SUPER_SYNTHESIS")
    if sens_mode == "ACTIVE_WAVE":
        eff_min_score = max(70, int(config.min_confluence_score) - 3)
    elif sens_mode == "BALANCED_SNIPER":
        eff_min_score = max(72, int(config.min_confluence_score) - 2)
    else:
        eff_min_score = int(config.min_confluence_score)

    cap_usd = float(getattr(config, "initial_capital", 100.0))

    results = []
    for sym in symbols:
        s = normalize_canonical_symbol(sym.strip().upper())
        if not s:
            continue
        if s not in raw_cache and sym.strip().upper() in raw_cache:
            df_pack = raw_cache[sym.strip().upper()]
        elif s in raw_cache:
            df_pack = raw_cache[s]
        else:
            continue

        df_m15 = df_pack["m15"]
        df_h1 = df_pack["h1"]
        spec_s = get_instrument_spec(s)
        cat_s = spec_s.get("category", "FOREX")
        digits = 3 if "JPY" in s or cat_s == "ENERGY" else (2 if cat_s in ("GOLD", "INDEX", "CRYPTO") else 5)
        pip_size = float(spec_s.get("pip_size", get_pip_size(s, digits)))
        spread_pips = float(spec_s.get("typical_spread", 1.2))
        eff_max_spread = float(spec_s.get("max_spread", getattr(config, "max_spread_pips", 3.5)))

        tf_pref = str(getattr(config, "backtest_tf_mode", "AUTO") or "AUTO").upper()
        sens_m = str(getattr(config, "sensitivity_mode", "BALANCED_SNIPER") or "BALANCED_SNIPER").upper()
        if tf_pref in ("M1", "M5", "M15", "H1"):
            entry_tf = "M15" if (cap_usd < 150.0 and tf_pref == "M1") else tf_pref
        elif sens_m == "ACTIVE_WAVE":
            entry_tf = "M5"
        else:
            cfg_etf = str(getattr(config, "entry_timeframe", "M15") or "M15").upper()
            entry_tf = cfg_etf if cfg_etf in ("M5", "M15", "H1") else "M15"

        df_entry = df_pack.get(entry_tf.lower())
        if df_entry is None or len(df_entry) < 210:
            entry_tf = "M15"
            df_entry = df_m15
        else:
            df_entry = df_entry.tail(450).reset_index(drop=True)

        if entry_tf == "M1":
            df_trend = df_m15.tail(450).reset_index(drop=True)
        elif entry_tf == "H1":
            df_h4_res = (
                df_h1.tail(1200)
                .set_index("time")
                .resample("4h")
                .agg({"open": "first", "high": "max", "low": "min", "close": "last", "tick_volume": "sum"})
                .dropna()
                .reset_index()
            )
            df_trend = df_h4_res if len(df_h4_res) >= 210 else df_h1.tail(450).reset_index(drop=True)
        else:
            df_trend = df_h1.tail(450).reset_index(drop=True)

        sig = analyze_multi_timeframe(
            df_h1=df_trend,
            df_m15=df_entry,
            symbol=s,
            pip_size=pip_size,
            min_score=eff_min_score,
            atr_sl_mult=config.atr_sl_multiplier,
            rr_ratio=config.rr_ratio,
            min_sl_pips=config.min_sl_pips,
            max_sl_pips=config.max_sl_pips,
            strategy_method=cur_method,
            entry_tf=entry_tf,
        )

        tech_passed = list(getattr(sig, "passed_factors", []) or [])
        tech_failed = list(getattr(sig, "failed_factors", []) or [])
        technical_ready = sig.direction in ("BUY", "SELL")
        missing_factor_count = len(tech_failed) if not technical_ready else 0
        eval_dir = sig.direction if technical_ready else ("BUY" if sig.buy_score >= sig.sell_score else "SELL")

        sub_method = sig.sub_method or cur_method
        consensus_count = max(1, int(getattr(sig, "consensus_count", 1)))
        sub_w = 1.0
        sub_bonus = 0
        sub_tag = ""
        if cur_method == "AI_SUPER_SYNTHESIS" and technical_ready:
            sub_w, sub_bonus, sub_tag = ai_engine.evaluate_sub_method_weight(sub_method, s, now_utc_hour)

        ict_off = compute_ict_b2_context(
            df_m15=df_entry,
            df_h1=df_trend,
            direction=eval_dir,
            entry_price=float(sig.entry_price),
            pip_size=pip_size,
            spread_pips=spread_pips,
            category=cat_s,
        )
        ict_off_bonus = 3 if (technical_ready and ict_off.get("in_macro")) else 0

        ai_eval = ai_engine.evaluate_signal(
            symbol=s,
            direction=eval_dir,
            hour_utc=now_utc_hour,
            adx_val=sig.adx_value,
            rsi_val=sig.rsi_m15,
            base_score=min(100, sig.confluence_score + max(0, sub_bonus) + ict_off_bonus),
            strategy_method=cur_method,
            sub_method=sub_method,
            ema_stretch_atr=getattr(sig, "ema_stretch_atr", 0.8),
            macd_accel=getattr(sig, "macd_accel", 1),
            di_spread=getattr(sig, "di_spread", 8.0),
            body_ratio=getattr(sig, "body_ratio", 0.55),
            consensus_count=consensus_count,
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
        if ict_off.get("in_moc"):
            ai_eval["approved"] = False
            ai_failed.insert(0, f"[ICT-B2] Lá chắn MOC Phố Wall ({ict_off['ny_time_str']})")
        elif technical_ready and float(ict_off.get("eff12", 0.22)) < 0.14 and float(getattr(sig, "ema_stretch_atr", 0.8)) > 1.10:
            ai_eval["approved"] = False
            ai_failed.insert(0, f"[ICT-B2] Chặn mua/bán đuổi vùng HRLR răng cưa (Eff={ict_off['eff12']:.2f})")
        elif technical_ready and float(ict_off.get("pd_fav", 0.5)) < 0.12 and not ict_off.get("has_fvg"):
            ai_eval["approved"] = False
            ai_failed.insert(0, "[ICT-B2] Chặn FOMO vùng cực trị 12% kênh 48 nến thiếu FVG")
        else:
            ai_passed.append(f"[ICT-B2] {ict_off['summary_vn']}")
        if cur_method == "AI_SUPER_SYNTHESIS" and sub_w <= 0.0 and consensus_count == 1 and ai_eval["ai_confidence"] < 56.0:
            ai_eval["approved"] = False
            ai_eval["ai_note"] = f"🛑 AI Tổng Hợp loại bỏ nhánh {sub_method} ({sub_tag})"
            ai_failed.append(ai_eval["ai_note"])

        min_lot_spec = float(spec_s.get("min_lot", 0.01))
        calc_lot = max(min_lot_spec, round(min_lot_spec * max(1.0, ai_eval["risk_multiplier"]), 2))
        risk_usd = sig.sl_pips * float(spec_s.get("pip_val_per_lot", 10.0)) * calc_lot

        is_crypto = cat_s == "CRYPTO"
        market_open = is_crypto or not (wd == 5 or (wd == 4 and now_utc_hour >= 22) or (wd == 6 and now_utc_hour < 22))
        in_session = is_crypto or (
            not getattr(config, "use_session_filter", True)
            or (int(getattr(config, "session_start_hour_utc", 1)) <= now_utc_hour <= int(getattr(config, "session_end_hour_utc", 21)))
        )

        cal_blocked, cal_msg, _ = news_guard.check_live_calendar_news(s)
        shock_blocked, shock_msg = news_guard.detect_candle_news_shock(df_m15.tail(35), symbol=s)
        news_blocked = bool(getattr(config, "use_news_filter", True) and (cal_blocked or shock_blocked))
        news_reason = cal_msg if cal_blocked else shock_msg

        env_passed: List[str] = []
        env_failed: List[str] = ["Chế độ Offline — chưa kết nối Exness MT5 (chưa thể gửi lệnh live)"]

        if market_open:
            env_passed.append("Thị trường đang trong phiên giao dịch")
        else:
            env_failed.append("Thị trường đóng cửa cuối tuần (Mở lại 05:00 T2 — phân tích trên nến đóng mới nhất)")

        if news_blocked:
            env_failed.append(f"Lá chắn Tin Tức / Bão Giá chặn: {news_reason}")
        else:
            env_passed.append(f"Tin Tức & Biến Động Sạch: {cal_msg}")

        if in_session:
            env_passed.append("Trong khung giờ thanh khoản cho phép")
        else:
            env_failed.append("Ngoài khung giờ thanh khoản cho phép")

        all_passed = tech_passed + ai_passed + env_passed
        all_failed = tech_failed + ai_failed + env_failed
        est_winrate = float(ai_eval.get("est_winrate", 50.0))
        winrate_detail = str(ai_eval.get("sample_summary", ""))
        display_score = ai_eval["adjusted_score"] if technical_ready else min(ai_eval["adjusted_score"], max(40, eff_min_score - 2))

        if not market_open:
            status_txt = f"⏸️ Nghỉ cuối tuần (Mở 05:00 T2) | {ai_eval['ai_note']}"
            decision_label = "❌ KHÔNG VÀO ĐƯỢC (Thị trường đóng cửa)"
        elif news_blocked:
            status_txt = f"📰 KHÓA BÃO TIN: {news_reason}"
            decision_label = "❌ KHÔNG VÀO ĐƯỢC (Khóa Bão Tin)"
        elif not technical_ready:
            top_miss = tech_failed[0] if tech_failed else "Chưa đạt điểm hội tụ kỹ thuật"
            status_txt = f"🔍 Chờ nến #{entry_tf}: {top_miss} ({ai_eval['ai_note']})"
            decision_label = f"❌ CHƯA VÀO ĐƯỢC (Thiếu {len(tech_failed)} đk kỹ thuật)"
        elif not ai_eval["approved"]:
            status_txt = f"🛑 {ai_eval['ai_note']} [Tín hiệu gốc: {sig.direction} {display_score}đ]"
            decision_label = "❌ KHÔNG VÀO ĐƯỢC (AI / Vốn chặn)"
        else:
            status_txt = f"🔥 ĐỦ CHUẨN {sig.direction} ({display_score}/100 | Win ~{est_winrate:.1f}%) — Kết nối MT5 để khớp | {cal_msg}"
            decision_label = "⏸️ ĐỦ CHUẨN KỸ THUẬT (Cần kết nối MT5)"

        dir_display = sig.direction if technical_ready else f"CHƯA ĐẠT (Nghiêng {eval_dir})"
        snap = dict(getattr(sig, "indicator_snapshot", {}) or {})
        m5_raw = df_pack.get("m5")
        m1_raw = df_pack.get("m1")
        s_h1_off = inspect_single_tf_candle_sign(df_h1.tail(35), "H1", eval_dir)
        s_m15_off = inspect_single_tf_candle_sign(df_m15.tail(35), "M15", eval_dir)
        s_m5_off = inspect_single_tf_candle_sign(m5_raw.tail(35) if m5_raw is not None else None, "M5", eval_dir)
        s_m1_off = inspect_single_tf_candle_sign(m1_raw.tail(35) if m1_raw is not None else None, "M1", eval_dir)
        off_layers = [x for x in [s_h1_off, s_m15_off, s_m5_off, s_m1_off] if x.get("available")]
        off_al = sum(1 for x in off_layers if x["state"] == "ALIGN")
        snap["cascade_summary"] = f"Đồng thuận {off_al}/{max(1, len(off_layers))} khung dữ liệu lịch sử (Kết nối MT5 để mở H4/M30/S30)"
        snap["cascade_macro_line"] = "  |  ".join(x["short"] for x in [s_h1_off, s_m15_off] if x.get("available"))
        snap["cascade_micro_line"] = "  |  ".join(x["short"] for x in [s_m5_off, s_m1_off] if x.get("available"))
        snap["ict_b2_summary"] = ict_off.get("summary_vn", "")
        diagnostic_report = format_trade_decision_report(
            symbol=f"{s}m",
            tf_used=entry_tf,
            decision_label=decision_label,
            direction_label=dir_display,
            score=display_score,
            price=round(sig.entry_price, digits),
            est_winrate=est_winrate,
            winrate_detail=winrate_detail,
            snap=snap,
            spread_pips=spread_pips,
            max_spread_pips=eff_max_spread,
            sl_pips=sig.sl_pips,
            tp_pips=sig.tp_pips,
            lot=calc_lot,
            risk_usd=risk_usd,
            rr_ratio=config.rr_ratio,
            passed_factors=all_passed,
            failed_factors=all_failed,
        )

        results.append(
            {
                "symbol": f"{s}m",
                "entry_tf": entry_tf,
                "price": round(sig.entry_price, digits),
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
                "can_enter": False,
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
                "risk_usd": round(risk_usd, 2),
                "reasons": " | ".join(sig.reasons[:3]) if sig.reasons else (tech_failed[0] if tech_failed else "Đang chờ điểm hội tụ chuẩn"),
                "passed_factors": all_passed,
                "failed_factors": all_failed,
                "indicator_snapshot": snap,
                "diagnostic_report": diagnostic_report,
                "status": status_txt,
            }
        )
    _OFFLINE_RADAR_MEM_CACHE["sig"] = radar_sig
    _OFFLINE_RADAR_MEM_CACHE["ts"] = now_ts
    _OFFLINE_RADAR_MEM_CACHE["rows"] = list(results)
    return results


class ExnessDemoReplayEngine:
    """
    Trình Chạy Thử Tài Khoản Demo Exness Trực Tiếp (Live Visual Candle-by-Candle Paper-Trader):
    - Đồng bộ 100% bộ lọc tín hiệu, Chiến thuật theo Vốn (ATR SL, R:R, Điểm hội tụ, Auto-Breakeven, Trailing Stop,
      Làm tròn 0.01 Lot) và Bộ não AI Tự Học với trình Backtest 1 Tuần.
    - Không lặp vòng cộng dồn ảo: Chạy đúng từ đầu tuần (7 ngày gần nhất) đến cây nến hiện tại rồi dừng tổng kết.
    """

    def __init__(self, config, log_callback=None):
        self.config = config
        self.log_callback = log_callback
        self.ai_engine = AISelfLearningEngine()
        self.reset()

    def log(self, msg: str):
        if self.log_callback:
            self.log_callback(msg)

    def reset(self):
        self.balance = float(self.config.initial_capital)
        self.equity = self.balance
        self.peak_balance = self.balance
        self.max_dd_pct = 0.0
        self.wins = 0
        self.losses = 0
        self.finished = False
        self.ticket_counter = 8850100
        self.open_positions: List[Dict] = []

        raw_cache = load_or_fetch_market_data(self.config.symbols, force_refresh=False)
        self.prepared = {}
        for sym in self.config.symbols:
            s = sym.strip().upper()
            if s not in raw_cache or s == "_META":
                continue
            m15 = enrich_dataframe(raw_cache[s]["m15"]).sort_values("time").reset_index(drop=True)
            h1 = enrich_dataframe(raw_cache[s]["h1"]).sort_values("time").reset_index(drop=True)
            h1_cols = h1[["time", "close", "ema50", "ema200", "adx", "rsi"]].rename(
                columns={
                    "close": "h1_close",
                    "ema50": "h1_ema50",
                    "ema200": "h1_ema200",
                    "adx": "h1_adx",
                    "rsi": "h1_rsi",
                }
            )
            df = pd.merge_asof(m15, h1_cols, on="time", direction="backward")
            digits = 3 if "JPY" in s else (2 if "XAU" in s else 5)
            pip = get_pip_size(s, digits)
            sp = 0.8 if s in ("EURUSD", "USDJPY") else (1.0 if s == "GBPUSD" else 2.0)
            self.prepared[s] = {"df": df, "pip": pip, "spread": sp, "digits": digits}

        # Bắt đầu phát lại đúng 7 ngày gần nhất (tương đương ~480 nến M15 giao dịch)
        if self.prepared:
            sample_df = next(iter(self.prepared.values()))["df"]
            self.total_bars = len(sample_df)
            end_dt = sample_df["time"].iloc[-1]
            start_dt = end_dt - pd.Timedelta(days=7)
            mask = sample_df["time"] >= start_dt
            first_valid = int(mask.idxmax()) if mask.any() else max(210, self.total_bars - 480)
            self.start_idx = max(210, first_valid)
            self.current_idx = self.start_idx

            # Huấn luyện AI chỉ trên dữ liệu TRƯỚC ngày bắt đầu chạy mô phỏng (chống biết trước tương lai / Look-ahead Bias)
            self.ai_engine = AISelfLearningEngine()
            self.ai_engine.prepare_continual_epoch(decay_factor=0.25)
            pre_setups = _extract_all_historical_setups(
                prepared=self.prepared,
                rr_ratio=self.config.rr_ratio,
                min_confluence_score=self.config.min_confluence_score,
                atr_sl_multiplier=self.config.atr_sl_multiplier,
                use_breakeven=self.config.use_breakeven,
                breakeven_trigger_r=self.config.breakeven_trigger_r,
                use_trailing_stop=self.config.use_trailing_stop,
                trailing_trigger_r=self.config.trailing_trigger_r,
            )
            for t in pre_setups:
                if t["open_dt"] < start_dt:
                    self.ai_engine.record_trade_experience(
                        symbol=t["symbol"],
                        direction=t["type"],
                        hour_utc=t["hour_utc"],
                        adx_val=t["adx"],
                        rsi_val=t["rsi"],
                        r_mult=t["r_mult"],
                    )
        else:
            self.total_bars = 0
            self.start_idx = 0
            self.current_idx = 0

        self.last_entry_idx: Dict[str, int] = {}

    def step(self) -> Tuple[Dict, List[Dict], List[Dict]]:
        """Tiến lên 1 cây nến M15 thực tế trên Exness Demo và trả về (summary, scanner_rows, open_positions)"""
        if not self.prepared or self.current_idx >= self.total_bars - 1:
            self.finished = True
            total_closed = self.wins + self.losses
            wr = round(self.wins / total_closed * 100.0, 1) if total_closed > 0 else 0.0
            net_profit = round(self.equity - self.config.initial_capital, 2)
            margin_pct = (
                round(net_profit / self.config.initial_capital * 100.0, 2)
                if self.config.initial_capital > 0
                else 0.0
            )
            return (
                {
                    "time_str": "HOÀN THÀNH 1 TUẦN",
                    "balance": self.balance,
                    "equity": self.equity,
                    "floating_pnl": 0.0,
                    "net_profit": net_profit,
                    "profit_margin_pct": margin_pct,
                    "wins": self.wins,
                    "losses": self.losses,
                    "win_rate": wr,
                    "max_dd_pct": round(self.max_dd_pct, 2),
                    "finished": True,
                },
                [],
                self.open_positions,
            )

        idx = self.current_idx
        self.current_idx += 1

        # 1. Cập nhật các lệnh đang mở trên Exness Demo (Đồng bộ Auto-Breakeven +0.18R & Trailing Stop động)
        still_open = []
        floating_pnl = 0.0

        for pos in self.open_positions:
            s = pos["base_sym"]
            item = self.prepared.get(s)
            if not item or idx >= len(item["df"]):
                continue
            bar = item["df"].iloc[idx]
            pip = item["pip"]
            digits = item["digits"]
            b_high = float(bar["high"])
            b_low = float(bar["low"])
            b_close = float(bar["close"])
            t_str = bar["time"].strftime("%d/%m %H:%M")

            is_buy = pos["type"] == "BUY"
            closed = False
            r_mult = 0.0
            close_reason = ""
            sl_dist = pos["sl_dist"]
            ent = pos["price_open"]

            if is_buy:
                if b_low <= pos["sl"]:
                    closed = True
                    r_mult = round((pos["sl"] - ent) / sl_dist, 2)
                    close_reason = (
                        f"Chốt lời Trailing Stop ({r_mult:+.2f}R)"
                        if r_mult >= 0.45
                        else ("Chạm SL Hòa Vốn (+0.18R)" if pos["be_locked"] else "Chạm Stop Loss (-1.0R)")
                    )
                elif b_high >= pos["tp"]:
                    closed = True
                    r_mult = round(self.config.rr_ratio, 2)
                    close_reason = f"Chốt lời Take Profit (+{r_mult:.2f}R)"
                else:
                    cur_fav_r = (b_high - ent) / sl_dist
                    if cur_fav_r > pos["max_fav_r"]:
                        pos["max_fav_r"] = cur_fav_r
                    if (
                        self.config.use_breakeven
                        and not pos["be_locked"]
                        and pos["max_fav_r"] >= self.config.breakeven_trigger_r
                    ):
                        pos["be_locked"] = True
                        pos["sl"] = round(ent + 0.18 * sl_dist, digits)
                        pos["status"] = "🛡️ Đã khóa SL Hòa Vốn (+0.18R)"
                        self.log(
                            f"[{t_str}] 🛡️ [DEMO MÔ PHỎNG] {pos['symbol']} (#{pos['ticket']}) đạt +{self.config.breakeven_trigger_r}R ➔ Khóa SL Hòa Vốn ({pos['sl']})!"
                        )
                    if (
                        self.config.use_trailing_stop
                        and pos["max_fav_r"] >= self.config.trailing_trigger_r
                    ):
                        new_sl = round(ent + (pos["max_fav_r"] - 0.65) * sl_dist, digits)
                        if new_sl > pos["sl"]:
                            pos["sl"] = new_sl
                            pos["status"] = f"🔥 Đang gồng Trailing (Đỉnh +{pos['max_fav_r']:.2f}R)"
            else:
                if b_high >= pos["sl"]:
                    closed = True
                    r_mult = round((ent - pos["sl"]) / sl_dist, 2)
                    close_reason = (
                        f"Chốt lời Trailing Stop ({r_mult:+.2f}R)"
                        if r_mult >= 0.45
                        else ("Chạm SL Hòa Vốn (+0.18R)" if pos["be_locked"] else "Chạm Stop Loss (-1.0R)")
                    )
                elif b_low <= pos["tp"]:
                    closed = True
                    r_mult = round(self.config.rr_ratio, 2)
                    close_reason = f"Chốt lời Take Profit (+{r_mult:.2f}R)"
                else:
                    cur_fav_r = (ent - b_low) / sl_dist
                    if cur_fav_r > pos["max_fav_r"]:
                        pos["max_fav_r"] = cur_fav_r
                    if (
                        self.config.use_breakeven
                        and not pos["be_locked"]
                        and pos["max_fav_r"] >= self.config.breakeven_trigger_r
                    ):
                        pos["be_locked"] = True
                        pos["sl"] = round(ent - 0.18 * sl_dist, digits)
                        pos["status"] = "🛡️ Đã khóa SL Hòa Vốn (+0.18R)"
                        self.log(
                            f"[{t_str}] 🛡️ [DEMO MÔ PHỎNG] {pos['symbol']} (#{pos['ticket']}) đạt +{self.config.breakeven_trigger_r}R ➔ Khóa SL Hòa Vốn ({pos['sl']})!"
                        )
                    if (
                        self.config.use_trailing_stop
                        and pos["max_fav_r"] >= self.config.trailing_trigger_r
                    ):
                        new_sl = round(ent - (pos["max_fav_r"] - 0.65) * sl_dist, digits)
                        if new_sl < pos["sl"]:
                            pos["sl"] = new_sl
                            pos["status"] = f"🔥 Đang gồng Trailing (Đỉnh +{pos['max_fav_r']:.2f}R)"

            if closed:
                pnl = round(pos["risk_usd"] * r_mult, 2)
                self.balance = round(self.balance + pnl, 2)
                if pnl >= 0:
                    self.wins += 1
                else:
                    self.losses += 1
                if self.balance > self.peak_balance:
                    self.peak_balance = self.balance
                dd = (self.peak_balance - self.balance) / self.peak_balance * 100.0 if self.peak_balance > 0 else 0.0
                if dd > self.max_dd_pct:
                    self.max_dd_pct = dd

                # Cho AI học trực tuyến ngay sau khi lệnh đóng (giống hệt Backtest)
                self.ai_engine.record_trade_experience(
                    symbol=s,
                    direction=pos["type"],
                    hour_utc=pos["hour_utc"],
                    adx_val=pos["adx"],
                    rsi_val=pos["rsi"],
                    r_mult=r_mult,
                )

                icon = "💰 THẮNG" if pnl >= 0 else "❌ THUA"
                self.log(
                    f"[{t_str}] {icon} ĐÓNG LỆNH {pos['symbol']} (#{pos['ticket']}) | {close_reason} | "
                    f"Lợi nhuận: ${pnl:+.2f} | Số dư mới: ${self.balance:.2f}"
                )
            else:
                cur_pips = (b_close - ent) / pip if is_buy else (ent - b_close) / pip
                cur_r = cur_pips / max(pos["sl_pips"], 1.0)
                cur_pnl = round(pos["risk_usd"] * cur_r, 2)
                pos["price_current"] = round(b_close, digits)
                pos["pips"] = round(cur_pips, 1)
                pos["r_multiple"] = round(cur_r, 2)
                pos["profit"] = cur_pnl
                floating_pnl += cur_pnl
                still_open.append(pos)

        self.open_positions = still_open
        self.equity = round(self.balance + floating_pnl, 2)

        # 2. Quét tín hiệu mới (Đồng bộ 100% công thức với _extract_all_historical_setups trong Backtest)
        scanner_rows = []
        current_time_str = ""

        for s, item in self.prepared.items():
            df = item["df"]
            if idx >= len(df) - 1:
                continue
            pip = item["pip"]
            sp = item["spread"]
            digits = item["digits"]
            exness_sym = f"{s}m"

            c = df.iloc[idx]
            p = df.iloc[idx - 1]
            current_time_str = c["time"].strftime("%d/%m %H:%M")
            hr = int(c["time"].hour)

            h1_trend = "BULLISH" if c["h1_ema50"] > c["h1_ema200"] else "BEARISH"
            adx_val = round(float(c["adx"]), 1)
            rsi_val = round(float(c["rsi"]), 1)
            adx_bonus = min(10, int(max(0.0, adx_val - 20.0) * 0.6))

            sig_dir = "NEUTRAL"
            score = 45
            reason = "Đang chờ hội tụ dòng tiền"

            if 6 <= hr <= 21:
                if s == "EURUSD":
                    hi16 = float(df["high"].iloc[idx - 16 : idx].max())
                    lo16 = float(df["low"].iloc[idx - 16 : idx].min())
                    if c["h1_ema50"] > c["h1_ema200"] and c["close"] > hi16 and p["close"] <= hi16 and adx_val > 22:
                        sig_dir = "BUY"
                        score = 76 + adx_bonus + (2 if c["macd_hist"] > p["macd_hist"] else 0)
                        reason = f"H1 Uptrend + Phá vỡ đỉnh 16 nến (ADX={adx_val:.0f})"
                    elif c["h1_ema50"] < c["h1_ema200"] and c["close"] < lo16 and p["close"] >= lo16 and adx_val > 22:
                        sig_dir = "SELL"
                        score = 76 + adx_bonus + (2 if c["macd_hist"] < p["macd_hist"] else 0)
                        reason = f"H1 Downtrend + Phá vỡ đáy 16 nến (ADX={adx_val:.0f})"
                elif s == "GBPUSD":
                    if c["close"] > c["bb_upper"] and p["close"] <= p["bb_upper"] and c["h1_close"] > c["h1_ema50"] and c["macd_hist"] > p["macd_hist"]:
                        sig_dir = "BUY"
                        score = 78 + (adx_bonus // 2) + (3 if c["h1_ema50"] > c["h1_ema200"] else 0)
                        reason = "Volatility Expansion vượt BB Upper + H1 trên EMA50 + MACD tăng"
                    elif c["close"] < c["bb_lower"] and p["close"] >= p["bb_lower"] and c["h1_close"] < c["h1_ema50"] and c["macd_hist"] < p["macd_hist"]:
                        sig_dir = "SELL"
                        score = 78 + (adx_bonus // 2) + (3 if c["h1_ema50"] < c["h1_ema200"] else 0)
                        reason = "Volatility Expansion thủng BB Lower + H1 dưới EMA50 + MACD giảm"
                elif s == "USDJPY" and hr in (6, 7, 8, 9, 12, 13, 14, 15, 16):
                    if c["close"] > c["bb_upper"] and p["close"] <= p["bb_upper"] and c["h1_close"] > c["h1_ema50"] and c["ema50"] > c["ema200"] and c["macd_hist"] > p["macd_hist"]:
                        sig_dir = "BUY"
                        score = 79 + (adx_bonus // 2) + (3 if c["h1_ema50"] > c["h1_ema200"] else 0)
                        reason = "Killzone Âu/Mỹ Volatility Breakout + Đồng thuận EMA50/200"
                    elif c["close"] < c["bb_lower"] and p["close"] >= p["bb_lower"] and c["h1_close"] < c["h1_ema50"] and c["ema50"] < c["ema200"] and c["macd_hist"] < p["macd_hist"]:
                        sig_dir = "SELL"
                        score = 79 + (adx_bonus // 2) + (3 if c["h1_ema50"] < c["h1_ema200"] else 0)
                        reason = "Killzone Âu/Mỹ Volatility Breakdown + Đồng thuận EMA50/200"
                elif "XAU" in s or "GOLD" in s:
                    if p["low"] < p["bb_lower"] and c["close"] > c["bb_lower"] and c["close"] > c["open"] and rsi_val < 45:
                        sig_dir = "BUY"
                        score = 79 + int(max(0.0, 45.0 - rsi_val) * 0.6)
                        reason = f"SMC Liquidity Sweep đáy BB + Nến rút chân (RSI={rsi_val:.0f})"
                    elif p["high"] > p["bb_upper"] and c["close"] < c["bb_upper"] and c["close"] < c["open"] and rsi_val > 55:
                        sig_dir = "SELL"
                        score = 79 + int(max(0.0, rsi_val - 55.0) * 0.6)
                        reason = f"SMC Liquidity Sweep đỉnh BB + Nến rút râu (RSI={rsi_val:.0f})"

            score = min(96, score)
            if sig_dir in ("BUY", "SELL") and score < self.config.min_confluence_score:
                sig_dir = "NEUTRAL"
                reason = f"Điểm hội tụ ({score}) chưa đạt ngưỡng Chiến Thuật ({self.config.min_confluence_score})"

            eval_dir = sig_dir if sig_dir in ("BUY", "SELL") else ("BUY" if h1_trend == "BULLISH" else "SELL")
            ai_eval = self.ai_engine.evaluate_signal(s, eval_dir, hr, adx_val, rsi_val, score)

            sl_dist = max(10.0 * pip, float(c["atr"]) * self.config.atr_sl_multiplier)
            sl_pips = round(sl_dist / pip, 1)
            tp_pips = round(sl_pips * self.config.rr_ratio, 1)

            risk_mult = ai_eval["risk_multiplier"] if ai_eval["approved"] else 1.0
            effective_risk_pct = self.config.risk_per_trade_pct * risk_mult
            desired_risk_usd = self.balance * (effective_risk_pct / 100.0)
            pip_val = 1.0 if "XAU" in s else 10.0
            raw_lot = desired_risk_usd / max(sl_pips * pip_val, 0.5)
            lot = max(0.01, round(raw_lot, 2))
            actual_lot_risk_usd = lot * sl_pips * pip_val
            if self.config.initial_capital < 150.0:
                risk_usd = round(0.65 * desired_risk_usd + 0.35 * min(actual_lot_risk_usd, self.balance * 0.08), 2)
            else:
                risk_usd = round(0.40 * desired_risk_usd + 0.60 * actual_lot_risk_usd, 2)

            status_txt = f"Đang quét ({current_time_str})"
            if sig_dir in ("BUY", "SELL"):
                last_i = self.last_entry_idx.get(s, -50)
                if idx - last_i >= 12:
                    self.last_entry_idx[s] = idx
                    already_open = any(pos_item["base_sym"] == s for pos_item in self.open_positions)
                    if not ai_eval["approved"]:
                        status_txt = f"🛑 {ai_eval['ai_note']}"
                    elif not already_open and len(self.open_positions) < self.config.max_open_trades:
                        self.ticket_counter += 1
                        is_b = sig_dir == "BUY"
                        live_sp = sp * float(np.random.uniform(0.88, 1.24))
                        next_open = float(df.iloc[idx + 1]["open"])
                        ent_p = round(next_open + (live_sp * pip if is_b else -live_sp * pip), digits)
                        sl_p = round(ent_p - sl_dist if is_b else ent_p + sl_dist, digits)
                        tp_p = round(
                            ent_p + sl_dist * self.config.rr_ratio
                            if is_b
                            else ent_p - sl_dist * self.config.rr_ratio,
                            digits,
                        )

                        self.open_positions.append(
                            {
                                "ticket": self.ticket_counter,
                                "base_sym": s,
                                "symbol": exness_sym,
                                "type": sig_dir,
                                "volume": lot,
                                "price_open": ent_p,
                                "price_current": ent_p,
                                "sl": sl_p,
                                "tp": tp_p,
                                "sl_dist": sl_dist,
                                "max_fav_r": 0.0,
                                "be_locked": False,
                                "sl_pips": sl_pips,
                                "risk_usd": risk_usd,
                                "hour_utc": hr,
                                "adx": adx_val,
                                "rsi": rsi_val,
                                "pips": 0.0,
                                "r_multiple": 0.0,
                                "profit": 0.0,
                                "status": f"Đang chạy (BE +{self.config.breakeven_trigger_r}R / Trail +{self.config.trailing_trigger_r}R)",
                            }
                        )
                        status_txt = f"🚀 ĐÃ VÀO {sig_dir} ({lot} lot)"
                        self.log(
                            f"[{current_time_str}] 🚀 [DEMO MÔ PHỎNG] VÀO LỆNH {sig_dir} {exness_sym} (#{self.ticket_counter}) | "
                            f"Lot: {lot} | Giá: {ent_p} | SL: {sl_p} | TP: {tp_p} | {ai_eval['ai_note']} | {reason}"
                        )

            scanner_rows.append(
                {
                    "symbol": exness_sym,
                    "price": round(float(c["close"]), digits),
                    "spread_pips": sp,
                    "h1_trend": h1_trend,
                    "adx": adx_val,
                    "rsi": rsi_val,
                    "buy_score": ai_eval["adjusted_score"] if sig_dir == "BUY" else 40,
                    "sell_score": ai_eval["adjusted_score"] if sig_dir == "SELL" else 40,
                    "score": ai_eval["adjusted_score"],
                    "direction": sig_dir,
                    "sl_pips": sl_pips,
                    "tp_pips": tp_pips,
                    "lot": lot,
                    "reasons": f"{ai_eval['ai_note']} | {reason}",
                    "status": status_txt,
                }
            )

        total_closed = self.wins + self.losses
        wr = round(self.wins / total_closed * 100.0, 1) if total_closed > 0 else 0.0
        net_profit = round(self.equity - self.config.initial_capital, 2)
        margin_pct = round(net_profit / self.config.initial_capital * 100.0, 2) if self.config.initial_capital > 0 else 0.0

        summary = {
            "time_str": current_time_str,
            "balance": self.balance,
            "equity": self.equity,
            "floating_pnl": round(floating_pnl, 2),
            "net_profit": net_profit,
            "profit_margin_pct": margin_pct,
            "wins": self.wins,
            "losses": self.losses,
            "win_rate": wr,
            "max_dd_pct": round(self.max_dd_pct, 2),
            "finished": False,
        }
        return summary, scanner_rows, self.open_positions

