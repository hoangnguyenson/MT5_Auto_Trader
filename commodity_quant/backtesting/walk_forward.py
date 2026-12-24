from __future__ import annotations

from dataclasses import dataclass, replace
from decimal import Decimal
from typing import Dict, List, Sequence, Tuple

from ..market_data.models import NormalizedBar, VersionedInstrumentSpec, ensure_decimal
from ..strategies.silver_baseline import (
    SilverStrategyConfig,
    SilverTrendPullbackBreakoutStrategy,
)
from .futures_backtester import (
    BacktestAssumptions,
    BacktestReport,
    SilverFuturesBacktester,
)


class LookAheadBiasError(ValueError):
    """Raised when chronological train/validation/test partitioning detects temporal overlap."""


@dataclass(frozen=True)
class ChronologicalSplit:
    train_bars: Tuple[NormalizedBar, ...]
    validation_bars: Tuple[NormalizedBar, ...]
    test_bars: Tuple[NormalizedBar, ...]


def split_chronological_bars(
    bars: Sequence[NormalizedBar],
    *,
    train_ratio: Decimal = Decimal("0.60"),
    validation_ratio: Decimal = Decimal("0.20"),
) -> ChronologicalSplit:
    """
    Partitions chronologically ordered `NormalizedBar`s into strictly non-overlapping
    `train`, `validation`, and `test` splits (`train_end <= val_start` and `val_end <= test_start`).
    """
    tr_r = ensure_decimal(train_ratio, "train_ratio")
    val_r = ensure_decimal(validation_ratio, "validation_ratio")
    if tr_r <= Decimal("0") or val_r <= Decimal("0") or (tr_r + val_r) >= Decimal("1"):
        raise ValueError("train_ratio and validation_ratio must be > 0 and sum to < 1.0.")
    if len(bars) < 9:
        raise ValueError("At least 9 bars are required for train/validation/test split.")

    for idx in range(1, len(bars)):
        if bars[idx].start_time_utc < bars[idx - 1].end_time_utc:
            raise LookAheadBiasError(
                f"Temporal overlap / unsorted bars detected between index {idx - 1} and {idx}."
            )

    n = len(bars)
    i_train_end = max(1, int(Decimal(str(n)) * tr_r))
    i_val_end = max(i_train_end + 1, int(Decimal(str(n)) * (tr_r + val_r)))
    if i_val_end >= n:
        i_val_end = n - 1

    train = tuple(bars[:i_train_end])
    val = tuple(bars[i_train_end:i_val_end])
    test = tuple(bars[i_val_end:])

    if train[-1].end_time_utc > val[0].start_time_utc:
        raise LookAheadBiasError("Train split leaks into validation split!")
    if val[-1].end_time_utc > test[0].start_time_utc:
        raise LookAheadBiasError("Validation split leaks into out-of-sample test split!")

    return ChronologicalSplit(train_bars=train, validation_bars=val, test_bars=test)


@dataclass(frozen=True)
class WalkForwardFoldResult:
    fold_index: int
    selected_adx_threshold: Decimal
    in_sample_net_pnl_vnd: Decimal
    out_of_sample_report: BacktestReport


@dataclass(frozen=True)
class WalkForwardEvaluationReport:
    dataset_version: str
    folds: Tuple[WalkForwardFoldResult, ...]
    aggregate_oos_net_pnl_vnd: Decimal
    aggregate_oos_trades: int
    no_lookahead_verified: bool


def run_walk_forward_evaluation(
    *,
    bars: Sequence[NormalizedBar],
    instrument_id: str,
    catalog: Dict[str, VersionedInstrumentSpec],
    assumptions: BacktestAssumptions,
    num_folds: int = 2,
    candidate_adx_thresholds: Tuple[Decimal, ...] = (Decimal("16"), Decimal("20"), Decimal("24")),
    base_strategy_config: SilverStrategyConfig = SilverStrategyConfig(),
    dataset_version: str = "mxv_silver_wf_v1",
) -> WalkForwardEvaluationReport:
    """
    Runs chronological Walk-Forward Evaluation without look-ahead bias:
    Each fold calibrates `adx_trend_threshold` strictly on `in_sample` bars (`train + validation`)
    and evaluates frozen parameters on the subsequent untouched `out_of_sample` (`test`) window.
    """
    if num_folds < 1:
        raise ValueError("num_folds must be >= 1.")
    for idx in range(1, len(bars)):
        if bars[idx].start_time_utc < bars[idx - 1].end_time_utc:
            raise LookAheadBiasError("Input bars contain unsorted or overlapping timestamps.")

    spec = catalog[instrument_id]
    n = len(bars)
    fold_results: List[WalkForwardFoldResult] = []

    # Expanding / rolling chronological windows
    oos_chunk = max(25, n // (num_folds + 2))
    for fold_idx in range(num_folds):
        oos_end = n - ((num_folds - 1 - fold_idx) * oos_chunk)
        oos_start = max(30, oos_end - oos_chunk)
        in_sample_bars = tuple(bars[:oos_start])
        oos_bars = tuple(bars[oos_start:oos_end])

        if not in_sample_bars or not oos_bars:
            continue
        if in_sample_bars[-1].end_time_utc > oos_bars[0].start_time_utc:
            raise LookAheadBiasError("Walk-forward in-sample window overlaps OOS window!")

        best_adx = candidate_adx_thresholds[0]
        best_in_sample_pnl = Decimal("-999999999999")

        for cand_adx in candidate_adx_thresholds:
            cfg = replace(base_strategy_config, adx_trend_threshold=cand_adx)
            strat = SilverTrendPullbackBreakoutStrategy(config=cfg)
            bt = SilverFuturesBacktester(
                catalog=catalog,
                strategy=strat,
                assumptions=assumptions,
            )
            in_rep = bt.run(
                {instrument_id: in_sample_bars},
                primary_canonical_symbol=spec.canonical_symbol,
                dataset_version=f"{dataset_version}_fold{fold_idx + 1}_insample",
            )
            if in_rep.net_pnl_vnd > best_in_sample_pnl:
                best_in_sample_pnl = in_rep.net_pnl_vnd
                best_adx = cand_adx

        frozen_cfg = replace(base_strategy_config, adx_trend_threshold=best_adx)
        frozen_strat = SilverTrendPullbackBreakoutStrategy(config=frozen_cfg)
        oos_bt = SilverFuturesBacktester(
            catalog=catalog,
            strategy=frozen_strat,
            assumptions=assumptions,
        )
        oos_rep = oos_bt.run(
            {instrument_id: oos_bars},
            primary_canonical_symbol=spec.canonical_symbol,
            dataset_version=f"{dataset_version}_fold{fold_idx + 1}_oos",
        )

        fold_results.append(
            WalkForwardFoldResult(
                fold_index=fold_idx + 1,
                selected_adx_threshold=best_adx,
                in_sample_net_pnl_vnd=best_in_sample_pnl,
                out_of_sample_report=oos_rep,
            )
        )

    agg_pnl = sum((f.out_of_sample_report.net_pnl_vnd for f in fold_results), Decimal("0"))
    agg_trades = sum(f.out_of_sample_report.total_trades for f in fold_results)
    return WalkForwardEvaluationReport(
        dataset_version=dataset_version,
        folds=tuple(fold_results),
        aggregate_oos_net_pnl_vnd=agg_pnl,
        aggregate_oos_trades=agg_trades,
        no_lookahead_verified=True,
    )
