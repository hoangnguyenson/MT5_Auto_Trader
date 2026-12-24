from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal, ROUND_HALF_UP
from typing import Any, Dict, List, Optional, Sequence, Tuple

from commodity_agent.app.risk.capital_tier_router import (
    AdvisoryMandate,
    CapitalTierPolicyConfig,
)

from ..features.silver_indicators import SilverFeatureRow, compute_silver_feature_pipeline
from ..market_data.models import (
    BarQualityStatus,
    NormalizedBar,
    VersionedInstrumentSpec,
    ensure_decimal,
)
from ..market_data.session_calendar import (
    SessionCalendar,
    build_mxv_session_calendar_v1,
    hours_until_mandatory_close,
    select_active_front_month,
)
from ..strategies.silver_baseline import (
    SilverStrategySignal,
    SilverTrendPullbackBreakoutStrategy,
)


def _dec_sqrt(val: Decimal) -> Decimal:
    if val <= Decimal("0"):
        return Decimal("0")
    return val.sqrt()


@dataclass(frozen=True)
class BacktestAssumptions:
    account_id: str = "BACKTEST-MXV-001"
    initial_equity_vnd: Decimal = Decimal("250000000")
    fx_rate_usd_vnd: Decimal = Decimal("25850")
    spread_ticks: int = 1
    slippage_ticks_per_side: int = 1
    rollover_buffer_hours: int = 48
    close_before_daily_maintenance: bool = False

    def __post_init__(self) -> None:
        object.__setattr__(
            self,
            "initial_equity_vnd",
            ensure_decimal(self.initial_equity_vnd, "initial_equity_vnd"),
        )
        object.__setattr__(
            self,
            "fx_rate_usd_vnd",
            ensure_decimal(self.fx_rate_usd_vnd, "fx_rate_usd_vnd"),
        )
        if self.spread_ticks < 0 or self.slippage_ticks_per_side < 0:
            raise ValueError("spread_ticks and slippage_ticks_per_side must be >= 0.")

    def to_dict(self) -> Dict[str, Any]:
        return {
            "account_id": self.account_id,
            "initial_equity_vnd": str(self.initial_equity_vnd),
            "fx_rate_usd_vnd": str(self.fx_rate_usd_vnd),
            "spread_ticks": self.spread_ticks,
            "slippage_ticks_per_side": self.slippage_ticks_per_side,
            "rollover_buffer_hours": self.rollover_buffer_hours,
            "close_before_daily_maintenance": self.close_before_daily_maintenance,
            "execution_timing": "NEXT_BAR_OPEN_CAUSAL_NO_LOOKAHEAD",
            "fee_model": "ROUND_TURN_ENTRY_AND_EXIT_PER_LOT_VND",
        }


@dataclass(frozen=True)
class BacktestTradeRecord:
    trade_index: int
    instrument_id: str
    side: str
    qty_lots: int
    entry_time_utc: datetime
    exit_time_utc: datetime
    entry_price: Decimal
    exit_price: Decimal
    gross_pnl_vnd: Decimal
    round_turn_fee_vnd: Decimal
    net_pnl_vnd: Decimal
    capital_tier: str
    downshifted: bool
    exit_reason: str


@dataclass(frozen=True)
class RolloverEventRecord:
    from_instrument_id: str
    to_instrument_id: Optional[str]
    rollover_time_utc: datetime
    closed_open_position_lots: int
    from_close_price: Decimal
    to_open_price: Optional[Decimal]
    basis_gap_ticks: Optional[Decimal]


