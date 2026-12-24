from __future__ import annotations

from dataclasses import dataclass, field
from datetime import timedelta
from decimal import Decimal, ROUND_HALF_UP
from typing import Dict, Optional, Sequence, Tuple

from commodity_agent.app.risk.capital_tier_router import (
    AdvisoryMandate,
    CapitalTierPolicyConfig,
    evaluate_silver_contract_routing,
)

from ..features.silver_indicators import SilverFeatureRow
from ..market_data.models import VersionedInstrumentSpec, ensure_decimal
from ..market_data.session_calendar import (
    SessionCalendar,
    build_mxv_session_calendar_v1,
    hours_until_mandatory_close,
)


@dataclass(frozen=True)
class SilverStrategyConfig:
    strategy_id: str = "SILVER_TREND_PULLBACK_BREAKOUT_V1"
    strategy_version: str = "1.0.0"
    min_warmup_bars: int = 22
    adx_trend_threshold: Decimal = Decimal("18")
    atr_sl_multiplier: Decimal = Decimal("2.0")
    atr_tp_multiplier: Decimal = Decimal("3.5")
    min_stop_ticks: int = 10
    max_stop_ticks: int = 120
    pullback_ema21_tolerance_atr: Decimal = Decimal("0.8")
    risk_per_trade_pct: Decimal = Decimal("0.005")
    max_exposure_per_instrument_pct: Decimal = Decimal("0.30")
    avoid_maintenance_buffer_minutes: int = 15
    pre_fnd_cutoff_hours: Decimal = Decimal("48")
    allowed_liquidity_sessions: Tuple[str, ...] = field(
        default_factory=lambda: (
            "ASIA_GLOBEX",
            "LONDON_OPEN",
            "LONDON_COMEX_OVERLAP",
            "COMEX_NY_CORE",
        )
    )

    def __post_init__(self) -> None:
        for dec_f in (
            "adx_trend_threshold",
            "atr_sl_multiplier",
            "atr_tp_multiplier",
            "pullback_ema21_tolerance_atr",
            "risk_per_trade_pct",
            "max_exposure_per_instrument_pct",
            "pre_fnd_cutoff_hours",
        ):
            object.__setattr__(self, dec_f, ensure_decimal(getattr(self, dec_f), dec_f))


@dataclass(frozen=True)
class SilverStrategySignal:
    action: str  # BUY | SELL | HOLD
    target_instrument_id: str
    routed_instrument_id: str
    entry_reference_price: Decimal
    stop_loss_price: Decimal
    take_profit_price: Decimal
    stop_loss_ticks: int
    take_profit_ticks: int
    recommended_qty_lots: int
    capital_tier: str
    downshifted: bool
    regime_hint: str
    reason: str


