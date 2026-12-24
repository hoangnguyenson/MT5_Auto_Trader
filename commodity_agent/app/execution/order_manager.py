from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal
import time
from typing import Dict, Optional, Set
import uuid

from commodity_quant.market_data.models import ensure_utc

from ..connectors.base.connector import TradingConnector
from ..connectors.base.errors import (
    BrokerDisconnectedError,
    BrokerRejectedError,
    OrderTimeoutAmbiguousError,
)
from ..connectors.base.normalized_models import (
    BrokerOrderSnapshot,
    OrderLifecycleState,
    OrderRequest,
    OrderType,
    TimeInForce,
)
from ..monitoring.telemetry import TelemetryCollector
from ..risk.risk_guard import CommodityRiskGuard, PreTradeRiskDecision
from ..sync.local_journal import (
    CommodityLocalJournal,
    LocalOrderJournalRecord,
    make_commodity_cl_order_id,
)

ALLOWED_STATE_TRANSITIONS: Dict[str, Set[str]] = {
    OrderLifecycleState.CREATED.value: {
        OrderLifecycleState.RISK_CHECKED.value,
        OrderLifecycleState.REJECTED.value,
    },
    OrderLifecycleState.RISK_CHECKED.value: {
        OrderLifecycleState.SUBMITTING.value,
        OrderLifecycleState.REJECTED.value,
    },
    OrderLifecycleState.SUBMITTING.value: {
        OrderLifecycleState.ACKNOWLEDGED.value,
        OrderLifecycleState.PARTIALLY_FILLED.value,
        OrderLifecycleState.FILLED.value,
        OrderLifecycleState.REJECTED.value,
        OrderLifecycleState.UNKNOWN.value,
    },
    OrderLifecycleState.ACKNOWLEDGED.value: {
        OrderLifecycleState.PARTIALLY_FILLED.value,
        OrderLifecycleState.FILLED.value,
        OrderLifecycleState.CANCEL_PENDING.value,
        OrderLifecycleState.CANCELLED.value,
        OrderLifecycleState.EXPIRED.value,
        OrderLifecycleState.REJECTED.value,
        OrderLifecycleState.UNKNOWN.value,
    },
    OrderLifecycleState.PARTIALLY_FILLED.value: {
        OrderLifecycleState.PARTIALLY_FILLED.value,
        OrderLifecycleState.FILLED.value,
        OrderLifecycleState.CANCEL_PENDING.value,
        OrderLifecycleState.CANCELLED.value,
        OrderLifecycleState.EXPIRED.value,
        OrderLifecycleState.UNKNOWN.value,
    },
    OrderLifecycleState.CANCEL_PENDING.value: {
        OrderLifecycleState.CANCELLED.value,
        OrderLifecycleState.PARTIALLY_FILLED.value,
        OrderLifecycleState.FILLED.value,
        OrderLifecycleState.ACKNOWLEDGED.value,
        OrderLifecycleState.UNKNOWN.value,
    },
    OrderLifecycleState.UNKNOWN.value: {
        OrderLifecycleState.ACKNOWLEDGED.value,
        OrderLifecycleState.PARTIALLY_FILLED.value,
        OrderLifecycleState.FILLED.value,
        OrderLifecycleState.CANCELLED.value,
        OrderLifecycleState.EXPIRED.value,
        OrderLifecycleState.REJECTED.value,
    },
    OrderLifecycleState.FILLED.value: {
        # Only a broker trade bust can move a filled order to PARTIALLY_FILLED or CANCELLED
        OrderLifecycleState.PARTIALLY_FILLED.value,
        OrderLifecycleState.CANCELLED.value,
    },
    OrderLifecycleState.REJECTED.value: set(),
    OrderLifecycleState.CANCELLED.value: set(),
    OrderLifecycleState.EXPIRED.value: set(),
}


def validate_order_state_transition(current_state: str, next_state: str) -> None:
    if current_state == next_state:
        return
    allowed = ALLOWED_STATE_TRANSITIONS.get(current_state, set())
    if next_state not in allowed:
        raise ValueError(
            f"Illegal order lifecycle transition: {current_state} -> {next_state}"
        )


@dataclass(frozen=True)
class OrderSubmissionResult:
    accepted: bool
    deduplicated: bool
    status: str
    reason_code: str
    message: str
    journal_record: Optional[LocalOrderJournalRecord]
    risk_decision: Optional[PreTradeRiskDecision] = None


