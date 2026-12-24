from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import datetime, timezone
from decimal import Decimal
from typing import Dict, List, Optional, Sequence

from commodity_quant.market_data.models import (
    NormalizedQuote,
    QuoteQualityStatus,
    VersionedInstrumentSpec,
    ensure_decimal,
    ensure_utc,
)
from commodity_quant.market_data.session_calendar import (
    SessionCalendar,
    build_mxv_session_calendar_v1,
    hours_until_mandatory_close,
)

from ..connectors.base.normalized_models import (
    BrokerAccountSnapshot,
    BrokerOrderSnapshot,
    BrokerPositionSnapshot,
    OrderRequest,
    OrderType,
)
from ..security.lease_verifier import CommodityLeaseAndPolicyVerifier
from ..sync.local_journal import CommodityLocalJournal
from .capital_tier_router import (
    AdvisoryMandate,
    CapitalTier,
    CapitalTierPolicyConfig,
    CapitalTierRouter,
    SilverRoutingDecision,
)


@dataclass(frozen=True)
class RiskLimitsConfig:
    """
    Versioned pre-trade risk thresholds matching Spec Section 9.2–9.3.
    All monetary/percentage thresholds are exact Decimals.
    """

    config_version: int = 1
    max_order_qty_lots: int = 5
    max_position_lots_per_instrument: int = 5
    max_simultaneous_positions: int = 3
    max_concurrent_working_orders: int = 5
    daily_loss_limit_pct: Decimal = Decimal("0.02")
    max_drawdown_pct: Decimal = Decimal("0.05")
    max_exposure_per_instrument_pct: Decimal = Decimal("0.30")
    risk_per_trade_pct: Decimal = Decimal("0.005")
    max_total_margin_utilization_pct: Decimal = Decimal("0.70")
    max_price_deviation_ticks: int = 40
    max_quote_age_ms: int = 5000
    pre_fnd_cutoff_hours: Decimal = Decimal("48")

    def __post_init__(self) -> None:
        for dec_f in (
            "daily_loss_limit_pct",
            "max_drawdown_pct",
            "max_exposure_per_instrument_pct",
            "risk_per_trade_pct",
            "max_total_margin_utilization_pct",
            "pre_fnd_cutoff_hours",
        ):
            object.__setattr__(self, dec_f, ensure_decimal(getattr(self, dec_f), dec_f))


@dataclass(frozen=True)
class PreTradeRiskDecision:
    allowed: bool
    reason_code: str
    message: str
    approved_order: Optional[OrderRequest] = None
    capital_tier: Optional[CapitalTier] = None
    downshifted: bool = False
    routing_decision: Optional[SilverRoutingDecision] = None


