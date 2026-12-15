from dataclasses import dataclass
from typing import Optional

from .lease_verifier import EntitlementLeaseVerifier
from .local_state import AgentLocalStateStore


@dataclass
class PreTradeDecision:
    allowed: bool
    reason_code: str
    message: str


class IndependentRiskGuard:
    """
    Independent Pre-Trade Safety Layer (`PHASE 6 — MT5 SECURITY AND TRADING SAFETY`).

    Evaluates safety controls independently of trading strategy logic before any new
    market entry (`TRADE_ACTION_DEAL` without `position`) reaches `mt5.order_send()`:
    1. Emergency Kill-Switch latch (`kill_switch_latched`).
    2. Manual trading enable/disable flag (`trading_enabled`).
    3. Cryptographically verified Ed25519 Entitlement Lease (`can_open_new_trades`).
    4. Unresolved `UNCERTAIN` / `DISPATCHING` order lock on the target symbol (prevents duplicate trades!).
    5. Duplicate `idempotency_key` check against local SQLite WAL `order_intents`.
    6. Hard `max_lot_size` ceiling (min of plan entitlement cap and local user safety cap).
    7. `max_open_bot_positions` and `max_total_exposure_lots`.
    8. Independent `max_daily_loss_pct` and `max_overall_dd_pct` hard circuit breakers.
    """

    def __init__(
        self,
        *,
        state_store: AgentLocalStateStore,
        lease_verifier: EntitlementLeaseVerifier,
        max_lot_size: float = 2.0,
        max_open_positions: int = 3,
        max_total_exposure_lots: float = 5.0,
        max_daily_loss_pct: float = 5.0,
        max_overall_dd_pct: float = 10.0,
    ):
        self.state_store = state_store
        self.lease_verifier = lease_verifier
        self.max_lot_size = float(max_lot_size)
        self.max_open_positions = int(max_open_positions)
        self.max_total_exposure_lots = float(max_total_exposure_lots)
        self.max_daily_loss_pct = float(max_daily_loss_pct)
        self.max_overall_dd_pct = float(max_overall_dd_pct)
        self.kill_switch_latched: bool = False
        self.trading_enabled: bool = True
        self.cloud_online: bool = True

    def latch_kill_switch(self, reason: str = "EMERGENCY_KILL_SWITCH") -> None:
        self.kill_switch_latched = True
        self.trading_enabled = False
        self.state_store.enqueue_event(
            event_type="KILL_SWITCH_LATCHED",
            severity="CRITICAL",
            summary=f"Emergency Kill-Switch latched: {reason}",
        )

    def unlatch_kill_switch(self) -> None:
        self.kill_switch_latched = False

    def evaluate_pre_trade(
        self,
        *,
        idempotency_key: str,
        broker_symbol: str,
        volume: float,
        is_real_account: bool,
        open_bot_positions_count: int,
        open_bot_exposure_lots: float,
        daily_dd_pct: float,
        overall_dd_pct: float,
        strategy_code: Optional[str] = None,
        asset_category: Optional[str] = None,
    ) -> PreTradeDecision:
        if self.kill_switch_latched:
            return PreTradeDecision(
                False,
                "KILL_SWITCH_LATCHED",
                "Emergency Kill-Switch is latched; new trade entries are blocked.",
            )

        if not self.trading_enabled:
            return PreTradeDecision(
                False,
                "TRADING_DISABLED",
                "Automated trading is currently disabled.",
            )

        lease_ok, lease_reason = self.lease_verifier.can_open_new_trades(
            cloud_online=self.cloud_online,
            is_real_account=is_real_account,
            strategy_code=strategy_code,
            asset_category=asset_category,
        )
        if not lease_ok:
            return PreTradeDecision(
                False,
                lease_reason,
                f"Entitlement lease denied trade entry: {lease_reason}",
            )

        if self.state_store.has_uncertain_or_dispatching_intent(broker_symbol):
            return PreTradeDecision(
                False,
                "UNCERTAIN_ORDER_RECONCILIATION_PENDING",
                f"Symbol {broker_symbol} has an UNCERTAIN in-flight order awaiting 4-surface MT5 reconciliation.",
            )

        existing = self.state_store.get_intent_by_idempotency_key(idempotency_key)
        if existing is not None:
            return PreTradeDecision(
                False,
                "DUPLICATE_ORDER_IDEMPOTENCY_BLOCKED",
                f"Duplicate order submission blocked for idempotency key {idempotency_key} (status={existing.status}).",
            )

        lease = self.lease_verifier.current_lease
        effective_lot_cap = self.max_lot_size
        if lease and lease.max_lot_size is not None and lease.max_lot_size > 0:
            effective_lot_cap = min(effective_lot_cap, float(lease.max_lot_size))

        if volume <= 0 or volume > effective_lot_cap + 1e-9:
            return PreTradeDecision(
                False,
                "MAX_LOT_SIZE_EXCEEDED",
                f"Order volume {volume:.2f} exceeds safety limit {effective_lot_cap:.2f} lot.",
            )

        if open_bot_positions_count >= self.max_open_positions:
            return PreTradeDecision(
                False,
                "MAX_OPEN_POSITIONS_EXCEEDED",
                f"Open bot positions ({open_bot_positions_count}) reached safety ceiling ({self.max_open_positions}).",
            )

        if (open_bot_exposure_lots + volume) > self.max_total_exposure_lots + 1e-9:
            return PreTradeDecision(
                False,
                "MAX_EXPOSURE_EXCEEDED",
                f"Total bot exposure ({open_bot_exposure_lots + volume:.2f} lots) exceeds {self.max_total_exposure_lots:.2f} lots.",
            )

        if daily_dd_pct >= self.max_daily_loss_pct:
            return PreTradeDecision(
                False,
                "MAX_DAILY_LOSS_REACHED",
                f"Daily drawdown ({daily_dd_pct:.2f}%) reached safety brake ({self.max_daily_loss_pct:.2f}%).",
            )

        if overall_dd_pct >= self.max_overall_dd_pct:
            return PreTradeDecision(
                False,
                "MAX_OVERALL_LOSS_REACHED",
                f"Overall drawdown ({overall_dd_pct:.2f}%) reached safety brake ({self.max_overall_dd_pct:.2f}%).",
            )

        return PreTradeDecision(True, "APPROVED", "All independent pre-trade safety checks passed.")
