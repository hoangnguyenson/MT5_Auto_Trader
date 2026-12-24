from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Dict, List, Optional, Tuple
import uuid

from commodity_quant.market_data.models import ensure_utc

from ..connectors.base.connector import TradingConnector
from ..connectors.base.errors import (
    BrokerDisconnectedError,
    OrderTimeoutAmbiguousError,
)
from ..connectors.base.normalized_models import (
    BrokerOrderSnapshot,
    OrderLifecycleState,
    OrderSide,
    OrderType,
)
from ..risk.risk_guard import CommodityRiskGuard
from ..sync.local_journal import (
    CommodityLocalJournal,
    LocalOrderJournalRecord,
)
from .order_manager import CommodityOrderManager, validate_order_state_transition


@dataclass(frozen=True)
class ReconciledOrderOutcome:
    cl_order_id: str
    instrument_id: str
    prior_status: str
    resolved_status: str
    found_at_broker: bool
    filled_qty_lots: int
    external_order_id: Optional[str]


@dataclass(frozen=True)
class PositionDriftItem:
    instrument_id: str
    local_side: str
    local_qty_lots: int
    broker_side: str
    broker_qty_lots: int


@dataclass(frozen=True)
class PositionDriftReport:
    has_drift: bool
    drifted_instruments: Tuple[PositionDriftItem, ...]


@dataclass(frozen=True)
class EmergencyCloseReport:
    status: str  # SUCCEEDED | FAILED | UNKNOWN
    cancelled_working_orders: Tuple[str, ...]
    closed_positions: Tuple[str, ...]
    remaining_open_positions: Tuple[str, ...]
    message: str


