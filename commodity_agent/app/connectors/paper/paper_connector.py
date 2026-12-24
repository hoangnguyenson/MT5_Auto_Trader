from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import datetime, timezone
from decimal import Decimal
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple
import uuid

from commodity_quant.market_data.models import (
    NormalizedQuote,
    QuoteQualityStatus,
    VersionedInstrumentSpec,
    build_mxv_paper_catalog_v1,
    ensure_decimal,
    ensure_utc,
)

from ..base.capabilities import ConnectorCapabilities
from ..base.connector import TradingConnector
from ..base.errors import (
    BrokerDisconnectedError,
    BrokerRejectedError,
    OrderTimeoutAmbiguousError,
)
from ..base.normalized_models import (
    BrokerAccountSnapshot,
    BrokerFillRecord,
    BrokerOrderSnapshot,
    BrokerPositionSnapshot,
    OrderLifecycleState,
    OrderModifyChanges,
    OrderRequest,
    OrderSide,
    OrderType,
)


@dataclass
class _PaperOrderBookEntry:
    request: OrderRequest
    external_order_id: str
    qty_lots: int
    filled_qty_lots: int
    limit_price: Optional[Decimal]
    stop_price: Optional[Decimal]
    status: str
    total_fill_notional_price: Decimal
    reject_reason: Optional[str]
    updated_at_utc: datetime

    @property
    def remaining_qty_lots(self) -> int:
        if self.status in (
            OrderLifecycleState.CANCELLED.value,
            OrderLifecycleState.REJECTED.value,
            OrderLifecycleState.EXPIRED.value,
        ):
            return 0
        return max(0, self.qty_lots - self.filled_qty_lots)

    @property
    def avg_fill_price(self) -> Optional[Decimal]:
        if self.filled_qty_lots <= 0:
            return None
        return self.total_fill_notional_price / Decimal(str(self.filled_qty_lots))

    def to_snapshot(self) -> BrokerOrderSnapshot:
        return BrokerOrderSnapshot(
            cl_order_id=self.request.cl_order_id,
            external_order_id=self.external_order_id,
            account_id=self.request.account_id,
            instrument_id=self.request.instrument_id,
            side=self.request.side,
            order_type=self.request.order_type,
            qty_lots=self.qty_lots,
            filled_qty_lots=self.filled_qty_lots,
            remaining_qty_lots=self.remaining_qty_lots,
            status=self.status,
            limit_price=self.limit_price,
            stop_price=self.stop_price,
            avg_fill_price=self.avg_fill_price,
            reject_reason=self.reject_reason,
            updated_at_utc=self.updated_at_utc,
        )


@dataclass
class _NetPositionLedger:
    instrument_id: str
    signed_qty_lots: int = 0
    avg_entry_price: Decimal = Decimal("0")