class CommodityRiskGuard:
    """
    Layer-2 Customer-Side Pre-Trade Safety Gate (Mandatory Final Execution Gate).

    Enforces ALL 9 mandatory pre-trade controls (Spec Section 9.2–9.3) + 3-Tier Silver
    Capital Routing & Dynamic Silver Nano Down-Shift before any order reaches `connector.place_order()`.
    """

    def __init__(
        self,
        *,
        journal: CommodityLocalJournal,
        lease_verifier: CommodityLeaseAndPolicyVerifier,
        tier_router: Optional[CapitalTierRouter] = None,
        risk_limits: Optional[RiskLimitsConfig] = None,
        session_calendar: Optional[SessionCalendar] = None,
    ):
        self.journal = journal
        self.lease_verifier = lease_verifier
        self.tier_router = tier_router or CapitalTierRouter()
        self.risk_limits = risk_limits or RiskLimitsConfig()
        self.session_calendar = session_calendar or build_mxv_session_calendar_v1()

        self.kill_switch_latched: bool = False
        self.trading_enabled: bool = True
        self.cloud_online: bool = True
        self._frozen_drift_instruments: Dict[str, str] = {}

    @property
    def frozen_drift_instruments(self) -> Dict[str, str]:
        return dict(self._frozen_drift_instruments)

    def latch_kill_switch(
        self, reason: str = "EMERGENCY_KILL_SWITCH", account_id: Optional[str] = None
    ) -> None:
        self.kill_switch_latched = True
        self.trading_enabled = False
        self.journal.enqueue_event(
            account_id=account_id,
            event_type="KILL_SWITCH_LATCHED",
            severity="CRITICAL",
            summary=f"Commodity Emergency Kill-Switch latched: {reason}",
        )

    def unlatch_kill_switch(self) -> None:
        self.kill_switch_latched = False

    def freeze_strategy_on_drift(
        self, instrument_id: str, reason: str, account_id: Optional[str] = None
    ) -> None:
        self._frozen_drift_instruments[instrument_id] = reason
        self.journal.enqueue_event(
            account_id=account_id,
            event_type="POSITION_DRIFT_FREEZE",
            severity="CRITICAL",
            summary=f"Strategy frozen on {instrument_id} due to position drift: {reason}",
        )

    def clear_drift_freeze(self, instrument_id: Optional[str] = None) -> None:
        if instrument_id is None:
            self._frozen_drift_instruments.clear()
        else:
            self._frozen_drift_instruments.pop(instrument_id, None)

    def evaluate_pre_trade(
        self,
        *,
        order: OrderRequest,
        catalog: Dict[str, VersionedInstrumentSpec],
        quotes: Dict[str, NormalizedQuote],
        account_snapshot: BrokerAccountSnapshot,
        open_positions: Sequence[BrokerPositionSnapshot],
        working_orders: Sequence[BrokerOrderSnapshot],
        daily_loss_pct: Decimal = Decimal("0"),
        current_drawdown_pct: Decimal = Decimal("0"),
        now_utc: Optional[datetime] = None,
    ) -> PreTradeRiskDecision:
        eval_now = ensure_utc(now_utc, "now_utc") if now_utc else datetime.now(timezone.utc)
        dec_daily_loss = ensure_decimal(daily_loss_pct, "daily_loss_pct")
        dec_dd = ensure_decimal(current_drawdown_pct, "current_drawdown_pct")

        # Risk-reducing / emergency close orders bypass entry blocks so open risk can always be closed!
        if order.is_risk_reducing:
            if isinstance(order.qty_lots, bool) or not isinstance(order.qty_lots, int) or order.qty_lots < 1:
                return PreTradeRiskDecision(
                    False,
                    "NON_INTEGER_OR_INVALID_LOT_QTY",
                    "Risk-reducing order quantity must be a positive integer.",
                )
            return PreTradeRiskDecision(
                True,
                "RISK_REDUCING_CLOSE_APPROVED",
                "Risk-reducing position close approved.",
                approved_order=order,
            )

        # 1. Kill-Switch & trading enable & position-drift freeze check
        if self.kill_switch_latched:
            return PreTradeRiskDecision(
                False,
                "KILL_SWITCH_LATCHED",
                "Emergency Kill-Switch is latched; all new trade entries are blocked.",
            )
        if not self.trading_enabled:
            return PreTradeRiskDecision(
                False,
                "TRADING_DISABLED",
                "Automated trading is currently disabled.",
            )
        if order.instrument_id in self._frozen_drift_instruments:
            return PreTradeRiskDecision(
                False,
                "POSITION_DRIFT_FROZEN",
                f"Instrument {order.instrument_id} is frozen due to broker position drift: "
                f"{self._frozen_drift_instruments[order.instrument_id]}",
            )

        # 2. Signed Lease & Signed Risk Policy validity + Live Trading Feature Flag gate
        lease_ok, lease_reason = self.lease_verifier.can_open_new_commodity_trades(
            account_id=order.account_id,
            account_mode=account_snapshot.account_mode,
            cloud_online=self.cloud_online,
            strategy_id=order.strategy_id,
            now_utc=eval_now,
        )
        if not lease_ok:
            return PreTradeRiskDecision(
                False,
                lease_reason,
                f"Signed lease/policy gate denied order: {lease_reason}",
            )

        cloud_policy = self.lease_verifier.get_current_policy(order.account_id)
        assert cloud_policy is not None

        # Merge tighter of local risk limits and signed cloud risk policy
        eff_limits = RiskLimitsConfig(
            config_version=cloud_policy.policy_version,
            max_order_qty_lots=min(self.risk_limits.max_order_qty_lots, cloud_policy.max_order_qty_lots),
            max_position_lots_per_instrument=min(
                self.risk_limits.max_position_lots_per_instrument,
                cloud_policy.max_position_lots_per_instrument,
            ),
            max_simultaneous_positions=min(
                self.risk_limits.max_simultaneous_positions,
                cloud_policy.max_simultaneous_positions,
            ),
            max_concurrent_working_orders=min(
                self.risk_limits.max_concurrent_working_orders,
                cloud_policy.max_concurrent_working_orders,
            ),
            daily_loss_limit_pct=min(
                self.risk_limits.daily_loss_limit_pct, cloud_policy.daily_loss_limit_pct
            ),
            max_drawdown_pct=min(
                self.risk_limits.max_drawdown_pct, cloud_policy.max_drawdown_pct
            ),
            max_exposure_per_instrument_pct=min(
                self.risk_limits.max_exposure_per_instrument_pct,
                cloud_policy.max_exposure_per_instrument_pct,
            ),
            risk_per_trade_pct=min(
                self.risk_limits.risk_per_trade_pct, cloud_policy.risk_per_trade_pct
            ),
            max_total_margin_utilization_pct=self.risk_limits.max_total_margin_utilization_pct,
            max_price_deviation_ticks=self.risk_limits.max_price_deviation_ticks,
            max_quote_age_ms=self.risk_limits.max_quote_age_ms,
            pre_fnd_cutoff_hours=max(
                self.risk_limits.pre_fnd_cutoff_hours, cloud_policy.pre_fnd_cutoff_hours
            ),
        )

        # 3. Integer quantity check & catalog lookup
        if isinstance(order.qty_lots, bool) or not isinstance(order.qty_lots, int) or order.qty_lots < 1:
            return PreTradeRiskDecision(
                False,
                "NON_INTEGER_OR_INVALID_LOT_QTY",
                "Futures order quantity must be an integer >= 1.",
            )

        target_spec = catalog.get(order.instrument_id)
        if target_spec is None:
            return PreTradeRiskDecision(
                False,
                "UNKNOWN_INSTRUMENT_SPEC",
                f"Instrument {order.instrument_id} is absent from versioned catalog.",
            )

        # 4. Duplicate idempotency check & UNKNOWN in-flight symbol freeze on original symbol
        if self.journal.get_order_by_idempotency_key(order.account_id, order.idempotency_key) is not None:
            return PreTradeRiskDecision(
                False,
                "DUPLICATE_ORDER_IDEMPOTENCY_BLOCKED",
                f"Duplicate idempotency_key '{order.idempotency_key}' blocked.",
            )
        if self.journal.has_unknown_or_inflight_order(order.account_id, order.instrument_id):
            return PreTradeRiskDecision(
                False,
                "UNCERTAIN_RECONCILIATION_PENDING",
                f"Instrument {order.instrument_id} has an UNKNOWN/in-flight order awaiting broker reconciliation.",
            )

        # 5. 3-Tier Silver Capital Suitability & Dynamic Silver Nano Down-Shift
        existing_lots_map: Dict[str, int] = {
            p.instrument_id: p.net_qty_lots for p in open_positions if p.net_qty_lots > 0
        }
        tier_policy_cfg = replace(
            self.tier_router.policy,
            max_single_contract_margin_pct=min(
                self.tier_router.policy.max_single_contract_margin_pct,
                cloud_policy.max_single_contract_margin_pct,
            ),
            pre_fnd_cutoff_hours=eff_limits.pre_fnd_cutoff_hours,
            dynamic_nano_downshift_enabled=(
                self.tier_router.policy.dynamic_nano_downshift_enabled
                and cloud_policy.dynamic_nano_downshift_enabled
            ),
            max_downshift_nano_lots=min(
                self.tier_router.policy.max_downshift_nano_lots,
                cloud_policy.max_downshift_nano_lots,
            ),
        )
        policy_mandate: Optional[AdvisoryMandate] = None
        if cloud_policy.advisory_mandate_payload is not None:
            policy_mandate = AdvisoryMandate.from_dict(cloud_policy.advisory_mandate_payload)

        routing = self.tier_router.evaluate_routing(
            account_id=order.account_id,
            account_equity_vnd=account_snapshot.equity_vnd,
            target_spec=target_spec,
            requested_qty_lots=order.qty_lots,
            catalog=catalog,
            now_utc=eval_now,
            policy_override=tier_policy_cfg,
            advisory_mandate_override=policy_mandate,
            available_margin_vnd=account_snapshot.available_margin_vnd,
            max_exposure_per_instrument_pct=eff_limits.max_exposure_per_instrument_pct,
            existing_lots_by_instrument=existing_lots_map,
            stop_loss_ticks=order.stop_loss_ticks,
            risk_per_trade_pct=eff_limits.risk_per_trade_pct,
            fx_rate_usd_vnd=account_snapshot.fx_rate_usd_vnd,
        )
        if not routing.allowed:
            return PreTradeRiskDecision(
                False,
                routing.reason_code,
                routing.message,
                capital_tier=routing.capital_tier,
                routing_decision=routing,
            )

        routed_spec = routing.routed_spec
        routed_qty = routing.routed_qty_lots

        # Re-check drift/UNKNOWN freeze if down-shifted onto a different instrument (e.g. SIL -> SI5CO)
        if routed_spec.instrument_id != order.instrument_id:
            if routed_spec.instrument_id in self._frozen_drift_instruments:
                return PreTradeRiskDecision(
                    False,
                    "POSITION_DRIFT_FROZEN",
                    f"Down-shift target {routed_spec.instrument_id} is frozen due to position drift.",
                    capital_tier=routing.capital_tier,
                    routing_decision=routing,
                )
            if self.journal.has_unknown_or_inflight_order(order.account_id, routed_spec.instrument_id):
                return PreTradeRiskDecision(
                    False,
                    "UNCERTAIN_RECONCILIATION_PENDING",
                    f"Down-shift target {routed_spec.instrument_id} has an UNKNOWN order awaiting reconciliation.",
                    capital_tier=routing.capital_tier,
                    routing_decision=routing,
                )

        # 6. Order size, position count & concurrent working order caps
        if routed_qty > eff_limits.max_order_qty_lots:
            return PreTradeRiskDecision(
                False,
                "MAX_ORDER_QTY_EXCEEDED",
                f"Order qty ({routed_qty}) exceeds max_order_qty_lots ({eff_limits.max_order_qty_lots}).",
                capital_tier=routing.capital_tier,
                routing_decision=routing,
            )

        curr_inst_lots = existing_lots_map.get(routed_spec.instrument_id, 0)
        if (curr_inst_lots + routed_qty) > eff_limits.max_position_lots_per_instrument:
            return PreTradeRiskDecision(
                False,
                "MAX_INSTRUMENT_POSITION_LOTS_EXCEEDED",
                f"Projected position ({curr_inst_lots + routed_qty} lots) exceeds cap "
                f"({eff_limits.max_position_lots_per_instrument}).",
                capital_tier=routing.capital_tier,
                routing_decision=routing,
            )

        active_inst_set = set(existing_lots_map.keys())
        projected_inst_count = len(active_inst_set | {routed_spec.instrument_id})
        if projected_inst_count > eff_limits.max_simultaneous_positions:
            return PreTradeRiskDecision(
                False,
                "MAX_SIMULTANEOUS_POSITIONS_EXCEEDED",
                f"Projected simultaneous positions ({projected_inst_count}) exceeds limit "
                f"({eff_limits.max_simultaneous_positions}).",
                capital_tier=routing.capital_tier,
                routing_decision=routing,
            )

        if len(working_orders) >= eff_limits.max_concurrent_working_orders:
            return PreTradeRiskDecision(
                False,
                "MAX_CONCURRENT_WORKING_ORDERS_EXCEEDED",
                f"Working orders ({len(working_orders)}) reached limit "
                f"({eff_limits.max_concurrent_working_orders}).",
                capital_tier=routing.capital_tier,
                routing_decision=routing,
            )

        # 7. Trading session open & Pre-FND / mandatory close cutoff validation
        if not self.session_calendar.is_session_open(routed_spec, eval_now):
            phase = self.session_calendar.get_session_phase(routed_spec, eval_now)
            return PreTradeRiskDecision(
                False,
                "TRADING_SESSION_CLOSED",
                f"Exchange {routed_spec.exchange_code} session is not OPEN ({phase.value}).",
                capital_tier=routing.capital_tier,
                routing_decision=routing,
            )

        rem_hours = hours_until_mandatory_close(routed_spec, eval_now)
        if rem_hours is not None and rem_hours <= eff_limits.pre_fnd_cutoff_hours:
            return PreTradeRiskDecision(
                False,
                "PRE_FND_MANDATORY_CLOSE_CUTOFF",
                f"Contract {routed_spec.instrument_id} is within {rem_hours:.2f}h of mandatory Pre-FND close "
                f"(cutoff={eff_limits.pre_fnd_cutoff_hours}h).",
                capital_tier=routing.capital_tier,
                routing_decision=routing,
            )

        # 8. Stale / degraded market data check
        quote = quotes.get(routed_spec.instrument_id)
        if quote is None:
            return PreTradeRiskDecision(
                False,
                "MISSING_MARKET_DATA_QUOTE",
                f"No market quote available for {routed_spec.instrument_id}.",
                capital_tier=routing.capital_tier,
                routing_decision=routing,
            )
        quote_age_ms = (eval_now - quote.provider_timestamp).total_seconds() * 1000.0
        if (
            quote.quality_status != QuoteQualityStatus.OK.value
            or quote_age_ms > float(eff_limits.max_quote_age_ms)
            or quote.bid > quote.ask
        ):
            return PreTradeRiskDecision(
                False,
                "STALE_OR_DEGRADED_MARKET_DATA",
                f"Market quote for {routed_spec.instrument_id} rejected "
                f"(status={quote.quality_status}, age_ms={quote_age_ms:.1f}).",
                capital_tier=routing.capital_tier,
                routing_decision=routing,
            )

        # 9. Fat-finger / price deviation protection on LIMIT & STOP orders
        checked_price: Optional[Decimal] = None
        if order.order_type == OrderType.LIMIT.value:
            checked_price = order.limit_price
        elif order.order_type == OrderType.STOP.value:
            checked_price = order.stop_price

        if checked_price is not None:
            if not routed_spec.is_tick_aligned(checked_price):
                return PreTradeRiskDecision(
                    False,
                    "NON_TICK_ALIGNED_ORDER_PRICE",
                    f"Order price {checked_price} is not aligned to tick_size {routed_spec.tick_size}.",
                    capital_tier=routing.capital_tier,
                    routing_decision=routing,
                )
            max_dev_px = Decimal(str(eff_limits.max_price_deviation_ticks)) * routed_spec.tick_size
            if abs(checked_price - quote.mid_price) > max_dev_px:
                return PreTradeRiskDecision(
                    False,
                    "FAT_FINGER_PRICE_DEVIATION_EXCEEDED",
                    f"Order price {checked_price} deviates from mid {quote.mid_price} by more than "
                    f"{eff_limits.max_price_deviation_ticks} ticks ({max_dev_px}).",
                    capital_tier=routing.capital_tier,
                    routing_decision=routing,
                )

        # 10. Daily loss limit, Max drawdown, MXV 120% Margin, Exposure per instrument & Risk-per-trade
        if dec_daily_loss >= eff_limits.daily_loss_limit_pct:
            return PreTradeRiskDecision(
                False,
                "DAILY_LOSS_LIMIT_REACHED",
                f"Daily loss ({dec_daily_loss:.2%}) reached limit ({eff_limits.daily_loss_limit_pct:.2%}).",
                capital_tier=routing.capital_tier,
                routing_decision=routing,
            )
        if dec_dd >= eff_limits.max_drawdown_pct:
            return PreTradeRiskDecision(
                False,
                "MAX_DRAWDOWN_LIMIT_REACHED",
                f"Drawdown ({dec_dd:.2%}) reached limit ({eff_limits.max_drawdown_pct:.2%}).",
                capital_tier=routing.capital_tier,
                routing_decision=routing,
            )

        order_init_margin_vnd = routed_spec.effective_initial_margin_vnd * Decimal(str(routed_qty))
        if order_init_margin_vnd > account_snapshot.available_margin_vnd:
            return PreTradeRiskDecision(
                False,
                "INSUFFICIENT_AVAILABLE_MXV_MARGIN",
                f"Required MXV 120% margin ({order_init_margin_vnd} VND) exceeds available "
                f"({account_snapshot.available_margin_vnd} VND).",
                capital_tier=routing.capital_tier,
                routing_decision=routing,
            )

        projected_total_margin_ratio = (
            account_snapshot.initial_margin_used_vnd + order_init_margin_vnd
        ) / account_snapshot.equity_vnd
        if projected_total_margin_ratio > eff_limits.max_total_margin_utilization_pct:
            return PreTradeRiskDecision(
                False,
                "MAX_TOTAL_MARGIN_UTILIZATION_EXCEEDED",
                f"Projected total margin utilization ({projected_total_margin_ratio:.2%}) exceeds "
                f"{eff_limits.max_total_margin_utilization_pct:.2%}.",
                capital_tier=routing.capital_tier,
                routing_decision=routing,
            )

        projected_inst_margin_vnd = routed_spec.effective_initial_margin_vnd * Decimal(
            str(curr_inst_lots + routed_qty)
        )
        projected_inst_exposure_pct = projected_inst_margin_vnd / account_snapshot.equity_vnd
        if projected_inst_exposure_pct > eff_limits.max_exposure_per_instrument_pct:
            return PreTradeRiskDecision(
                False,
                "MAX_INSTRUMENT_EXPOSURE_EXCEEDED",
                f"Projected exposure on {routed_spec.instrument_id} ({projected_inst_exposure_pct:.2%}) "
                f"exceeds cap ({eff_limits.max_exposure_per_instrument_pct:.2%}).",
                capital_tier=routing.capital_tier,
                routing_decision=routing,
            )

        if order.stop_loss_ticks is not None:
            if order.stop_loss_ticks < 1:
                return PreTradeRiskDecision(
                    False,
                    "INVALID_STOP_LOSS_TICKS",
                    "stop_loss_ticks must be >= 1 when provided.",
                    capital_tier=routing.capital_tier,
                    routing_decision=routing,
                )
            trade_risk_vnd = (
                Decimal(str(order.stop_loss_ticks))
                * routed_spec.tick_value_vnd(account_snapshot.fx_rate_usd_vnd)
                * Decimal(str(routed_qty))
            )
            max_trade_risk_vnd = account_snapshot.equity_vnd * eff_limits.risk_per_trade_pct
            if trade_risk_vnd > max_trade_risk_vnd:
                return PreTradeRiskDecision(
                    False,
                    "RISK_PER_TRADE_EXCEEDED",
                    f"Trade SL risk ({trade_risk_vnd} VND) exceeds risk_per_trade budget ({max_trade_risk_vnd} VND).",
                    capital_tier=routing.capital_tier,
                    routing_decision=routing,
                )

        approved_req = replace(
            order,
            instrument_id=routed_spec.instrument_id,
            qty_lots=routed_qty,
        )
        return PreTradeRiskDecision(
            allowed=True,
            reason_code=routing.reason_code if routing.downshifted else "APPROVED",
            message=routing.message if routing.downshifted else "All pre-trade safety gates passed.",
            approved_order=approved_req,
            capital_tier=routing.capital_tier,
            downshifted=routing.downshifted,
            routing_decision=routing,
        )
