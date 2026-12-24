from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
import unittest

from commodity_quant.ai import (
    AiGovernanceViolationError,
    GovernedAiModelRegistry,
    MarketRegime,
    RegimeModelWeights,
    SilverMarketRegimeClassifier,
    derive_ground_truth_regime_label,
)
from commodity_quant.backtesting import (
    BacktestAssumptions,
    LookAheadBiasError,
    SilverFuturesBacktester,
    run_walk_forward_evaluation,
    split_chronological_bars,
)
from commodity_quant.features import compute_silver_feature_pipeline
from commodity_quant.market_data import (
    InstrumentProductGroup,
    NormalizedBar,
    VersionedInstrumentSpec,
    build_mxv_paper_catalog_v1,
)
from commodity_quant.strategies import (
    SilverStrategyConfig,
    SilverTrendPullbackBreakoutStrategy,
)


def _generate_silver_bars(
    instrument_id: str,
    start_utc: datetime,
    count: int,
    *,
    start_price: Decimal = Decimal("30.000"),
    shock_at_index: int | None = None,
) -> list[NormalizedBar]:
    bars: list[NormalizedBar] = []
    px = start_price
    cur_ts = start_utc

    for i in range(count):
        # Advance across weekday COMEX NY morning / London overlap (13:00-18:00 UTC) so session is OPEN
        if cur_ts.hour >= 19:
            cur_ts = (cur_ts + timedelta(days=1)).replace(hour=13, minute=0)
        while cur_ts.weekday() >= 5:
            cur_ts = (cur_ts + timedelta(days=1)).replace(hour=13, minute=0)

        # Deterministic wave + strong breakout uptrend after bar 25
        if i < 24:
            step = Decimal("0.005") if (i % 2 == 0) else Decimal("-0.005")
        elif i < 65:
            step = Decimal("0.030") if (i % 5 != 3) else Decimal("-0.015")
        else:
            step = Decimal("-0.025") if (i % 4 != 2) else Decimal("0.010")

        open_px = px
        close_px = px + step
        if shock_at_index is not None and i == shock_at_index:
            high_px = max(open_px, close_px) + Decimal("0.450")
            low_px = min(open_px, close_px) - Decimal("0.450")
        else:
            high_px = max(open_px, close_px) + Decimal("0.015")
            low_px = min(open_px, close_px) - Decimal("0.010")

        end_ts = cur_ts + timedelta(minutes=15)
        bars.append(
            NormalizedBar(
                instrument_id=instrument_id,
                open=open_px,
                high=high_px,
                low=low_px,
                close=close_px,
                volume=Decimal(str(100 + (i % 15) * 10)),
                start_time_utc=cur_ts,
                end_time_utc=end_ts,
                source="TEST_SYNTH_FEED",
                timeframe="M15",
            )
        )
        px = close_px
        cur_ts = end_ts
    return bars


