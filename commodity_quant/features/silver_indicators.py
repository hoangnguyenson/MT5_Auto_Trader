from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from typing import List, Optional, Sequence
from zoneinfo import ZoneInfo

from ..market_data.models import (
    NormalizedBar,
    VersionedInstrumentSpec,
    ensure_decimal,
    ensure_utc,
)

_NY_TZ = ZoneInfo("America/New_York")
_LONDON_TZ = ZoneInfo("Europe/London")


def classify_silver_session_liquidity(ts_utc: datetime) -> str:
    """
    Classifies UTC bar timestamp into global Silver futures liquidity regimes
    with full US/UK DST awareness (zero Forex pip or config.py dependency):
    - `LONDON_COMEX_OVERLAP`: COMEX NY morning overlapping London afternoon (08:00–12:00 NY)
    - `COMEX_NY_CORE`: COMEX NY core afternoon pit/electronic liquidity (12:00–15:30 NY)
    - `LONDON_OPEN`: London bullion morning before COMEX open (07:30–13:00 London, pre-08:00 NY)
    - `US_LATE_LOW_LIQ`: Pre-maintenance thin afternoon window (15:30–18:00 NY)
    - `ASIA_GLOBEX`: Overnight Shanghai/Tokyo/Globex electronic window
    """
    utc_dt = ensure_utc(ts_utc, "ts_utc")
    ny_dt = utc_dt.astimezone(_NY_TZ)
    lon_dt = utc_dt.astimezone(_LONDON_TZ)

    ny_mins = ny_dt.hour * 60 + ny_dt.minute
    lon_mins = lon_dt.hour * 60 + lon_dt.minute

    if 8 * 60 <= ny_mins < 12 * 60:
        return "LONDON_COMEX_OVERLAP"
    if 12 * 60 <= ny_mins < 15 * 60 + 30:
        return "COMEX_NY_CORE"
    if 15 * 60 + 30 <= ny_mins < 18 * 60:
        return "US_LATE_LOW_LIQ"
    if 7 * 60 + 30 <= lon_mins < 14 * 60:
        return "LONDON_OPEN"
    return "ASIA_GLOBEX"


def _decimal_sqrt(val: Decimal) -> Decimal:
    if val <= Decimal("0"):
        return Decimal("0")
    return val.sqrt()


@dataclass(frozen=True)
class SilverFeatureRow:
    bar: NormalizedBar
    ema_9: Decimal
    ema_21: Decimal
    ema_50: Decimal
    ema_200: Decimal
    rsi_14: Decimal
    macd_line: Decimal
    macd_signal: Decimal
    macd_hist: Decimal
    atr_14_price: Decimal
    atr_14_ticks: Decimal
    adx_14: Decimal
    plus_di_14: Decimal
    minus_di_14: Decimal
    bb_mid_20: Decimal
    bb_upper_20: Decimal
    bb_lower_20: Decimal
    bb_width_ticks: Decimal
    donchian_prior_high_16: Decimal
    donchian_prior_low_16: Decimal
    vsa_clv: Decimal
    vsa_money_flow_20: Decimal
    bar_range_ticks: Decimal
    session_liquidity_tag: str
    is_macro_whipsaw_shock: bool