class CommodityBrokerReconciler:
    """
    Deterministic Crash & Timeout Reconciler + Position Drift Detector + Emergency Close Engine.

    Guarantees:
    - Resolves `UNKNOWN` / crash-interrupted `SUBMITTING` orders by querying `get_orders()` and
      `get_positions()` / `get_fills()` without EVER blindly re-submitting orders.
    - Detects position drift between local WAL journal and broker book (`freeze_strategy_on_drift`).
    - Executes `kill_switch_and_emergency_close` verifying broker terminal position flatten confirmation.
    """

    def __init__(
        self,
        *,
        connector: TradingConnector,
        journal: CommodityLocalJournal,
        risk_guard: CommodityRiskGuard,
        order_manager: CommodityOrderManager,
    ):
        self.connector = connector
        self.journal = journal
        self.risk_guard = risk_guard
        self.order_manager = order_manager

    async def reconcile_unknown_orders(
        self,
        account_id: str,
        *,
        now_utc: Optional[datetime] = None,
    ) -> List[ReconciledOrderOutcome]:
        eval_now = ensure_utc(now_utc, "now_utc") if now_utc else datetime.now(timezone.utc)
        pending_records = self.journal.list_orders_requiring_reconciliation(account_id)
        if not pending_records:
            return []

        broker_orders = await self.connector.get_orders(include_working_only=False)
        by_cl_id: Dict[str, BrokerOrderSnapshot] = {o.cl_order_id: o for o in broker_orders}
        by_ext_id: Dict[str, BrokerOrderSnapshot] = {
            o.external_order_id: o for o in broker_orders if o.external_order_id
        }

        outcomes: List[ReconciledOrderOutcome] = []

        for rec in pending_records:
            prior_status = rec.status
            # Normalize crash-interrupted SUBMITTING/CANCEL_PENDING into UNKNOWN first if needed
            if rec.status != OrderLifecycleState.UNKNOWN.value:
                validate_order_state_transition(rec.status, OrderLifecycleState.UNKNOWN.value)
                rec = self.journal.transition_order_state(
                    rec.cl_order_id,
                    new_status=OrderLifecycleState.UNKNOWN.value,
                    reconciliation_required=True,
                    now_utc=eval_now,
                )

            matched = by_cl_id.get(rec.cl_order_id)
            if matched is None and rec.external_order_id:
                matched = by_ext_id.get(rec.external_order_id)

            if matched is not None:
                validate_order_state_transition(rec.status, matched.status)
                updated = self.journal.transition_order_state(
                    rec.cl_order_id,
                    new_status=matched.status,
                    external_order_id=matched.external_order_id,
                    qty_lots=matched.qty_lots,
                    filled_qty_lots=matched.filled_qty_lots,
                    remaining_qty_lots=matched.remaining_qty_lots,
                    avg_fill_price=matched.avg_fill_price,
                    reconciliation_required=False,
                    reject_reason=matched.reject_reason,
                    now_utc=eval_now,
                )
                fills = await self.connector.get_fills(rec.cl_order_id)
                for fill in fills:
                    self.journal.upsert_fill(fill)

                self.journal.enqueue_event(
                    account_id=account_id,
                    event_type="ORDER_RECONCILED_FOUND_AT_BROKER",
                    severity="INFO",
                    cl_order_id=rec.cl_order_id,
                    summary=(
                        f"Reconciled {rec.cl_order_id}: {prior_status} -> {updated.status} "
                        f"(filled={updated.filled_qty_lots}/{updated.qty_lots})."
                    ),
                    now_utc=eval_now,
                )
                outcomes.append(
                    ReconciledOrderOutcome(
                        cl_order_id=rec.cl_order_id,
                        instrument_id=rec.instrument_id,
                        prior_status=prior_status,
                        resolved_status=updated.status,
                        found_at_broker=True,
                        filled_qty_lots=updated.filled_qty_lots,
                        external_order_id=updated.external_order_id,
                    )
                )
            else:
                # Confirmed absent at broker -> deterministically mark REJECTED (never arrived)
                validate_order_state_transition(rec.status, OrderLifecycleState.REJECTED.value)
                updated = self.journal.transition_order_state(
                    rec.cl_order_id,
                    new_status=OrderLifecycleState.REJECTED.value,
                    filled_qty_lots=0,
                    remaining_qty_lots=0,
                    reconciliation_required=False,
                    reject_reason="RECONCILED_ABSENT_AT_BROKER",
                    now_utc=eval_now,
                )
                self.journal.enqueue_event(
                    account_id=account_id,
                    event_type="ORDER_RECONCILED_ABSENT_AT_BROKER",
                    severity="WARN",
                    cl_order_id=rec.cl_order_id,
                    summary=f"Reconciled {rec.cl_order_id}: absent at broker -> REJECTED.",
                    now_utc=eval_now,
                )
                outcomes.append(
                    ReconciledOrderOutcome(
                        cl_order_id=rec.cl_order_id,
                        instrument_id=rec.instrument_id,
                        prior_status=prior_status,
                        resolved_status=updated.status,
                        found_at_broker=False,
                        filled_qty_lots=0,
                        external_order_id=None,
                    )
                )

        broker_positions = await self.connector.get_positions()
        self.journal.replace_positions_snapshot(account_id, broker_positions)
        return outcomes

    async def detect_position_drift_and_freeze(self, account_id: str) -> PositionDriftReport:
        local_positions = {
            p.instrument_id: (p.side, p.net_qty_lots)
            for p in self.journal.list_local_positions(account_id)
            if p.net_qty_lots > 0
        }
        broker_positions = {
            p.instrument_id: (p.side, p.net_qty_lots)
            for p in await self.connector.get_positions()
            if p.net_qty_lots > 0
        }

        all_instruments = sorted(set(local_positions.keys()) | set(broker_positions.keys()))
        drifted: List[PositionDriftItem] = []

        for inst_id in all_instruments:
            l_side, l_qty = local_positions.get(inst_id, ("FLAT", 0))
            b_side, b_qty = broker_positions.get(inst_id, ("FLAT", 0))
            if (l_side, l_qty) != (b_side, b_qty):
                drifted.append(
                    PositionDriftItem(
                        instrument_id=inst_id,
                        local_side=l_side,
                        local_qty_lots=l_qty,
                        broker_side=b_side,
                        broker_qty_lots=b_qty,
                    )
                )
                self.risk_guard.freeze_strategy_on_drift(
                    inst_id,
                    f"local=({l_side},{l_qty}) vs broker=({b_side},{b_qty})",
                    account_id=account_id,
                )

        return PositionDriftReport(
            has_drift=len(drifted) > 0,
            drifted_instruments=tuple(drifted),
        )

    async def kill_switch_and_emergency_close(
        self,
        account_id: str,
        *,
        reason: str = "EMERGENCY_CLOSE",
        now_utc: Optional[datetime] = None,
    ) -> EmergencyCloseReport:
        eval_now = ensure_utc(now_utc, "now_utc") if now_utc else datetime.now(timezone.utc)
        self.risk_guard.latch_kill_switch(reason, account_id=account_id)

        cancelled_ids: List[str] = []
        closed_insts: List[str] = []
        had_ambiguous_timeout = False

        # 1. Cancel all working orders at broker
        working = await self.connector.get_orders(include_working_only=True)
        for ord_snap in working:
            try:
                local_rec = self.journal.get_order_by_cl_order_id(ord_snap.cl_order_id)
                if local_rec is not None:
                    await self.order_manager.cancel_order(ord_snap.cl_order_id, now_utc=eval_now)
                else:
                    await self.connector.cancel_order(ord_snap.cl_order_id)
                cancelled_ids.append(ord_snap.cl_order_id)
            except (OrderTimeoutAmbiguousError, TimeoutError, BrokerDisconnectedError):
                had_ambiguous_timeout = True

        # 2. Submit opposing MARKET risk-reducing orders for every open broker position
        open_positions = await self.connector.get_positions()
        for pos in open_positions:
            if pos.net_qty_lots <= 0:
                continue
            close_side = OrderSide.SELL.value if pos.side == "LONG" else OrderSide.BUY.value
            idem_key = f"EMERG_CLOSE:{account_id}:{pos.instrument_id}:{uuid.uuid4().hex[:12]}"
            sub_res = await self.order_manager.submit_order(
                account_id=account_id,
                instrument_id=pos.instrument_id,
                idempotency_key=idem_key,
                side=close_side,
                order_type=OrderType.MARKET.value,
                qty_lots=pos.net_qty_lots,
                is_risk_reducing=True,
                now_utc=eval_now,
            )
            if sub_res.status == OrderLifecycleState.UNKNOWN.value:
                had_ambiguous_timeout = True
            elif sub_res.status == OrderLifecycleState.FILLED.value:
                closed_insts.append(pos.instrument_id)

        # 3. Authoritative broker terminal confirmation check
        post_positions = [p for p in await self.connector.get_positions() if p.net_qty_lots > 0]
        self.journal.replace_positions_snapshot(account_id, post_positions)
        remaining_symbols = tuple(p.instrument_id for p in post_positions)

        if not remaining_symbols and not had_ambiguous_timeout:
            return EmergencyCloseReport(
                status="SUCCEEDED",
                cancelled_working_orders=tuple(cancelled_ids),
                closed_positions=tuple(closed_insts),
                remaining_open_positions=(),
                message="Kill-Switch latched and broker confirmed zero open positions.",
            )
        if had_ambiguous_timeout:
            return EmergencyCloseReport(
                status="UNKNOWN",
                cancelled_working_orders=tuple(cancelled_ids),
                closed_positions=tuple(closed_insts),
                remaining_open_positions=remaining_symbols,
                message="Kill-Switch latched; one or more close/cancel actions timed out ambiguously.",
            )
        return EmergencyCloseReport(
            status="FAILED",
            cancelled_working_orders=tuple(cancelled_ids),
            closed_positions=tuple(closed_insts),
            remaining_open_positions=remaining_symbols,
            message=f"Kill-Switch latched, but open positions remain: {remaining_symbols}",
        )