class Test06SilverStrategyBacktestAndAi(unittest.TestCase):
    def test_silver_tick_indicators_and_baseline_strategy(self) -> None:
        catalog = build_mxv_paper_catalog_v1(Decimal("25850"))
        nano_spec = catalog["SI5COH27"]
        bars = _generate_silver_bars(
            "SI5COH27",
            datetime(2027, 1, 11, 13, 30, tzinfo=timezone.utc),
            count=60,
            shock_at_index=45,
        )
        features = compute_silver_feature_pipeline(bars, nano_spec)
        self.assertEqual(len(features), 60)

        # Verify tick-based ATR & shock detection at index 45
        self.assertTrue(features[45].is_macro_whipsaw_shock)
        self.assertGreater(features[35].atr_14_ticks, Decimal("1"))
        self.assertIn(
            features[35].session_liquidity_tag,
            {"LONDON_COMEX_OVERLAP", "COMEX_NY_CORE", "LONDON_OPEN"},
        )

        strat = SilverTrendPullbackBreakoutStrategy(
            config=SilverStrategyConfig(adx_trend_threshold=Decimal("12"))
        )

        # Whip-saw macro shock bar MUST suppress trade entry
        shock_sig = strat.evaluate_at_index(
            features=features,
            index=45,
            target_spec=nano_spec,
            catalog=catalog,
            account_id="ACCT-STRAT-1",
            account_equity_vnd=Decimal("150000000"),
        )
        self.assertEqual(shock_sig.action, "HOLD")
        self.assertEqual(shock_sig.reason, "MACRO_WHIPSAW_SHOCK_SUPPRESSED")

        # Confirm strategy generates tick-aligned BUY signals on SI5COH27 & down-shifts SILH27 in Tier 2
        actionable_signals = [
            strat.evaluate_at_index(
                features=features,
                index=idx,
                target_spec=nano_spec,
                catalog=catalog,
                account_id="ACCT-T1",
                account_equity_vnd=Decimal("150000000"),
            )
            for idx in range(25, 44)
        ]
        buys = [s for s in actionable_signals if s.action == "BUY"]
        self.assertGreater(len(buys), 0)
        first_buy = buys[0]
        self.assertTrue(nano_spec.is_tick_aligned(first_buy.entry_reference_price))
        self.assertTrue(nano_spec.is_tick_aligned(first_buy.stop_loss_price))
        self.assertTrue(nano_spec.is_tick_aligned(first_buy.take_profit_price))
        self.assertGreaterEqual(first_buy.recommended_qty_lots, 1)

        # Evaluate same Silver feature stream targeting SILH27 on a 260M VND Tier-2 account -> auto down-shifts to SI5COH27!
        sil_signals = [
            strat.evaluate_at_index(
                features=features,
                index=idx,
                target_spec=catalog["SILH27"],
                catalog=catalog,
                account_id="ACCT-T2",
                account_equity_vnd=Decimal("260000000"),
            )
            for idx in range(25, 44)
        ]
        sil_buys = [s for s in sil_signals if s.action == "BUY"]
        self.assertGreater(len(sil_buys), 0)
        self.assertTrue(sil_buys[0].downshifted)
        self.assertEqual(sil_buys[0].routed_instrument_id, "SI5COH27")

    def test_reproducible_futures_backtester_with_fnd_rollover_and_walk_forward(self) -> None:
        base_cat = build_mxv_paper_catalog_v1(Decimal("25850"))
        # Add next lead contract SILK27 & SI5COK27 so backtest rolls front-month cleanly before FND!
        si5co_h27 = VersionedInstrumentSpec(
            instrument_id="SI5COH27",
            canonical_symbol="SI5CO",
            contract_month_code="SI5COH27",
            exchange_code="ACM",
            product_group=InstrumentProductGroup.SILVER_NANO,
            settlement_type="CASH",
            contract_size=Decimal("100"),
            tick_size=Decimal("0.005"),
            tick_value_usd=Decimal("0.50"),
            initial_margin_exchange_usd=Decimal("350"),
            effective_initial_margin_vnd=Decimal("10857000"),
            maintenance_margin_vnd=Decimal("9228450"),
            fee_per_lot_vnd=Decimal("95000"),
            mandatory_close_at_utc=datetime(2027, 2, 24, 15, 0, tzinfo=timezone.utc),
            last_trading_date=date(2027, 2, 24),
        )
        si5co_k27 = VersionedInstrumentSpec(
            instrument_id="SI5COK27",
            canonical_symbol="SI5CO",
            contract_month_code="SI5COK27",
            exchange_code="ACM",
            product_group=InstrumentProductGroup.SILVER_NANO,
            settlement_type="CASH",
            contract_size=Decimal("100"),
            tick_size=Decimal("0.005"),
            tick_value_usd=Decimal("0.50"),
            initial_margin_exchange_usd=Decimal("350"),
            effective_initial_margin_vnd=Decimal("10857000"),
            maintenance_margin_vnd=Decimal("9228450"),
            fee_per_lot_vnd=Decimal("95000"),
            mandatory_close_at_utc=datetime(2027, 4, 28, 15, 0, tzinfo=timezone.utc),
            last_trading_date=date(2027, 4, 28),
        )
        roll_catalog = dict(base_cat, SI5COH27=si5co_h27, SI5COK27=si5co_k27)

        # Generate bars crossing Feb 22, 2027 15:00 UTC (48h Pre-FND rollover threshold of SI5COH27!)
        bars_h27 = _generate_silver_bars(
            "SI5COH27",
            datetime(2027, 2, 18, 13, 0, tzinfo=timezone.utc),
            count=95,
        )
        bars_k27 = _generate_silver_bars(
            "SI5COK27",
            datetime(2027, 2, 18, 13, 0, tzinfo=timezone.utc),
            count=95,
            start_price=Decimal("30.050"),
        )

        strat = SilverTrendPullbackBreakoutStrategy(
            config=SilverStrategyConfig(adx_trend_threshold=Decimal("10"))
        )
        assumptions = BacktestAssumptions(
            initial_equity_vnd=Decimal("180000000"),
            spread_ticks=1,
            slippage_ticks_per_side=1,
            rollover_buffer_hours=48,
        )
        bt = SilverFuturesBacktester(
            catalog=roll_catalog,
            strategy=strat,
            assumptions=assumptions,
        )
        rep1 = bt.run(
            {"SI5COH27": bars_h27, "SI5COK27": bars_k27},
            primary_canonical_symbol="SI5CO",
            dataset_version="silver_roll_test_v1",
        )
        rep2 = bt.run(
            {"SI5COH27": bars_h27, "SI5COK27": bars_k27},
            primary_canonical_symbol="SI5CO",
            dataset_version="silver_roll_test_v1",
        )

        # 100% deterministic reproducibility
        self.assertEqual(rep1, rep2)
        self.assertGreaterEqual(rep1.rollover_events_count, 1)
        self.assertEqual(rep1.rollover_events[0].from_instrument_id, "SI5COH27")
        self.assertEqual(rep1.rollover_events[0].to_instrument_id, "SI5COK27")
        self.assertGreater(rep1.total_trades, 0)
        self.assertGreater(rep1.total_fees_vnd, Decimal("0"))

        #Also verify Tier-2 SIL backtest dynamically down-shifting onto SI5CO
        bt_sil = SilverFuturesBacktester(
            catalog=roll_catalog,
            strategy=strat,
            assumptions=BacktestAssumptions(initial_equity_vnd=Decimal("260000000")),
        )
        bars_sil = _generate_silver_bars(
            "SILH27",
            datetime(2027, 1, 11, 13, 0, tzinfo=timezone.utc),
            count=70,
        )
        bars_nano_sync = _generate_silver_bars(
            "SI5COK27",
            datetime(2027, 1, 11, 13, 0, tzinfo=timezone.utc),
            count=70,
        )
        rep_sil = bt_sil.run(
            {"SILH27": bars_sil, "SI5COK27": bars_nano_sync},
            primary_canonical_symbol="SIL",
        )
        self.assertGreater(rep_sil.total_trades, 0)
        self.assertTrue(all(t.downshifted for t in rep_sil.trades))

        # Chronological split & Walk-Forward evaluation (no look-ahead)
        split = split_chronological_bars(bars_k27)
        self.assertLessEqual(split.train_bars[-1].end_time_utc, split.validation_bars[0].start_time_utc)
        self.assertLessEqual(split.validation_bars[-1].end_time_utc, split.test_bars[0].start_time_utc)

        # Unsorted bars MUST raise LookAheadBiasError
        corrupted = [bars_k27[1], bars_k27[0], *bars_k27[2:15]]
        with self.assertRaises(LookAheadBiasError):
            split_chronological_bars(corrupted)

        wf_rep = run_walk_forward_evaluation(
            bars=bars_k27,
            instrument_id="SI5COK27",
            catalog=roll_catalog,
            assumptions=assumptions,
            num_folds=2,
        )
        self.assertTrue(wf_rep.no_lookahead_verified)
        self.assertEqual(len(wf_rep.folds), 2)

    def test_ai_regime_classifier_calibration_and_strict_governance_rollback(self) -> None:
        catalog = build_mxv_paper_catalog_v1()
        # Generate two comparable multi-regime cycles (train cycle + OOS eval cycle) plus a shock bar
        cycle_a = _generate_silver_bars(
            "SI5COH27",
            datetime(2027, 1, 11, 13, 0, tzinfo=timezone.utc),
            count=75,
            shock_at_index=40,
        )
        cycle_b = _generate_silver_bars(
            "SI5COH27",
            cycle_a[-1].end_time_utc + timedelta(minutes=15),
            count=75,
            start_price=cycle_a[-1].close,
            shock_at_index=40,
        )
        features_train = compute_silver_feature_pipeline(cycle_a, catalog["SI5COH27"])
        features_eval = compute_silver_feature_pipeline(cycle_b, catalog["SI5COH27"])
        train_labels = [
            derive_ground_truth_regime_label(features_train, i)
            for i in range(len(features_train))
        ]
        eval_labels = [
            derive_ground_truth_regime_label(features_eval, i)
            for i in range(len(features_eval))
        ]

        cls_v1 = SilverMarketRegimeClassifier(
            RegimeModelWeights(model_version="1.0.0", temperature=Decimal("1.00"))
        ).fit_temperature_calibration(features_train, train_labels)

        pred = cls_v1.predict(features_eval[40])
        self.assertEqual(pred.regime, MarketRegime.HIGH_VOLATILITY_SHOCK)
        self.assertEqual(sum(pred.probabilities.values(), Decimal("0")), Decimal("1.0000"))
        self.assertTrue(pred.is_read_only_advisory)
        self.assertFalse(pred.can_bypass_risk_engine)

        registry = GovernedAiModelRegistry()
        self.assertFalse(registry.can_bypass_risk_engine)
        self.assertFalse(registry.can_auto_deploy_live)

        # Attempting to unlock governance invariants MUST raise AiGovernanceViolationError
        with self.assertRaises(AiGovernanceViolationError):
            registry.can_bypass_risk_engine = True  # type: ignore[misc]
        with self.assertRaises(AiGovernanceViolationError):
            registry.can_auto_deploy_live = True  # type: ignore[misc]

        rep_v1 = registry.evaluate_candidate_model(
            candidate=cls_v1,
            baseline_train_rows=features_train,
            eval_rows=features_eval,
            eval_labels=eval_labels,
            dataset_version="silver_ai_ds_v1",
        )
        self.assertTrue(rep_v1.passed_quality_gates)

        # Auto-deploy without human approval MUST fail
        with self.assertRaises(AiGovernanceViolationError):
            registry.approve_and_activate_advisory_model(
                model=cls_v1,
                report=rep_v1,
                human_approver_id="admin_quant_01",
                auto_deploy_requested=True,
            )

        # Human-approved v1.0.0 and v1.1.0 activation + deterministic rollback to v1.0.0
        registry.approve_and_activate_advisory_model(
            model=cls_v1,
            report=rep_v1,
            human_approver_id="admin_quant_01",
        )
        self.assertEqual(registry.active_version, cls_v1.weights.model_version)

        cls_v2 = SilverMarketRegimeClassifier(
            RegimeModelWeights(model_version="1.1.0", temperature=Decimal("0.85"))
        )
        rep_v2 = registry.evaluate_candidate_model(
            candidate=cls_v2,
            baseline_train_rows=features_train,
            eval_rows=features_eval,
            eval_labels=eval_labels,
            dataset_version="silver_ai_ds_v1",
        )
        registry.approve_and_activate_advisory_model(
            model=cls_v2,
            report=rep_v2,
            human_approver_id="admin_quant_01",
        )
        self.assertEqual(registry.active_version, "1.1.0")

        rolled_back = registry.rollback_to_approved_version()
        self.assertEqual(rolled_back, "1.0.0")
        self.assertEqual(registry.active_version, "1.0.0")

        # Tampered artifact SHA-256 against ModelEvaluationReport MUST fail governance approval
        tampered_cls = SilverMarketRegimeClassifier(
            RegimeModelWeights(model_version="9.9.9", temperature=Decimal("1.40"))
        )
        with self.assertRaises(AiGovernanceViolationError):
            registry.approve_and_activate_advisory_model(
                model=tampered_cls,
                report=rep_v2,
                human_approver_id="admin_quant_01",
            )


if __name__ == "__main__":
    unittest.main()