@dataclass(frozen=True)
class BacktestReport:
    dataset_version: str
    strategy_version: str
    code_version: str
    assumptions: Dict[str, Any]
    initial_equity_vnd: Decimal
    final_equity_vnd: Decimal
    net_pnl_vnd: Decimal
    total_fees_vnd: Decimal
    total_trades: int
    win_rate_pct: Decimal
    max_drawdown_pct: Decimal
    profit_factor: Decimal
    expectancy_vnd: Decimal
    sharpe_ratio: Decimal
    sortino_ratio: Decimal
    avg_exposure_pct: Decimal
    turnover_lots: int
    missing_bars_count: int
    rollover_events_count: int
    trades: Tuple[BacktestTradeRecord, ...]
    rollover_events: Tuple[RolloverEventRecord, ...]
    equity_curve_vnd: Tuple[Decimal, ...]


@dataclass
class _OpenFuturesPosition:
    instrument_id: str
    side: str  # BUY | SELL
    qty_lots: int
    entry_time_utc: datetime
    entry_price: Decimal
    stop_loss_price: Decimal
    take_profit_price: Decimal
    entry_fee_vnd: Decimal
    capital_tier: str
    downshifted: bool


class SilverFuturesBacktester:
    """
    Reproducible, `Decimal`-exact Silver Futures Backtest Engine supporting:
    - Multi-scale contracts (`SI5CO` 100 oz Nano & `SIL` 1,000 oz Micro)
    - Exact tick size (`0.005`), tick value, spread + slippage ticks, and round-turn MXV fees
    - MXV 120% margin validation & 3-Tier Capital Suitability + Dynamic Nano Down-Shift
    - Pre-FND Front-Month Contract Rollover (closing expiring contract & switching to next lead month)
    - Causal next-bar-open execution (`signal[t] -> fill at open[t+1]`, zero look-ahead bias)
    """

    def __init__(
        self,
        *,
        catalog: Dict[str, VersionedInstrumentSpec],
        strategy: Optional[SilverTrendPullbackBreakoutStrategy] = None,
        assumptions: Optional[BacktestAssumptions] = None,
        session_calendar: Optional[SessionCalendar] = None,
        code_version: str = "1.0.0",
    ):
        self.catalog = dict(catalog)
        self.session_calendar = session_calendar or build_mxv_session_calendar_v1()
        self.assumptions = assumptions or BacktestAssumptions()
        self.strategy = strategy or SilverTrendPullbackBreakoutStrategy(
            session_calendar=self.session_calendar,
            tier_policy=CapitalTierPolicyConfig(
                pre_fnd_cutoff_hours=Decimal(str(self.assumptions.rollover_buffer_hours))
            ),
        )
        self.code_version = code_version

    def _apply_execution_friction(
        self,
        raw_price: Decimal,
        side: str,
        spec: VersionedInstrumentSpec,
        is_entry: bool,
    ) -> Decimal:
        # Spread applies half/full on aggressive Buy vs Sell; align strictly to contract tick_size
        spread_ticks = self.assumptions.spread_ticks if side == "BUY" else 0
        friction_ticks = spread_ticks + self.assumptions.slippage_ticks_per_side
        delta = spec.ticks_to_price_delta(friction_ticks)
        px = (raw_price + delta) if side == "BUY" else (raw_price - delta)
        return spec.round_to_tick(px)

    def run(
        self,
        bars_by_instrument: Dict[str, Sequence[NormalizedBar]],
        *,
        primary_canonical_symbol: str = "SI5CO",
        dataset_version: str = "mxv_silver_dataset_v1",
        advisory_mandate: Optional[AdvisoryMandate] = None,
    ) -> BacktestReport:
        # Precompute strictly causal indicator timelines per instrument
        features_by_inst: Dict[str, List[SilverFeatureRow]] = {}
        bar_map_by_inst_ts: Dict[str, Dict[datetime, Tuple[int, SilverFeatureRow]]] = {}
        all_timestamps_set = set()
        missing_bars_count = 0

        for inst_id, bars in bars_by_instrument.items():
            if inst_id not in self.catalog or not bars:
                continue
            spec = self.catalog[inst_id]
            feat_rows = compute_silver_feature_pipeline(bars, spec)
            features_by_inst[inst_id] = feat_rows
            ts_lookup: Dict[datetime, Tuple[int, SilverFeatureRow]] = {}
            for idx, frow in enumerate(feat_rows):
                b = frow.bar
                ts_lookup[b.start_time_utc] = (idx, frow)
                if b.instrument_id in [
                    s.instrument_id
                    for s in self.catalog.values()
                    if s.canonical_symbol == primary_canonical_symbol
                ]:
                    all_timestamps_set.add(b.start_time_utc)
                if b.prior_empty_buckets_skipped > 0:
                    missing_bars_count += b.prior_empty_buckets_skipped
                elif b.quality_status != BarQualityStatus.OK.value:
                    missing_bars_count += 1
            bar_map_by_inst_ts[inst_id] = ts_lookup

        if not all_timestamps_set:
            for ts_lookup in bar_map_by_inst_ts.values():
                all_timestamps_set.update(ts_lookup.keys())

        timeline = sorted(all_timestamps_set)
        primary_contracts = [
            s for s in self.catalog.values() if s.canonical_symbol == primary_canonical_symbol
        ]
        if not primary_contracts:
            raise ValueError(f"No contracts in catalog for canonical_symbol={primary_canonical_symbol}")

        cash_vnd = self.assumptions.initial_equity_vnd
        total_fees_vnd = Decimal("0")
        turnover_lots = 0
        trades: List[BacktestTradeRecord] = []
        rollover_events: List[RolloverEventRecord] = []
        equity_curve: List[Decimal] = [cash_vnd]
        exposure_ratios: List[Decimal] = []

        open_pos: Optional[_OpenFuturesPosition] = None
        pending_signal: Optional[SilverStrategySignal] = None
        current_front_spec: Optional[VersionedInstrumentSpec] = None

        def _close_open_position(
            pos: _OpenFuturesPosition,
            exit_raw_price: Decimal,
            exit_time_utc: datetime,
            exit_reason: str,
        ) -> None:
            nonlocal cash_vnd, total_fees_vnd, turnover_lots, open_pos
            pos_spec = self.catalog[pos.instrument_id]
            close_side = "SELL" if pos.side == "BUY" else "BUY"
            exit_px = self._apply_execution_friction(
                exit_raw_price, close_side, pos_spec, is_entry=False
            )
            exit_fee = pos_spec.fee_per_lot_vnd * Decimal(str(pos.qty_lots))
            cash_vnd -= exit_fee
            total_fees_vnd += exit_fee
            turnover_lots += pos.qty_lots

            px_diff = (
                (exit_px - pos.entry_price)
                if pos.side == "BUY"
                else (pos.entry_price - exit_px)
            )
            ticks_diff = px_diff / pos_spec.tick_size
            gross_pnl = (
                ticks_diff
                * pos_spec.tick_value_vnd(self.assumptions.fx_rate_usd_vnd)
                * Decimal(str(pos.qty_lots))
            )
            cash_vnd += gross_pnl
            rt_fee = pos.entry_fee_vnd + exit_fee
            net_pnl = gross_pnl - rt_fee

            trades.append(
                BacktestTradeRecord(
                    trade_index=len(trades) + 1,
                    instrument_id=pos.instrument_id,
                    side=pos.side,
                    qty_lots=pos.qty_lots,
                    entry_time_utc=pos.entry_time_utc,
                    exit_time_utc=exit_time_utc,
                    entry_price=pos.entry_price,
                    exit_price=exit_px,
                    gross_pnl_vnd=gross_pnl,
                    round_turn_fee_vnd=rt_fee,
                    net_pnl_vnd=net_pnl,
                    capital_tier=pos.capital_tier,
                    downshifted=pos.downshifted,
                    exit_reason=exit_reason,
                )
            )
            open_pos = None

        for ts_utc in timeline:
            # 1. Check Front-Month Contract Selection & Pre-FND Rollover
            desired_front = select_active_front_month(
                primary_contracts,
                as_of_utc=ts_utc,
                rollover_buffer_hours=self.assumptions.rollover_buffer_hours,
            )

            if current_front_spec is None and desired_front is not None:
                current_front_spec = desired_front
            elif (
                current_front_spec is not None
                and desired_front is not None
                and desired_front.instrument_id != current_front_spec.instrument_id
            ):
                old_id = current_front_spec.instrument_id
                new_id = desired_front.instrument_id
                old_lookup = bar_map_by_inst_ts.get(old_id, {}).get(ts_utc)
                new_lookup = bar_map_by_inst_ts.get(new_id, {}).get(ts_utc)

                old_px = (
                    old_lookup[1].bar.open
                    if old_lookup is not None
                    else (open_pos.entry_price if open_pos else current_front_spec.tick_size)
                )
                new_px = new_lookup[1].bar.open if new_lookup is not None else None
                basis_ticks = (
                    ((new_px - old_px) / current_front_spec.tick_size)
                    if new_px is not None
                    else None
                )
                closed_lots = 0
                if open_pos is not None and open_pos.instrument_id == old_id:
                    closed_lots = open_pos.qty_lots
                    _close_open_position(
                        open_pos,
                        exit_raw_price=old_px,
                        exit_time_utc=ts_utc,
                        exit_reason="PRE_FND_CONTRACT_ROLLOVER",
                    )
                pending_signal = None
                rollover_events.append(
                    RolloverEventRecord(
                        from_instrument_id=old_id,
                        to_instrument_id=new_id,
                        rollover_time_utc=ts_utc,
                        closed_open_position_lots=closed_lots,
                        from_close_price=old_px,
                        to_open_price=new_px,
                        basis_gap_ticks=basis_ticks,
                    )
                )
                current_front_spec = desired_front

            # Also enforce mandatory Pre-FND liquidation on ANY open position even if no next contract exists
            if open_pos is not None:
                pos_spec = self.catalog[open_pos.instrument_id]
                rem_hrs = hours_until_mandatory_close(pos_spec, ts_utc)
                if rem_hrs is not None and rem_hrs <= Decimal(
                    str(self.assumptions.rollover_buffer_hours)
                ):
                    pos_lookup = bar_map_by_inst_ts.get(open_pos.instrument_id, {}).get(ts_utc)
                    liq_px = (
                        pos_lookup[1].bar.open if pos_lookup is not None else open_pos.entry_price
                    )
                    closed_lots = open_pos.qty_lots
                    _close_open_position(
                        open_pos,
                        exit_raw_price=liq_px,
                        exit_time_utc=ts_utc,
                        exit_reason="MANDATORY_PRE_FND_LIQUIDATION",
                    )
                    rollover_events.append(
                        RolloverEventRecord(
                            from_instrument_id=pos_spec.instrument_id,
                            to_instrument_id=(
                                desired_front.instrument_id if desired_front else None
                            ),
                            rollover_time_utc=ts_utc,
                            closed_open_position_lots=closed_lots,
                            from_close_price=liq_px,
                            to_open_price=None,
                            basis_gap_ticks=None,
                        )
                    )

            # 2. Execute pending causal signal from bar `t-1` at bar `t` OPEN
            if pending_signal is not None and open_pos is None:
                routed_id = pending_signal.routed_instrument_id
                routed_spec = self.catalog[routed_id]
                exec_lookup = bar_map_by_inst_ts.get(routed_id, {}).get(ts_utc)
                if exec_lookup is None and pending_signal.target_instrument_id in bar_map_by_inst_ts:
                    # Synchronized underlying Silver fallback if Nano shares primary price series
                    exec_lookup = bar_map_by_inst_ts[pending_signal.target_instrument_id].get(ts_utc)

                if exec_lookup is not None:
                    exec_bar = exec_lookup[1].bar
                    req_margin = routed_spec.effective_initial_margin_vnd * Decimal(
                        str(pending_signal.recommended_qty_lots)
                    )
                    entry_fee = routed_spec.fee_per_lot_vnd * Decimal(
                        str(pending_signal.recommended_qty_lots)
                    )
                    if (cash_vnd - entry_fee) >= req_margin:
                        entry_px = self._apply_execution_friction(
                            exec_bar.open, pending_signal.action, routed_spec, is_entry=True
                        )
                        sl_delta = routed_spec.ticks_to_price_delta(pending_signal.stop_loss_ticks)
                        tp_delta = routed_spec.ticks_to_price_delta(pending_signal.take_profit_ticks)
                        sl_px = (
                            routed_spec.round_to_tick(entry_px - sl_delta)
                            if pending_signal.action == "BUY"
                            else routed_spec.round_to_tick(entry_px + sl_delta)
                        )
                        tp_px = (
                            routed_spec.round_to_tick(entry_px + tp_delta)
                            if pending_signal.action == "BUY"
                            else routed_spec.round_to_tick(entry_px - tp_delta)
                        )
                        cash_vnd -= entry_fee
                        total_fees_vnd += entry_fee
                        turnover_lots += pending_signal.recommended_qty_lots
                        open_pos = _OpenFuturesPosition(
                            instrument_id=routed_id,
                            side=pending_signal.action,
                            qty_lots=pending_signal.recommended_qty_lots,
                            entry_time_utc=exec_bar.start_time_utc,
                            entry_price=entry_px,
                            stop_loss_price=sl_px,
                            take_profit_price=tp_px,
                            entry_fee_vnd=entry_fee,
                            capital_tier=pending_signal.capital_tier,
                            downshifted=pending_signal.downshifted,
                        )
                pending_signal = None

            # 3. Evaluate SL / TP / Daily Session Break on open position during bar `t`
            unrealized_vnd = Decimal("0")
            margin_used_vnd = Decimal("0")
            if open_pos is not None:
                pos_spec = self.catalog[open_pos.instrument_id]
                pos_lookup = bar_map_by_inst_ts.get(open_pos.instrument_id, {}).get(ts_utc)
                if pos_lookup is None and current_front_spec is not None:
                    pos_lookup = bar_map_by_inst_ts.get(
                        current_front_spec.instrument_id, {}
                    ).get(ts_utc)

                if pos_lookup is not None:
                    pos_bar = pos_lookup[1].bar
                    # Conservative intrabar ordering: check Stop-Loss before Take-Profit if both touched
                    if open_pos.side == "BUY":
                        if pos_bar.low <= open_pos.stop_loss_price:
                            _close_open_position(
                                open_pos,
                                open_pos.stop_loss_price,
                                pos_bar.end_time_utc,
                                "STOP_LOSS",
                            )
                        elif pos_bar.high >= open_pos.take_profit_price:
                            _close_open_position(
                                open_pos,
                                open_pos.take_profit_price,
                                pos_bar.end_time_utc,
                                "TAKE_PROFIT",
                            )
                    else:
                        if pos_bar.high >= open_pos.stop_loss_price:
                            _close_open_position(
                                open_pos,
                                open_pos.stop_loss_price,
                                pos_bar.end_time_utc,
                                "STOP_LOSS",
                            )
                        elif pos_bar.low <= open_pos.take_profit_price:
                            _close_open_position(
                                open_pos,
                                open_pos.take_profit_price,
                                pos_bar.end_time_utc,
                                "TAKE_PROFIT",
                            )

                    if (
                        open_pos is not None
                        and self.assumptions.close_before_daily_maintenance
                        and not self.session_calendar.is_session_open(pos_spec, pos_bar.end_time_utc)
                    ):
                        _close_open_position(
                            open_pos,
                            pos_bar.close,
                            pos_bar.end_time_utc,
                            "DAILY_SESSION_CLOSE",
                        )

                    if open_pos is not None:
                        px_diff = (
                            (pos_bar.close - open_pos.entry_price)
                            if open_pos.side == "BUY"
                            else (open_pos.entry_price - pos_bar.close)
                        )
                        unrealized_vnd = (
                            (px_diff / pos_spec.tick_size)
                            * pos_spec.tick_value_vnd(self.assumptions.fx_rate_usd_vnd)
                            * Decimal(str(open_pos.qty_lots))
                        )
                        margin_used_vnd = pos_spec.effective_initial_margin_vnd * Decimal(
                            str(open_pos.qty_lots)
                        )

            bar_equity = cash_vnd + unrealized_vnd
            equity_curve.append(bar_equity)
            if bar_equity > Decimal("0"):
                exposure_ratios.append(margin_used_vnd / bar_equity)
            else:
                exposure_ratios.append(Decimal("0"))

            # 4. Generate signal on close of bar `t` for causal execution at bar `t+1`
            if open_pos is None and current_front_spec is not None:
                front_lookup = bar_map_by_inst_ts.get(
                    current_front_spec.instrument_id, {}
                ).get(ts_utc)
                if front_lookup is not None:
                    f_idx, _ = front_lookup
                    front_features = features_by_inst[current_front_spec.instrument_id]
                    sig = self.strategy.evaluate_at_index(
                        features=front_features,
                        index=f_idx,
                        target_spec=current_front_spec,
                        catalog=self.catalog,
                        account_id=self.assumptions.account_id,
                        account_equity_vnd=bar_equity,
                        fx_rate_usd_vnd=self.assumptions.fx_rate_usd_vnd,
                        advisory_mandate=advisory_mandate,
                    )
                    if sig.action in ("BUY", "SELL"):
                        pending_signal = sig

        # Close any remaining open position at end of backtest window for clean terminal accounting
        if open_pos is not None and timeline:
            last_ts = timeline[-1]
            pos_lookup = bar_map_by_inst_ts.get(open_pos.instrument_id, {}).get(last_ts)
            if pos_lookup is None and current_front_spec is not None:
                pos_lookup = bar_map_by_inst_ts.get(
                    current_front_spec.instrument_id, {}
                ).get(last_ts)
            last_px = pos_lookup[1].bar.close if pos_lookup is not None else open_pos.entry_price
            _close_open_position(
                open_pos,
                exit_raw_price=last_px,
                exit_time_utc=last_ts,
                exit_reason="END_OF_BACKTEST_WINDOW",
            )
            equity_curve[-1] = cash_vnd

        return self._compile_report(
            dataset_version=dataset_version,
            final_cash_vnd=cash_vnd,
            total_fees_vnd=total_fees_vnd,
            turnover_lots=turnover_lots,
            missing_bars_count=missing_bars_count,
            trades=trades,
            rollover_events=rollover_events,
            equity_curve=equity_curve,
            exposure_ratios=exposure_ratios,
        )

    def _compile_report(
        self,
        *,
        dataset_version: str,
        final_cash_vnd: Decimal,
        total_fees_vnd: Decimal,
        turnover_lots: int,
        missing_bars_count: int,
        trades: List[BacktestTradeRecord],
        rollover_events: List[RolloverEventRecord],
        equity_curve: List[Decimal],
        exposure_ratios: List[Decimal],
    ) -> BacktestReport:
        init_eq = self.assumptions.initial_equity_vnd
        net_pnl = final_cash_vnd - init_eq
        n_trades = len(trades)

        if n_trades > 0:
            wins = [t for t in trades if t.net_pnl_vnd > Decimal("0")]
            losses = [t for t in trades if t.net_pnl_vnd < Decimal("0")]
            win_rate = (Decimal(str(len(wins))) / Decimal(str(n_trades))) * Decimal("100")
            gross_win = sum((t.net_pnl_vnd for t in wins), Decimal("0"))
            gross_loss = abs(sum((t.net_pnl_vnd for t in losses), Decimal("0")))
            if gross_loss > Decimal("0"):
                pf = gross_win / gross_loss
            elif gross_win > Decimal("0"):
                pf = Decimal("99.0000")
            else:
                pf = Decimal("0")
            expectancy = sum((t.net_pnl_vnd for t in trades), Decimal("0")) / Decimal(str(n_trades))
        else:
            win_rate = Decimal("0")
            pf = Decimal("0")
            expectancy = Decimal("0")

        # Peak-to-trough max drawdown %
        peak = equity_curve[0]
        max_dd = Decimal("0")
        returns: List[Decimal] = []
        for idx, eq in enumerate(equity_curve):
            if eq > peak:
                peak = eq
            if peak > Decimal("0"):
                dd = ((peak - eq) / peak) * Decimal("100")
                if dd > max_dd:
                    max_dd = dd
            if idx > 0 and equity_curve[idx - 1] > Decimal("0"):
                returns.append((eq - equity_curve[idx - 1]) / equity_curve[idx - 1])

        if len(returns) >= 2:
            n_r = Decimal(str(len(returns)))
            mean_r = sum(returns, Decimal("0")) / n_r
            var_r = sum(((r - mean_r) * (r - mean_r) for r in returns), Decimal("0")) / n_r
            std_r = _dec_sqrt(var_r)
            downside_sq = [r * r for r in returns if r < Decimal("0")]
            downside_std = (
                _dec_sqrt(sum(downside_sq, Decimal("0")) / n_r) if downside_sq else Decimal("0")
            )
            ann_factor = _dec_sqrt(Decimal("252"))
            sharpe = ((mean_r / std_r) * ann_factor) if std_r > Decimal("0") else Decimal("0")
            sortino = (
                ((mean_r / downside_std) * ann_factor)
                if downside_std > Decimal("0")
                else (sharpe if mean_r > Decimal("0") else Decimal("0"))
            )
        else:
            sharpe = Decimal("0")
            sortino = Decimal("0")

        avg_exp_pct = (
            (sum(exposure_ratios, Decimal("0")) / Decimal(str(len(exposure_ratios))))
            * Decimal("100")
            if exposure_ratios
            else Decimal("0")
        )

        q4 = Decimal("0.0001")
        q2 = Decimal("0.01")
        return BacktestReport(
            dataset_version=dataset_version,
            strategy_version=f"{self.strategy.config.strategy_id}:{self.strategy.config.strategy_version}",
            code_version=self.code_version,
            assumptions=self.assumptions.to_dict(),
            initial_equity_vnd=init_eq,
            final_equity_vnd=final_cash_vnd.quantize(q2, rounding=ROUND_HALF_UP),
            net_pnl_vnd=net_pnl.quantize(q2, rounding=ROUND_HALF_UP),
            total_fees_vnd=total_fees_vnd.quantize(q2, rounding=ROUND_HALF_UP),
            total_trades=n_trades,
            win_rate_pct=win_rate.quantize(q2, rounding=ROUND_HALF_UP),
            max_drawdown_pct=max_dd.quantize(q4, rounding=ROUND_HALF_UP),
            profit_factor=pf.quantize(q4, rounding=ROUND_HALF_UP),
            expectancy_vnd=expectancy.quantize(q2, rounding=ROUND_HALF_UP),
            sharpe_ratio=sharpe.quantize(q4, rounding=ROUND_HALF_UP),
            sortino_ratio=sortino.quantize(q4, rounding=ROUND_HALF_UP),
            avg_exposure_pct=avg_exp_pct.quantize(q4, rounding=ROUND_HALF_UP),
            turnover_lots=turnover_lots,
            missing_bars_count=missing_bars_count,
            rollover_events_count=len(rollover_events),
            trades=tuple(trades),
            rollover_events=tuple(rollover_events),
            equity_curve_vnd=tuple(equity_curve),
        )