class SilverTrendPullbackBreakoutStrategy:
    """
    Silver-First Baseline Strategy (`SI5CO` 100 oz Nano & `SIL` 1,000 oz Micro):
    - Combines Donchian-16 directional breakout and EMA-21 trend pullback setups.
    - Suppresses entries during `2.5x ATR` macro whip-saw shocks, closed/pre-maintenance
      sessions, and within `pre_fnd_cutoff_hours` of mandatory Pre-FND liquidation.
    - Produces tick-aligned (`0.005`) entry, ATR-tick SL/TP, and `Decimal`-exact
      3-Tier Capital-aware integer lot sizing (including automatic Tier-2 `SIL -> SI5CO` down-shift).
    """

    def __init__(
        self,
        config: Optional[SilverStrategyConfig] = None,
        session_calendar: Optional[SessionCalendar] = None,
        tier_policy: Optional[CapitalTierPolicyConfig] = None,
    ):
        self.config = config or SilverStrategyConfig()
        self.session_calendar = session_calendar or build_mxv_session_calendar_v1()
        self.tier_policy = tier_policy or CapitalTierPolicyConfig(
            pre_fnd_cutoff_hours=self.config.pre_fnd_cutoff_hours
        )

    def evaluate_at_index(
        self,
        *,
        features: Sequence[SilverFeatureRow],
        index: int,
        target_spec: VersionedInstrumentSpec,
        catalog: Dict[str, VersionedInstrumentSpec],
        account_id: str,
        account_equity_vnd: Decimal,
        fx_rate_usd_vnd: Decimal = Decimal("25850"),
        advisory_mandate: Optional[AdvisoryMandate] = None,
    ) -> SilverStrategySignal:
        if index < 0 or index >= len(features):
            raise IndexError(f"Feature index {index} out of bounds.")

        row = features[index]
        bar = row.bar
        px = target_spec.round_to_tick(bar.close)
        eq = ensure_decimal(account_equity_vnd, "account_equity_vnd")
        fx = ensure_decimal(fx_rate_usd_vnd, "fx_rate_usd_vnd")

        def _hold(reason: str, regime_hint: str = "NEUTRAL") -> SilverStrategySignal:
            return SilverStrategySignal(
                action="HOLD",
                target_instrument_id=target_spec.instrument_id,
                routed_instrument_id=target_spec.instrument_id,
                entry_reference_price=px,
                stop_loss_price=px,
                take_profit_price=px,
                stop_loss_ticks=0,
                take_profit_ticks=0,
                recommended_qty_lots=0,
                capital_tier="UNROUTED",
                downshifted=False,
                regime_hint=regime_hint,
                reason=reason,
            )

        if index < self.config.min_warmup_bars:
            return _hold("WARMUP_INSUFFICIENT_BARS")

        if row.is_macro_whipsaw_shock:
            return _hold("MACRO_WHIPSAW_SHOCK_SUPPRESSED", regime_hint="HIGH_VOLATILITY_SHOCK")

        # Session open & pre-maintenance buffer check
        eval_ts = bar.end_time_utc
        if not self.session_calendar.is_session_open(target_spec, eval_ts):
            return _hold("SESSION_CLOSED")
        lookahead_break_ts = eval_ts + timedelta(minutes=self.config.avoid_maintenance_buffer_minutes)
        if not self.session_calendar.is_session_open(target_spec, lookahead_break_ts):
            return _hold("PRE_MAINTENANCE_BREAK_FILTER")

        if (
            self.config.allowed_liquidity_sessions
            and row.session_liquidity_tag not in self.config.allowed_liquidity_sessions
        ):
            return _hold(f"LOW_LIQUIDITY_SESSION:{row.session_liquidity_tag}")

        # Pre-FND check (only hard-hold here if NOT eligible for Tier-2 SIL->SI5CO down-shift)
        rem_fnd = hours_until_mandatory_close(target_spec, eval_ts)
        if (
            rem_fnd is not None
            and rem_fnd <= self.config.pre_fnd_cutoff_hours
            and target_spec.canonical_symbol != "SIL"
        ):
            return _hold("PRE_FND_CUTOFF_WINDOW")

        # Determine directional setup (strictly causal using features[index] and features[index - 1])
        prev_row = features[index - 1]
        c = bar.close
        uptrend = row.ema_21 > row.ema_50 and row.adx_14 >= self.config.adx_trend_threshold
        downtrend = row.ema_21 < row.ema_50 and row.adx_14 >= self.config.adx_trend_threshold

        pullback_band = row.atr_14_price * self.config.pullback_ema21_tolerance_atr
        bull_breakout = uptrend and c > row.donchian_prior_high_16 and row.vsa_money_flow_20 >= Decimal("0")
        bull_pullback = (
            uptrend
            and abs(prev_row.bar.low - prev_row.ema_21) <= pullback_band
            and c > row.ema_9
            and Decimal("42") <= row.rsi_14 <= Decimal("72")
            and row.macd_hist >= prev_row.macd_hist
        )

        bear_breakout = downtrend and c < row.donchian_prior_low_16 and row.vsa_money_flow_20 <= Decimal("0")
        bear_pullback = (
            downtrend
            and abs(prev_row.bar.high - prev_row.ema_21) <= pullback_band
            and c < row.ema_9
            and Decimal("28") <= row.rsi_14 <= Decimal("58")
            and row.macd_hist <= prev_row.macd_hist
        )

        action = "HOLD"
        setup_reason = "NO_SETUP"
        regime_hint = "RANGE_BOUND"
        if bull_breakout:
            action = "BUY"
            setup_reason = "BULL_DONCHIAN16_BREAKOUT"
            regime_hint = "TREND_UP"
        elif bull_pullback:
            action = "BUY"
            setup_reason = "BULL_EMA21_TREND_PULLBACK"
            regime_hint = "TREND_UP"
        elif bear_breakout:
            action = "SELL"
            setup_reason = "BEAR_DONCHIAN16_BREAKOUT"
            regime_hint = "TREND_DOWN"
        elif bear_pullback:
            action = "SELL"
            setup_reason = "BEAR_EMA21_TREND_PULLBACK"
            regime_hint = "TREND_DOWN"

        if action == "HOLD":
            return _hold(setup_reason, regime_hint=regime_hint)

        raw_sl_ticks = int(
            (row.atr_14_ticks * self.config.atr_sl_multiplier).quantize(
                Decimal("1"), rounding=ROUND_HALF_UP
            )
        )
        sl_ticks = max(self.config.min_stop_ticks, min(self.config.max_stop_ticks, raw_sl_ticks))

        raw_tp_ticks = int(
            (row.atr_14_ticks * self.config.atr_tp_multiplier).quantize(
                Decimal("1"), rounding=ROUND_HALF_UP
            )
        )
        tp_ticks = max(sl_ticks + 4, raw_tp_ticks)

        # Evaluate 3-Tier Capital Suitability & Dynamic Silver Nano Down-Shift
        routing = evaluate_silver_contract_routing(
            account_id=account_id,
            account_equity_vnd=eq,
            target_spec=target_spec,
            requested_qty_lots=1,
            catalog=catalog,
            now_utc=eval_ts,
            policy=self.tier_policy,
            advisory_mandate=advisory_mandate,
            max_exposure_per_instrument_pct=self.config.max_exposure_per_instrument_pct,
            stop_loss_ticks=sl_ticks,
            risk_per_trade_pct=self.config.risk_per_trade_pct,
            fx_rate_usd_vnd=fx,
        )
        if not routing.allowed:
            return _hold(f"TIER_ROUTING_BLOCKED:{routing.reason_code}", regime_hint=regime_hint)

        routed_spec = routing.routed_spec
        if routing.downshifted:
            qty_lots = routing.routed_qty_lots
        else:
            # Decimal-exact risk & margin position sizing on non-downshifted contract
            risk_budget_vnd = eq * self.config.risk_per_trade_pct
            per_lot_risk_vnd = Decimal(str(sl_ticks)) * routed_spec.tick_value_vnd(fx)
            risk_lots = int(risk_budget_vnd // per_lot_risk_vnd) if per_lot_risk_vnd > Decimal("0") else 0

            margin_budget_vnd = eq * self.config.max_exposure_per_instrument_pct
            margin_lots = int(margin_budget_vnd // routed_spec.effective_initial_margin_vnd)
            qty_lots = min(risk_lots, margin_lots, 5)
            if qty_lots < 1:
                return _hold("RISK_OR_MARGIN_BUDGET_BELOW_1_LOT", regime_hint=regime_hint)

        entry_px = routed_spec.round_to_tick(c)
        sl_delta = routed_spec.ticks_to_price_delta(sl_ticks)
        tp_delta = routed_spec.ticks_to_price_delta(tp_ticks)

        if action == "BUY":
            sl_px = routed_spec.round_to_tick(entry_px - sl_delta)
            tp_px = routed_spec.round_to_tick(entry_px + tp_delta)
        else:
            sl_px = routed_spec.round_to_tick(entry_px + sl_delta)
            tp_px = routed_spec.round_to_tick(entry_px - tp_delta)

        return SilverStrategySignal(
            action=action,
            target_instrument_id=target_spec.instrument_id,
            routed_instrument_id=routed_spec.instrument_id,
            entry_reference_price=entry_px,
            stop_loss_price=sl_px,
            take_profit_price=tp_px,
            stop_loss_ticks=sl_ticks,
            take_profit_ticks=tp_ticks,
            recommended_qty_lots=qty_lots,
            capital_tier=routing.capital_tier.value,
            downshifted=routing.downshifted,
            regime_hint=regime_hint,
            reason=f"{setup_reason}|{routing.reason_code}",
        )