class CommodityOrderManager:
    """
    Crash-safe async Order Lifecycle Manager enforcing:
    1. Idempotent deduplication by `(account_id, idempotency_key)` before touching Risk Guard / Broker.
    2. Layer-2 Pre-Trade Risk Guard + 3-Tier Silver Capital Routing (`SIL -> SI5CO` downshift).
    3. Durable SQLite WAL `CREATED -> RISK_CHECKED -> SUBMITTING` commit BEFORE `await connector.place_order()`.
    4. Strict transition to `UNKNOWN` (`reconciliation_required=True`) on ambiguous network timeout
       with ZERO blind automatic retries.
    """

    def __init__(
        self,
        *,
        connector: TradingConnector,
        journal: CommodityLocalJournal,
        risk_guard: CommodityRiskGuard,
        telemetry: Optional[TelemetryCollector] = None,
    ):
        self.connector = connector
        self.journal = journal
        self.risk_guard = risk_guard
        self.telemetry = telemetry or TelemetryCollector()

    async def submit_order(
        self,
        *,
        account_id: str,
        instrument_id: str,
        idempotency_key: str,
        side: str,
        order_type: str = OrderType.MARKET.value,
        qty_lots: int = 1,
        limit_price: Optional[Decimal] = None,
        stop_price: Optional[Decimal] = None,
        time_in_force: str = TimeInForce.DAY.value,
        stop_loss_ticks: Optional[int] = None,
        take_profit_ticks: Optional[int] = None,
        strategy_id: Optional[str] = None,
        is_risk_reducing: bool = False,
        cl_order_id: Optional[str] = None,
        daily_loss_pct: Decimal = Decimal("0"),
        current_drawdown_pct: Decimal = Decimal("0"),
        now_utc: Optional[datetime] = None,
    ) -> OrderSubmissionResult:
        eval_now = ensure_utc(now_utc, "now_utc") if now_utc else datetime.now(timezone.utc)
        corr_id = str(uuid.uuid4())

        # 1. Idempotency deduplication check BEFORE creating any duplicate intent
        existing = self.journal.get_order_by_idempotency_key(account_id, idempotency_key)
        if existing is not None:
            return OrderSubmissionResult(
                accepted=(existing.status not in (OrderLifecycleState.REJECTED.value,)),
                deduplicated=True,
                status=existing.status,
                reason_code="IDEMPOTENT_EXISTING_ORDER_RETURNED",
                message=f"Idempotent hit for key '{idempotency_key}' (status={existing.status}).",
                journal_record=existing,
            )

        eff_cl_order_id = cl_order_id or make_commodity_cl_order_id(account_id, idempotency_key)
        candidate_req = OrderRequest(
            account_id=account_id,
            instrument_id=instrument_id,
            cl_order_id=eff_cl_order_id,
            idempotency_key=idempotency_key,
            side=side,
            order_type=order_type,
            qty_lots=qty_lots,
            limit_price=limit_price,
            stop_price=stop_price,
            time_in_force=time_in_force,
            stop_loss_ticks=stop_loss_ticks,
            take_profit_ticks=take_profit_ticks,
            strategy_id=strategy_id,
            is_risk_reducing=is_risk_reducing,
            created_at_utc=eval_now,
        )

        catalog = await self.connector.get_instruments()
        quotes = await self.connector.get_market_data()
        account_snap = await self.connector.get_account_info()
        open_positions = await self.connector.get_positions()
        working_orders = await self.connector.get_orders(include_working_only=True)

        risk_decision = self.risk_guard.evaluate_pre_trade(
            order=candidate_req,
            catalog=catalog,
            quotes=quotes,
            account_snapshot=account_snap,
            open_positions=open_positions,
            working_orders=working_orders,
            daily_loss_pct=daily_loss_pct,
            current_drawdown_pct=current_drawdown_pct,
            now_utc=eval_now,
        )

        if not risk_decision.allowed or risk_decision.approved_order is None:
            self.journal.enqueue_event(
                account_id=account_id,
                event_type="PRE_TRADE_RISK_REJECTED",
                severity="WARN",
                cl_order_id=eff_cl_order_id,
                correlation_id=corr_id,
                summary=f"[{risk_decision.reason_code}] {risk_decision.message}",
                payload={
                    "instrumentId": instrument_id,
                    "requestedQtyLots": qty_lots,
                    "reasonCode": risk_decision.reason_code,
                },
                now_utc=eval_now,
            )
            return OrderSubmissionResult(
                accepted=False,
                deduplicated=False,
                status=OrderLifecycleState.REJECTED.value,
                reason_code=risk_decision.reason_code,
                message=risk_decision.message,
                journal_record=None,
                risk_decision=risk_decision,
            )

        approved_order = risk_decision.approved_order
        downshifted_from = instrument_id if risk_decision.downshifted else None

        # 2. Persist CREATED -> RISK_CHECKED -> SUBMITTING in durable SQLite WAL BEFORE network call!
        rec = self.journal.create_order_record(
            account_id=approved_order.account_id,
            instrument_id=approved_order.instrument_id,
            cl_order_id=approved_order.cl_order_id,
            idempotency_key=approved_order.idempotency_key,
            side=approved_order.side,
            order_type=approved_order.order_type,
            qty_lots=approved_order.qty_lots,
            limit_price=approved_order.limit_price,
            stop_price=approved_order.stop_price,
            initial_status=OrderLifecycleState.CREATED.value,
            downshifted_from_instrument=downshifted_from,
            now_utc=eval_now,
        )
        validate_order_state_transition(rec.status, OrderLifecycleState.RISK_CHECKED.value)
        rec = self.journal.transition_order_state(
            approved_order.cl_order_id,
            new_status=OrderLifecycleState.RISK_CHECKED.value,
            now_utc=eval_now,
        )
        validate_order_state_transition(rec.status, OrderLifecycleState.SUBMITTING.value)
        rec = self.journal.transition_order_state(
            approved_order.cl_order_id,
            new_status=OrderLifecycleState.SUBMITTING.value,
            now_utc=eval_now,
        )

        t0 = time.perf_counter()
        try:
            broker_snap = await self.connector.place_order(approved_order)
            elapsed_ms = (time.perf_counter() - t0) * 1000.0
            self.telemetry.record_order_latency_ms(elapsed_ms)
        except (OrderTimeoutAmbiguousError, TimeoutError, BrokerDisconnectedError) as exc:
            # Ambiguous outcome: strictly latch UNKNOWN, freeze symbol, ZERO automatic retry!
            validate_order_state_transition(rec.status, OrderLifecycleState.UNKNOWN.value)
            rec = self.journal.transition_order_state(
                approved_order.cl_order_id,
                new_status=OrderLifecycleState.UNKNOWN.value,
                reconciliation_required=True,
                reject_reason=f"AMBIGUOUS_TIMEOUT:{type(exc).__name__}",
                now_utc=eval_now,
            )
            self.journal.enqueue_event(
                account_id=account_id,
                event_type="ORDER_TIMEOUT_UNKNOWN_LATCHED",
                severity="CRITICAL",
                cl_order_id=approved_order.cl_order_id,
                correlation_id=corr_id,
                summary=f"Order {approved_order.cl_order_id} timed out; latched UNKNOWN awaiting reconciliation.",
                payload={"instrumentId": approved_order.instrument_id, "qtyLots": approved_order.qty_lots},
                now_utc=eval_now,
            )
            return OrderSubmissionResult(
                accepted=False,
                deduplicated=False,
                status=OrderLifecycleState.UNKNOWN.value,
                reason_code="ORDER_TIMEOUT_UNKNOWN_RECONCILIATION_REQUIRED",
                message=str(exc),
                journal_record=rec,
                risk_decision=risk_decision,
            )
        except BrokerRejectedError as exc:
            validate_order_state_transition(rec.status, OrderLifecycleState.REJECTED.value)
            rec = self.journal.transition_order_state(
                approved_order.cl_order_id,
                new_status=OrderLifecycleState.REJECTED.value,
                reconciliation_required=False,
                reject_reason=f"{exc.reason_code}:{exc.detail_message}",
                now_utc=eval_now,
            )
            return OrderSubmissionResult(
                accepted=False,
                deduplicated=False,
                status=OrderLifecycleState.REJECTED.value,
                reason_code=exc.reason_code,
                message=exc.detail_message,
                journal_record=rec,
                risk_decision=risk_decision,
            )

        rec = await self._apply_broker_order_snapshot(rec, broker_snap, now_utc=eval_now)
        self.telemetry.log_event(
            level="INFO",
            event_name="ORDER_SUBMITTED",
            account_id=account_id,
            client_order_id=approved_order.cl_order_id,
            correlation_id=corr_id,
            data={
                "instrumentId": approved_order.instrument_id,
                "status": rec.status,
                "qtyLots": rec.qty_lots,
                "downshifted": risk_decision.downshifted,
            },
        )
        return OrderSubmissionResult(
            accepted=(rec.status != OrderLifecycleState.REJECTED.value),
            deduplicated=False,
            status=rec.status,
            reason_code=risk_decision.reason_code,
            message=risk_decision.message,
            journal_record=rec,
            risk_decision=risk_decision,
        )

    async def _apply_broker_order_snapshot(
        self,
        rec: LocalOrderJournalRecord,
        snap: BrokerOrderSnapshot,
        *,
        now_utc: Optional[datetime] = None,
    ) -> LocalOrderJournalRecord:
        eval_now = ensure_utc(now_utc, "now_utc") if now_utc else datetime.now(timezone.utc)

        # Ensure ACKNOWLEDGED is explicitly recorded in state_history when order immediately fills
        if rec.status == OrderLifecycleState.SUBMITTING.value and snap.status in (
            OrderLifecycleState.PARTIALLY_FILLED.value,
            OrderLifecycleState.FILLED.value,
        ):
            validate_order_state_transition(rec.status, OrderLifecycleState.ACKNOWLEDGED.value)
            rec = self.journal.transition_order_state(
                rec.cl_order_id,
                new_status=OrderLifecycleState.ACKNOWLEDGED.value,
                external_order_id=snap.external_order_id,
                now_utc=eval_now,
            )

        validate_order_state_transition(rec.status, snap.status)
        rec = self.journal.transition_order_state(
            rec.cl_order_id,
            new_status=snap.status,
            external_order_id=snap.external_order_id,
            qty_lots=snap.qty_lots,
            filled_qty_lots=snap.filled_qty_lots,
            remaining_qty_lots=snap.remaining_qty_lots,
            avg_fill_price=snap.avg_fill_price,
            limit_price=snap.limit_price,
            stop_price=snap.stop_price,
            reconciliation_required=False,
            reject_reason=snap.reject_reason,
            now_utc=eval_now,
        )

        # Persist fills & refresh local authoritative positions
        fills = await self.connector.get_fills(rec.cl_order_id)
        for fill in fills:
            self.journal.upsert_fill(fill)
        positions = await self.connector.get_positions()
        self.journal.replace_positions_snapshot(rec.account_id, positions)
        return rec

    async def refresh_order_from_broker(self, cl_order_id: str) -> LocalOrderJournalRecord:
        rec = self.journal.get_order_by_cl_order_id(cl_order_id)
        if rec is None:
            raise KeyError(f"Unknown cl_order_id: {cl_order_id}")
        broker_orders = await self.connector.get_orders(include_working_only=False)
        matched = next((o for o in broker_orders if o.cl_order_id == cl_order_id), None)
        if matched is None:
            return rec
        return await self._apply_broker_order_snapshot(rec, matched)

    async def cancel_order(
        self, cl_order_id: str, now_utc: Optional[datetime] = None
    ) -> LocalOrderJournalRecord:
        eval_now = ensure_utc(now_utc, "now_utc") if now_utc else datetime.now(timezone.utc)
        rec = self.journal.get_order_by_cl_order_id(cl_order_id)
        if rec is None:
            raise KeyError(f"Order cl_order_id={cl_order_id} not found in local WAL journal.")

        validate_order_state_transition(rec.status, OrderLifecycleState.CANCEL_PENDING.value)
        rec = self.journal.transition_order_state(
            cl_order_id,
            new_status=OrderLifecycleState.CANCEL_PENDING.value,
            now_utc=eval_now,
        )
        try:
            snap = await self.connector.cancel_order(cl_order_id)
        except (OrderTimeoutAmbiguousError, TimeoutError, BrokerDisconnectedError):
            validate_order_state_transition(rec.status, OrderLifecycleState.UNKNOWN.value)
            return self.journal.transition_order_state(
                cl_order_id,
                new_status=OrderLifecycleState.UNKNOWN.value,
                reconciliation_required=True,
                now_utc=eval_now,
            )

        return await self._apply_broker_order_snapshot(rec, snap, now_utc=eval_now)