class PaperSimConnector(TradingConnector):
    """
    Deterministic MXV Commodity Futures Paper & Chaos Simulation Engine (`paper_mode_only=True`).

    Supports:
    - MARKET, LIMIT, and STOP orders across SI5CO, SIL, XC, XB (or custom catalog)
    - Strict Decimal tick-size validation, bid/ask spread + configurable slippage ticks
    - Partial fill simulation & completion
    - Configurable ambiguous timeout injection (`land_at_broker=True` vs `land_at_broker=False`)
    - MXV 120% initial/maintenance margin accounting & VND/USD equity calculation
    - Trade bust (`bust_fill`) and working order modify/cancel
    """

    def __init__(
        self,
        *,
        account_id: str = "MXV-PAPER-001",
        initial_cash_vnd: Decimal = Decimal("250000000"),
        fx_rate_usd_vnd: Decimal = Decimal("25850"),
        catalog: Optional[Dict[str, VersionedInstrumentSpec]] = None,
        slippage_ticks: int = 0,
        clock_fn: Optional[Callable[[], datetime]] = None,
    ):
        self.account_id = account_id
        self._initial_cash_vnd = ensure_decimal(initial_cash_vnd, "initial_cash_vnd")
        self._fx_rate_usd_vnd = ensure_decimal(fx_rate_usd_vnd, "fx_rate_usd_vnd")
        self._catalog: Dict[str, VersionedInstrumentSpec] = (
            dict(catalog) if catalog is not None else build_mxv_paper_catalog_v1(self._fx_rate_usd_vnd)
        )
        if slippage_ticks < 0:
            raise ValueError("slippage_ticks must be >= 0.")
        self._slippage_ticks = int(slippage_ticks)
        self._clock_fn = clock_fn or (lambda: datetime.now(timezone.utc))

        self._connected: bool = False
        self._capabilities = ConnectorCapabilities(
            provider_code="PAPER_SIM",
            paper_mode_only=True,
            supports_streaming_quotes=True,
            supports_order_modify=True,
            supports_partial_fills=True,
            supports_client_order_id=True,
            max_cl_order_id_bytes=64,
            max_orders_per_second_account=100,
            max_orders_per_10s_session=1000,
            gate_a_verified=True,
            gate_d_approved=False,
            live_routing_enabled=False,
        )

        self._quotes: Dict[str, NormalizedQuote] = {}
        self._seq_by_inst: Dict[str, int] = {}
        self._orders_by_cl_id: Dict[str, _PaperOrderBookEntry] = {}
        self._cl_id_by_ext_id: Dict[str, str] = {}
        self._fills: List[BrokerFillRecord] = []
        self._positions: Dict[str, _NetPositionLedger] = {}
        self._cash_balance_vnd: Decimal = self._initial_cash_vnd
        self._realized_pnl_vnd: Decimal = Decimal("0")
        self._ext_order_counter: int = 1000

        # Simulation / chaos controls
        self._partial_fill_rules: Dict[str, int] = {}
        self._next_timeout_trap: Optional[bool] = None

        self._seed_default_quotes()

    def _now(self) -> datetime:
        return ensure_utc(self._clock_fn(), "clock_fn")

    def _seed_default_quotes(self) -> None:
        now = self._now()
        default_prices: Dict[str, Tuple[Decimal, Decimal]] = {
            "SI5CO": (Decimal("30.500"), Decimal("30.505")),
            "SIL": (Decimal("30.500"), Decimal("30.505")),
            "XC": (Decimal("450.000"), Decimal("450.125")),
            "XB": (Decimal("1020.000"), Decimal("1020.125")),
        }
        for inst_id, spec in self._catalog.items():
            bid, ask = default_prices.get(
                spec.canonical_symbol,
                (spec.tick_size * Decimal("1000"), spec.tick_size * Decimal("1001")),
            )
            self._seq_by_inst[inst_id] = 1
            self._quotes[inst_id] = NormalizedQuote(
                provider="PAPER_SIM",
                account_or_entitlement_scope=self.account_id,
                instrument_id=inst_id,
                bid=bid,
                ask=ask,
                last=bid,
                volume=Decimal("10"),
                provider_timestamp=now,
                received_at_utc=now,
                sequence_number=1,
                quality_status=QuoteQualityStatus.OK.value,
                exchange_timezone=spec.exchange_timezone,
            )

    @property
    def capabilities(self) -> Dict[str, Any]:
        return self._capabilities.to_dict()

    def _require_connected(self) -> None:
        if not self._connected:
            raise BrokerDisconnectedError("PaperSimConnector is not connected.")

    async def connect(self) -> None:
        self._connected = True

    async def disconnect(self) -> None:
        self._connected = False

    def set_fx_rate_usd_vnd(self, fx_rate_usd_vnd: Decimal) -> None:
        self._fx_rate_usd_vnd = ensure_decimal(fx_rate_usd_vnd, "fx_rate_usd_vnd")

    def configure_partial_fill(self, key_cl_id_or_instrument: str, first_fill_qty_lots: int) -> None:
        """
        Configures next matching order (by `cl_order_id` or `instrument_id`) to fill only
        `first_fill_qty_lots` initially, leaving remaining lots in `PARTIALLY_FILLED` working state.
        """
        if first_fill_qty_lots < 1:
            raise ValueError("first_fill_qty_lots must be >= 1.")
        self._partial_fill_rules[key_cl_id_or_instrument] = int(first_fill_qty_lots)

    def inject_next_order_timeout(self, *, land_at_broker: bool) -> None:
        """
        Arms a single-shot ambiguous network timeout on the next `place_order()` call:
        - `land_at_broker=True`: order executes at the simulated broker before timeout raises.
        - `land_at_broker=False`: order never reaches the simulated broker before timeout raises.
        """
        self._next_timeout_trap = bool(land_at_broker)

    def inject_quote(
        self,
        instrument_id: str,
        *,
        bid: Decimal,
        ask: Decimal,
        last: Optional[Decimal] = None,
        volume: Decimal = Decimal("1"),
        provider_timestamp: Optional[datetime] = None,
        quality_status: str = QuoteQualityStatus.OK.value,
    ) -> NormalizedQuote:
        if instrument_id not in self._catalog:
            raise KeyError(f"Unknown instrument_id: {instrument_id}")
        spec = self._catalog[instrument_id]
        now = self._now()
        prov_ts = ensure_utc(provider_timestamp, "provider_timestamp") if provider_timestamp else now
        seq = self._seq_by_inst.get(instrument_id, 0) + 1
        self._seq_by_inst[instrument_id] = seq

        dec_bid = ensure_decimal(bid, "bid")
        dec_ask = ensure_decimal(ask, "ask")
        dec_last = ensure_decimal(last, "last") if last is not None else dec_bid

        quote = NormalizedQuote(
            provider="PAPER_SIM",
            account_or_entitlement_scope=self.account_id,
            instrument_id=instrument_id,
            bid=dec_bid,
            ask=dec_ask,
            last=dec_last,
            volume=ensure_decimal(volume, "volume"),
            provider_timestamp=prov_ts,
            received_at_utc=now,
            sequence_number=seq,
            quality_status=quality_status,
            exchange_timezone=spec.exchange_timezone,
        )
        self._quotes[instrument_id] = quote
        if quality_status == QuoteQualityStatus.OK.value:
            self._match_working_orders_for_instrument(instrument_id, quote)
        return quote

    def _compute_unrealized_and_margins(
        self,
    ) -> Tuple[Decimal, Decimal, Decimal, List[BrokerPositionSnapshot]]:
        total_unrealized = Decimal("0")
        total_init_margin = Decimal("0")
        total_maint_margin = Decimal("0")
        snapshots: List[BrokerPositionSnapshot] = []
        now = self._now()

        for inst_id, pos in sorted(self._positions.items()):
            if pos.signed_qty_lots == 0:
                continue
            spec = self._catalog[inst_id]
            quote = self._quotes[inst_id]
            abs_qty = abs(pos.signed_qty_lots)
            side_label = "LONG" if pos.signed_qty_lots > 0 else "SHORT"
            mark = quote.mid_price

            price_diff = (mark - pos.avg_entry_price) if pos.signed_qty_lots > 0 else (pos.avg_entry_price - mark)
            ticks_diff = price_diff / spec.tick_size
            unreal_vnd = ticks_diff * spec.tick_value_vnd(self._fx_rate_usd_vnd) * Decimal(str(abs_qty))
            init_m = spec.effective_initial_margin_vnd * Decimal(str(abs_qty))
            maint_m = spec.maintenance_margin_vnd * Decimal(str(abs_qty))

            total_unrealized += unreal_vnd
            total_init_margin += init_m
            total_maint_margin += maint_m

            snapshots.append(
                BrokerPositionSnapshot(
                    position_id=f"POS-{self.account_id}-{inst_id}",
                    account_id=self.account_id,
                    instrument_id=inst_id,
                    net_qty_lots=abs_qty,
                    side=side_label,
                    avg_entry_price=pos.avg_entry_price,
                    mark_price=mark,
                    unrealized_pnl_vnd=unreal_vnd,
                    initial_margin_used_vnd=init_m,
                    maintenance_margin_used_vnd=maint_m,
                    updated_at_utc=now,
                )
            )

        # Also reserve initial margin for open risk-increasing working orders
        for entry in self._orders_by_cl_id.values():
            rem = entry.remaining_qty_lots
            if rem > 0 and not entry.request.is_risk_reducing:
                spec = self._catalog[entry.request.instrument_id]
                if not self._is_order_reducing_current_position(
                    entry.request.instrument_id, entry.request.side, rem
                ):
                    total_init_margin += spec.effective_initial_margin_vnd * Decimal(str(rem))

        return total_unrealized, total_init_margin, total_maint_margin, snapshots

    def _is_order_reducing_current_position(
        self, instrument_id: str, order_side: str, order_qty: int
    ) -> bool:
        pos = self._positions.get(instrument_id)
        if pos is None or pos.signed_qty_lots == 0:
            return False
        order_signed = order_qty if order_side == OrderSide.BUY.value else -order_qty
        # Reducing if opposite sign and abs(new_signed) < abs(current_signed)
        if (pos.signed_qty_lots > 0 > order_signed) or (pos.signed_qty_lots < 0 < order_signed):
            return abs(pos.signed_qty_lots + order_signed) <= abs(pos.signed_qty_lots)
        return False

    async def get_account_info(self) -> BrokerAccountSnapshot:
        self._require_connected()
        unreal_vnd, init_margin_vnd, maint_margin_vnd, _ = self._compute_unrealized_and_margins()
        equity_vnd = self._cash_balance_vnd + unreal_vnd
        avail_margin_vnd = equity_vnd - init_margin_vnd
        return BrokerAccountSnapshot(
            account_id=self.account_id,
            provider_code="PAPER_SIM",
            account_mode="PAPER",
            base_currency="VND",
            cash_balance_vnd=self._cash_balance_vnd,
            equity_vnd=equity_vnd,
            unrealized_pnl_vnd=unreal_vnd,
            realized_pnl_vnd=self._realized_pnl_vnd,
            initial_margin_used_vnd=init_margin_vnd,
            maintenance_margin_used_vnd=maint_margin_vnd,
            available_margin_vnd=avail_margin_vnd,
            fx_rate_usd_vnd=self._fx_rate_usd_vnd,
            as_of_utc=self._now(),
        )

    async def get_instruments(self) -> Dict[str, VersionedInstrumentSpec]:
        self._require_connected()
        return dict(self._catalog)

    async def get_market_data(
        self, instrument_ids: Optional[Sequence[str]] = None
    ) -> Dict[str, NormalizedQuote]:
        self._require_connected()
        if instrument_ids is None:
            return dict(self._quotes)
        return {inst_id: self._quotes[inst_id] for inst_id in instrument_ids if inst_id in self._quotes}

    async def get_positions(self) -> List[BrokerPositionSnapshot]:
        self._require_connected()
        _, _, _, snapshots = self._compute_unrealized_and_margins()
        return snapshots

    async def get_orders(self, include_working_only: bool = False) -> List[BrokerOrderSnapshot]:
        self._require_connected()
        working_states = {
            OrderLifecycleState.ACKNOWLEDGED.value,
            OrderLifecycleState.PARTIALLY_FILLED.value,
        }
        out: List[BrokerOrderSnapshot] = []
        for entry in self._orders_by_cl_id.values():
            if include_working_only and entry.status not in working_states:
                continue
            out.append(entry.to_snapshot())
        return out

    async def get_fills(self, cl_order_id: Optional[str] = None) -> List[BrokerFillRecord]:
        self._require_connected()
        if cl_order_id is None:
            return list(self._fills)
        return [f for f in self._fills if f.cl_order_id == cl_order_id]

    async def place_order(self, order: OrderRequest) -> BrokerOrderSnapshot:
        self._require_connected()

        if self._next_timeout_trap is not None:
            land_at_broker = self._next_timeout_trap
            self._next_timeout_trap = None
            if not land_at_broker:
                raise OrderTimeoutAmbiguousError(
                    f"Simulated ambiguous timeout BEFORE order {order.cl_order_id} reached broker."
                )
            self._process_order_internal(order)
            raise OrderTimeoutAmbiguousError(
                f"Simulated ambiguous timeout AFTER order {order.cl_order_id} landed at broker."
            )

        return self._process_order_internal(order)

    def _process_order_internal(self, order: OrderRequest) -> BrokerOrderSnapshot:
        if order.cl_order_id in self._orders_by_cl_id:
            return self._orders_by_cl_id[order.cl_order_id].to_snapshot()

        if order.instrument_id not in self._catalog:
            raise BrokerRejectedError(
                "UNKNOWN_INSTRUMENT", f"Instrument {order.instrument_id} is not in catalog."
            )
        spec = self._catalog[order.instrument_id]
        quote = self._quotes.get(order.instrument_id)
        if quote is None:
            raise BrokerRejectedError(
                "NO_MARKET_QUOTE", f"No quote available for {order.instrument_id}."
            )

        # Tick-alignment validation
        if order.limit_price is not None and not spec.is_tick_aligned(order.limit_price):
            raise BrokerRejectedError(
                "NON_TICK_ALIGNED_PRICE",
                f"Limit price {order.limit_price} is not aligned to tick_size {spec.tick_size}.",
            )
        if order.stop_price is not None and not spec.is_tick_aligned(order.stop_price):
            raise BrokerRejectedError(
                "NON_TICK_ALIGNED_PRICE",
                f"Stop price {order.stop_price} is not aligned to tick_size {spec.tick_size}.",
            )

        # Margin check for risk-increasing quantity
        is_reducing = order.is_risk_reducing or self._is_order_reducing_current_position(
            order.instrument_id, order.side, order.qty_lots
        )
        if not is_reducing:
            unreal_vnd, init_margin_vnd, _, _ = self._compute_unrealized_and_margins()
            avail_vnd = (self._cash_balance_vnd + unreal_vnd) - init_margin_vnd
            req_margin_vnd = spec.effective_initial_margin_vnd * Decimal(str(order.qty_lots))
            if req_margin_vnd > avail_vnd:
                raise BrokerRejectedError(
                    "INSUFFICIENT_MARGIN",
                    f"Required MXV 120% margin {req_margin_vnd} VND exceeds available {avail_vnd} VND.",
                )

        self._ext_order_counter += 1
        ext_id = f"PAPER-ORD-{self._ext_order_counter}"
        now = self._now()

        entry = _PaperOrderBookEntry(
            request=order,
            external_order_id=ext_id,
            qty_lots=order.qty_lots,
            filled_qty_lots=0,
            limit_price=order.limit_price,
            stop_price=order.stop_price,
            status=OrderLifecycleState.ACKNOWLEDGED.value,
            total_fill_notional_price=Decimal("0"),
            reject_reason=None,
            updated_at_utc=now,
        )
        self._orders_by_cl_id[order.cl_order_id] = entry
        self._cl_id_by_ext_id[ext_id] = order.cl_order_id

        fill_price = self._evaluate_immediate_fill_price(entry, spec, quote)
        if fill_price is not None:
            fill_qty = self._determine_fill_chunk(order.cl_order_id, order.instrument_id, entry.remaining_qty_lots)
            self._apply_fill(entry, spec, fill_qty=fill_qty, fill_price=fill_price)

        return entry.to_snapshot()

    def _determine_fill_chunk(self, cl_order_id: str, instrument_id: str, remaining_qty: int) -> int:
        if cl_order_id in self._partial_fill_rules:
            chunk = self._partial_fill_rules.pop(cl_order_id)
            return min(chunk, remaining_qty)
        if instrument_id in self._partial_fill_rules:
            chunk = self._partial_fill_rules.pop(instrument_id)
            return min(chunk, remaining_qty)
        return remaining_qty

    def _evaluate_immediate_fill_price(
        self,
        entry: _PaperOrderBookEntry,
        spec: VersionedInstrumentSpec,
        quote: NormalizedQuote,
    ) -> Optional[Decimal]:
        slip = spec.ticks_to_price_delta(self._slippage_ticks)
        side = entry.request.side
        otype = entry.request.order_type

        if otype == OrderType.MARKET.value:
            return (quote.ask + slip) if side == OrderSide.BUY.value else (quote.bid - slip)

        if otype == OrderType.LIMIT.value:
            assert entry.limit_price is not None
            if side == OrderSide.BUY.value and quote.ask <= entry.limit_price:
                return min(entry.limit_price, quote.ask + slip)
            if side == OrderSide.SELL.value and quote.bid >= entry.limit_price:
                return max(entry.limit_price, quote.bid - slip)
            return None

        if otype == OrderType.STOP.value:
            assert entry.stop_price is not None
            if side == OrderSide.BUY.value and quote.ask >= entry.stop_price:
                return max(entry.stop_price, quote.ask) + slip
            if side == OrderSide.SELL.value and quote.bid <= entry.stop_price:
                return min(entry.stop_price, quote.bid) - slip
            return None

        return None

    def _match_working_orders_for_instrument(self, instrument_id: str, quote: NormalizedQuote) -> None:
        spec = self._catalog[instrument_id]
        for entry in list(self._orders_by_cl_id.values()):
            if entry.request.instrument_id != instrument_id:
                continue
            if entry.status not in (
                OrderLifecycleState.ACKNOWLEDGED.value,
                OrderLifecycleState.PARTIALLY_FILLED.value,
            ):
                continue
            if entry.remaining_qty_lots <= 0:
                continue
            fill_price = self._evaluate_immediate_fill_price(entry, spec, quote)
            if fill_price is not None:
                chunk = self._determine_fill_chunk(
                    entry.request.cl_order_id, instrument_id, entry.remaining_qty_lots
                )
                self._apply_fill(entry, spec, fill_qty=chunk, fill_price=fill_price)

    def complete_remaining_fill(
        self, cl_order_id_or_ext_id: str, fill_price: Optional[Decimal] = None
    ) -> BrokerOrderSnapshot:
        """Completes remaining working lots on a PARTIALLY_FILLED or ACKNOWLEDGED order."""
        entry = self._resolve_order_entry(cl_order_id_or_ext_id)
        rem = entry.remaining_qty_lots
        if rem <= 0:
            return entry.to_snapshot()
        spec = self._catalog[entry.request.instrument_id]
        quote = self._quotes[entry.request.instrument_id]
        px = (
            ensure_decimal(fill_price, "fill_price")
            if fill_price is not None
            else (
                quote.ask
                if entry.request.side == OrderSide.BUY.value
                else quote.bid
            )
        )
        self._apply_fill(entry, spec, fill_qty=rem, fill_price=px)
        return entry.to_snapshot()

    def _apply_fill(
        self,
        entry: _PaperOrderBookEntry,
        spec: VersionedInstrumentSpec,
        *,
        fill_qty: int,
        fill_price: Decimal,
    ) -> BrokerFillRecord:
        now = self._now()
        fee_vnd = spec.fee_per_lot_vnd * Decimal(str(fill_qty))
        fill_rec = BrokerFillRecord(
            fill_id=f"FILL-{uuid.uuid4().hex[:16]}",
            external_order_id=entry.external_order_id,
            cl_order_id=entry.request.cl_order_id,
            account_id=self.account_id,
            instrument_id=entry.request.instrument_id,
            side=entry.request.side,
            fill_qty_lots=fill_qty,
            fill_price=fill_price,
            fee_vnd=fee_vnd,
            filled_at_utc=now,
            is_busted=False,
        )
        self._fills.append(fill_rec)

        entry.filled_qty_lots += fill_qty
        entry.total_fill_notional_price += fill_price * Decimal(str(fill_qty))
        entry.updated_at_utc = now
        if entry.filled_qty_lots >= entry.qty_lots:
            entry.status = OrderLifecycleState.FILLED.value
        else:
            entry.status = OrderLifecycleState.PARTIALLY_FILLED.value

        self._rebuild_ledger_from_active_fills()
        return fill_rec

    def _rebuild_ledger_from_active_fills(self) -> None:
        """
        Deterministically computes cash balance, realized PnL, and net positions from
        all non-busted fills so partial fills and trade busts are 100% penny/VND exact.
        """
        cash = self._initial_cash_vnd
        realized_total = Decimal("0")
        ledgers: Dict[str, _NetPositionLedger] = {}

        for fill in self._fills:
            if fill.is_busted:
                continue
            spec = self._catalog[fill.instrument_id]
            cash -= fill.fee_vnd
            pos = ledgers.setdefault(fill.instrument_id, _NetPositionLedger(fill.instrument_id))
            signed_delta = fill.fill_qty_lots if fill.side == OrderSide.BUY.value else -fill.fill_qty_lots

            if pos.signed_qty_lots == 0:
                pos.signed_qty_lots = signed_delta
                pos.avg_entry_price = fill.fill_price
            elif (pos.signed_qty_lots > 0 and signed_delta > 0) or (
                pos.signed_qty_lots < 0 and signed_delta < 0
            ):
                old_abs = Decimal(str(abs(pos.signed_qty_lots)))
                add_abs = Decimal(str(abs(signed_delta)))
                new_abs = old_abs + add_abs
                pos.avg_entry_price = (
                    (pos.avg_entry_price * old_abs) + (fill.fill_price * add_abs)
                ) / new_abs
                pos.signed_qty_lots += signed_delta
            else:
                # Closing or flipping existing position
                closed_qty = min(abs(pos.signed_qty_lots), abs(signed_delta))
                price_diff = (
                    (fill.fill_price - pos.avg_entry_price)
                    if pos.signed_qty_lots > 0
                    else (pos.avg_entry_price - fill.fill_price)
                )
                ticks_diff = price_diff / spec.tick_size
                pnl_vnd = (
                    ticks_diff
                    * spec.tick_value_vnd(self._fx_rate_usd_vnd)
                    * Decimal(str(closed_qty))
                )
                cash += pnl_vnd
                realized_total += pnl_vnd

                new_signed = pos.signed_qty_lots + signed_delta
                if new_signed == 0:
                    pos.signed_qty_lots = 0
                    pos.avg_entry_price = Decimal("0")
                elif (pos.signed_qty_lots > 0 > new_signed) or (
                    pos.signed_qty_lots < 0 < new_signed
                ):
                    # Flipped direction; remainder opens at fill.fill_price
                    pos.signed_qty_lots = new_signed
                    pos.avg_entry_price = fill.fill_price
                else:
                    # Partial reduction keeps original avg_entry_price
                    pos.signed_qty_lots = new_signed

        self._cash_balance_vnd = cash
        self._realized_pnl_vnd = realized_total
        self._positions = {k: v for k, v in ledgers.items() if v.signed_qty_lots != 0}

    def bust_fill(self, fill_id: str) -> BrokerFillRecord:
        """
        Simulates an exchange/broker trade bust, reversing the fill's cash, fee, and position impact.
        """
        target_idx: Optional[int] = None
        for idx, rec in enumerate(self._fills):
            if rec.fill_id == fill_id:
                target_idx = idx
                break
        if target_idx is None:
            raise KeyError(f"Fill {fill_id} not found.")

        old_rec = self._fills[target_idx]
        if old_rec.is_busted:
            return old_rec

        busted_rec = replace(old_rec, is_busted=True)
        self._fills[target_idx] = busted_rec

        entry = self._orders_by_cl_id.get(old_rec.cl_order_id)
        if entry is not None:
            entry.filled_qty_lots = max(0, entry.filled_qty_lots - old_rec.fill_qty_lots)
            entry.total_fill_notional_price = max(
                Decimal("0"),
                entry.total_fill_notional_price
                - (old_rec.fill_price * Decimal(str(old_rec.fill_qty_lots))),
            )
            entry.status = (
                OrderLifecycleState.CANCELLED.value
                if entry.filled_qty_lots == 0
                else OrderLifecycleState.PARTIALLY_FILLED.value
            )
            entry.updated_at_utc = self._now()

        self._rebuild_ledger_from_active_fills()
        return busted_rec

    def _resolve_order_entry(self, cl_order_id_or_ext_id: str) -> _PaperOrderBookEntry:
        cl_id = self._cl_id_by_ext_id.get(cl_order_id_or_ext_id, cl_order_id_or_ext_id)
        entry = self._orders_by_cl_id.get(cl_id)
        if entry is None:
            raise BrokerRejectedError(
                "ORDER_NOT_FOUND", f"Order {cl_order_id_or_ext_id} not found."
            )
        return entry

    async def modify_order(
        self, cl_order_id_or_ext_id: str, changes: OrderModifyChanges
    ) -> BrokerOrderSnapshot:
        self._require_connected()
        entry = self._resolve_order_entry(cl_order_id_or_ext_id)
        if entry.status not in (
            OrderLifecycleState.ACKNOWLEDGED.value,
            OrderLifecycleState.PARTIALLY_FILLED.value,
        ):
            raise BrokerRejectedError(
                "ORDER_NOT_MODIFIABLE",
                f"Cannot modify order in terminal status {entry.status}.",
            )
        spec = self._catalog[entry.request.instrument_id]
        if changes.new_limit_price is not None:
            if not spec.is_tick_aligned(changes.new_limit_price):
                raise BrokerRejectedError(
                    "NON_TICK_ALIGNED_PRICE",
                    f"Modified limit_price {changes.new_limit_price} is not tick-aligned.",
                )
            entry.limit_price = changes.new_limit_price
        if changes.new_stop_price is not None:
            if not spec.is_tick_aligned(changes.new_stop_price):
                raise BrokerRejectedError(
                    "NON_TICK_ALIGNED_PRICE",
                    f"Modified stop_price {changes.new_stop_price} is not tick-aligned.",
                )
            entry.stop_price = changes.new_stop_price
        if changes.new_qty_lots is not None:
            if changes.new_qty_lots < entry.filled_qty_lots:
                raise BrokerRejectedError(
                    "INVALID_MODIFY_QTY",
                    f"new_qty_lots ({changes.new_qty_lots}) < filled_qty_lots ({entry.filled_qty_lots}).",
                )
            entry.qty_lots = changes.new_qty_lots
            if entry.qty_lots == entry.filled_qty_lots and entry.filled_qty_lots > 0:
                entry.status = OrderLifecycleState.FILLED.value
        entry.updated_at_utc = self._now()

        quote = self._quotes.get(entry.request.instrument_id)
        if quote is not None and entry.remaining_qty_lots > 0:
            self._match_working_orders_for_instrument(entry.request.instrument_id, quote)
        return entry.to_snapshot()

    async def cancel_order(self, cl_order_id_or_ext_id: str) -> BrokerOrderSnapshot:
        self._require_connected()
        entry = self._resolve_order_entry(cl_order_id_or_ext_id)
        if entry.status not in (
            OrderLifecycleState.ACKNOWLEDGED.value,
            OrderLifecycleState.PARTIALLY_FILLED.value,
        ):
            raise BrokerRejectedError(
                "ORDER_NOT_CANCELLABLE",
                f"Cannot cancel order in terminal status {entry.status}.",
            )
        entry.status = OrderLifecycleState.CANCELLED.value
        entry.updated_at_utc = self._now()
        return entry.to_snapshot()