def compute_silver_feature_pipeline(
    bars: Sequence[NormalizedBar],
    spec: VersionedInstrumentSpec,
    *,
    whipsaw_atr_multiplier: Decimal = Decimal("2.5"),
) -> List[SilverFeatureRow]:
    """
    Strictly causal (`bars[0..i]`), `Decimal`-exact futures-tick feature pipeline for
    Silver Nano (`SI5CO`) and Silver Micro (`SIL`).

    Computes:
    - EMA 9 / 21 / 50 / 200
    - Wilder RSI 14
    - MACD (12, 26, 9)
    - Wilder ATR 14 (in price and exact ticks = `atr_14_price / spec.tick_size`)
    - Wilder ADX 14 (`+DI`, `-DI`, `ADX`)
    - Bollinger Bands (20, 2.0 sigma) & width in ticks
    - Causal Donchian Channel (16 prior completed bars -> zero look-ahead!)
    - VSA Money Flow (Close Location Value & 20-bar normalized Money Flow ratio `[-1, +1]`)
    - DST-aware London / COMEX NY session liquidity tag
    - `2.5x ATR` whip-saw macro shock detector
    """
    if not bars:
        return []

    shock_mult = ensure_decimal(whipsaw_atr_multiplier, "whipsaw_atr_multiplier")
    tick_sz = spec.tick_size

    def _ema_alpha(period: int) -> Decimal:
        return Decimal("2") / Decimal(str(period + 1))

    a9 = _ema_alpha(9)
    a12 = _ema_alpha(12)
    a21 = _ema_alpha(21)
    a26 = _ema_alpha(26)
    a50 = _ema_alpha(50)
    a200 = _ema_alpha(200)
    a_sig = _ema_alpha(9)

    ema9 = bars[0].close
    ema12 = bars[0].close
    ema21 = bars[0].close
    ema26 = bars[0].close
    ema50 = bars[0].close
    ema200 = bars[0].close
    macd_sig = Decimal("0")

    avg_gain = Decimal("0")
    avg_loss = Decimal("0")
    atr14 = max(bars[0].high - bars[0].low, tick_sz)

    sm_tr = atr14
    sm_plus_dm = Decimal("0")
    sm_minus_dm = Decimal("0")
    adx14 = Decimal("15")

    closes_window_20: List[Decimal] = []
    mf_vol_window_20: List[Decimal] = []
    vol_window_20: List[Decimal] = []
    prior_highs_16: List[Decimal] = []
    prior_lows_16: List[Decimal] = []

    out: List[SilverFeatureRow] = []
    p14 = Decimal("14")
    p13 = Decimal("13")

    for idx, bar in enumerate(bars):
        c = bar.close
        h = bar.high
        low_px = bar.low
        vol = bar.volume

        if idx > 0:
            prev = bars[idx - 1]
            if bar.start_time_utc < prev.start_time_utc:
                raise ValueError("Input bars to Silver feature pipeline must be chronologically sorted.")

            ema9 = (c * a9) + (ema9 * (Decimal("1") - a9))
            ema12 = (c * a12) + (ema12 * (Decimal("1") - a12))
            ema21 = (c * a21) + (ema21 * (Decimal("1") - a21))
            ema26 = (c * a26) + (ema26 * (Decimal("1") - a26))
            ema50 = (c * a50) + (ema50 * (Decimal("1") - a50))
            ema200 = (c * a200) + (ema200 * (Decimal("1") - a200))

            delta = c - prev.close
            gain = delta if delta > Decimal("0") else Decimal("0")
            loss = (-delta) if delta < Decimal("0") else Decimal("0")
            avg_gain = ((avg_gain * p13) + gain) / p14
            avg_loss = ((avg_loss * p13) + loss) / p14

            tr = max(
                h - low_px,
                abs(h - prev.close),
                abs(low_px - prev.close),
            )
            atr14 = ((atr14 * p13) + tr) / p14

            up_move = h - prev.high
            down_move = prev.low - low_px
            plus_dm = up_move if (up_move > down_move and up_move > Decimal("0")) else Decimal("0")
            minus_dm = (
                down_move if (down_move > up_move and down_move > Decimal("0")) else Decimal("0")
            )

            sm_tr = ((sm_tr * p13) + tr) / p14
            sm_plus_dm = ((sm_plus_dm * p13) + plus_dm) / p14
            sm_minus_dm = ((sm_minus_dm * p13) + minus_dm) / p14
        else:
            tr = max(h - low_px, tick_sz)

        # RSI 14
        if idx == 0:
            rsi14 = Decimal("50")
        elif avg_loss == Decimal("0"):
            rsi14 = Decimal("100") if avg_gain > Decimal("0") else Decimal("50")
        else:
            rs = avg_gain / avg_loss
            rsi14 = Decimal("100") - (Decimal("100") / (Decimal("1") + rs))

        # MACD (12, 26, 9)
        macd_line = ema12 - ema26
        macd_sig = (macd_line * a_sig) + (macd_sig * (Decimal("1") - a_sig))
        macd_hist = macd_line - macd_sig

        # ADX 14
        if sm_tr <= Decimal("0"):
            plus_di = Decimal("0")
            minus_di = Decimal("0")
            dx = Decimal("0")
        else:
            plus_di = (sm_plus_dm / sm_tr) * Decimal("100")
            minus_di = (sm_minus_dm / sm_tr) * Decimal("100")
            di_sum = plus_di + minus_di
            dx = (abs(plus_di - minus_di) / di_sum) * Decimal("100") if di_sum > Decimal("0") else Decimal("0")
        if idx > 0:
            adx14 = ((adx14 * p13) + dx) / p14

        # Bollinger 20
        closes_window_20.append(c)
        if len(closes_window_20) > 20:
            closes_window_20.pop(0)
        n_bb = Decimal(str(len(closes_window_20)))
        bb_mid = sum(closes_window_20, Decimal("0")) / n_bb
        variance = sum(((px - bb_mid) * (px - bb_mid) for px in closes_window_20), Decimal("0")) / n_bb
        std_dev = _decimal_sqrt(variance)
        bb_upper = bb_mid + (Decimal("2") * std_dev)
        bb_lower = bb_mid - (Decimal("2") * std_dev)
        bb_width_ticks = (bb_upper - bb_lower) / tick_sz

        # Causal Donchian 16 (uses strictly prior completed bars when idx > 0)
        if prior_highs_16:
            donch_high_16 = max(prior_highs_16)
            donch_low_16 = min(prior_lows_16)
        else:
            donch_high_16 = h
            donch_low_16 = low_px

        # VSA Money Flow (Close Location Value in [-1, +1])
        bar_range = h - low_px
        if bar_range > Decimal("0"):
            clv = ((c - low_px) - (h - c)) / bar_range
        else:
            clv = Decimal("0")
        mf_vol_window_20.append(clv * vol)
        vol_window_20.append(vol)
        if len(mf_vol_window_20) > 20:
            mf_vol_window_20.pop(0)
            vol_window_20.pop(0)
        tot_vol_20 = sum(vol_window_20, Decimal("0"))
        vsa_mf_20 = (
            sum(mf_vol_window_20, Decimal("0")) / tot_vol_20
            if tot_vol_20 > Decimal("0")
            else Decimal("0")
        )

        atr_ticks = max(atr14 / tick_sz, Decimal("1"))
        bar_range_ticks = bar_range / tick_sz

        # 2.5x ATR whip-saw macro shock detector (requires baseline warmup >= 5 bars)
        is_shock = idx >= 5 and (bar_range_ticks >= (shock_mult * atr_ticks))
        liq_tag = classify_silver_session_liquidity(bar.start_time_utc)

        out.append(
            SilverFeatureRow(
                bar=bar,
                ema_9=ema9,
                ema_21=ema21,
                ema_50=ema50,
                ema_200=ema200,
                rsi_14=rsi14,
                macd_line=macd_line,
                macd_signal=macd_sig,
                macd_hist=macd_hist,
                atr_14_price=atr14,
                atr_14_ticks=atr_ticks,
                adx_14=adx14,
                plus_di_14=plus_di,
                minus_di_14=minus_di,
                bb_mid_20=bb_mid,
                bb_upper_20=bb_upper,
                bb_lower_20=bb_lower,
                bb_width_ticks=bb_width_ticks,
                donchian_prior_high_16=donch_high_16,
                donchian_prior_low_16=donch_low_16,
                vsa_clv=clv,
                vsa_money_flow_20=vsa_mf_20,
                bar_range_ticks=bar_range_ticks,
                session_liquidity_tag=liq_tag,
                is_macro_whipsaw_shock=is_shock,
            )
        )

        # Update prior Donchian window AFTER computing current row (guarantees zero look-ahead!)
        prior_highs_16.append(h)
        prior_lows_16.append(low_px)
        if len(prior_highs_16) > 16:
            prior_highs_16.pop(0)
            prior_lows_16.pop(0)

    return out
