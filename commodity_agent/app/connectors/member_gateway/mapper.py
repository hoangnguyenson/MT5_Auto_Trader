from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal
from typing import Any, Dict

from commodity_quant.market_data.models import (
    NormalizedQuote,
    QuoteQualityStatus,
    VersionedInstrumentSpec,
    ensure_decimal,
    parse_iso_utc,
)

from ..base.normalized_models import (
    BrokerAccountSnapshot,
    BrokerOrderSnapshot,
    BrokerPositionSnapshot,
    OrderModifyChanges,
    OrderRequest,
)


class MemberGatewayMapper:
    """
    Pluggable JSON/WS protocol mapper for MXV Trading Member Gateway adapters.
    """

    @staticmethod
    def map_order_to_wire(order: OrderRequest) -> Dict[str, Any]:
        payload: Dict[str, Any] = {
            "op": "PLACE_ORDER",
            "account_id": order.account_id,
            "instrument_id": order.instrument_id,
            "cl_order_id": order.cl_order_id,
            "side": order.side,
            "order_type": order.order_type,
            "qty_lots": order.qty_lots,
            "time_in_force": order.time_in_force,
        }
        if order.limit_price is not None:
            payload["limit_price"] = str(order.limit_price)
        if order.stop_price is not None:
            payload["stop_price"] = str(order.stop_price)
        return payload

    @staticmethod
    def map_modify_to_wire(
        account_id: str, cl_order_id: str, changes: OrderModifyChanges
    ) -> Dict[str, Any]:
        payload: Dict[str, Any] = {
            "op": "MODIFY_ORDER",
            "account_id": account_id,
            "cl_order_id": cl_order_id,
        }
        if changes.new_qty_lots is not None:
            payload["new_qty_lots"] = changes.new_qty_lots
        if changes.new_limit_price is not None:
            payload["new_limit_price"] = str(changes.new_limit_price)
        if changes.new_stop_price is not None:
            payload["new_stop_price"] = str(changes.new_stop_price)
        return payload

    @staticmethod
    def map_cancel_to_wire(account_id: str, cl_order_id: str) -> Dict[str, Any]:
        return {
            "op": "CANCEL_ORDER",
            "account_id": account_id,
            "cl_order_id": cl_order_id,
        }

    @staticmethod
    def parse_quote(
        raw: Dict[str, Any],
        *,
        account_scope: str,
        spec: VersionedInstrumentSpec,
    ) -> NormalizedQuote:
        now = datetime.now(timezone.utc)
        prov_ts = parse_iso_utc(str(raw["timestamp_utc"])) if raw.get("timestamp_utc") else now
        return NormalizedQuote(
            provider="MXV_MEMBER_GW",
            account_or_entitlement_scope=account_scope,
            instrument_id=str(raw["instrument_id"]),
            bid=ensure_decimal(raw["bid"], "bid"),
            ask=ensure_decimal(raw["ask"], "ask"),
            last=ensure_decimal(raw.get("last", raw["bid"]), "last"),
            volume=ensure_decimal(raw.get("volume", "0"), "volume"),
            provider_timestamp=prov_ts,
            received_at_utc=now,
            sequence_number=int(raw.get("sequence_number", 1)),
            quality_status=QuoteQualityStatus.OK.value,
            exchange_timezone=spec.exchange_timezone,
        )

    @staticmethod
    def parse_order_snapshot(raw: Dict[str, Any], account_id: str) -> BrokerOrderSnapshot:
        upd = parse_iso_utc(str(raw["updated_at_utc"])) if raw.get("updated_at_utc") else datetime.now(timezone.utc)
        qty = int(raw["qty_lots"])
        filled = int(raw.get("filled_qty_lots", 0))
        rem = int(raw.get("remaining_qty_lots", max(0, qty - filled)))
        return BrokerOrderSnapshot(
            cl_order_id=str(raw["cl_order_id"]),
            external_order_id=str(raw["external_order_id"]),
            account_id=account_id,
            instrument_id=str(raw["instrument_id"]),
            side=str(raw["side"]),
            order_type=str(raw["order_type"]),
            qty_lots=qty,
            filled_qty_lots=filled,
            remaining_qty_lots=rem,
            status=str(raw["status"]),
            limit_price=ensure_decimal(raw["limit_price"], "limit_price") if raw.get("limit_price") else None,
            stop_price=ensure_decimal(raw["stop_price"], "stop_price") if raw.get("stop_price") else None,
            avg_fill_price=(
                ensure_decimal(raw["avg_fill_price"], "avg_fill_price")
                if raw.get("avg_fill_price")
                else None
            ),
            reject_reason=raw.get("reject_reason"),
            updated_at_utc=upd,
        )

    @staticmethod
    def parse_position_snapshot(raw: Dict[str, Any], account_id: str) -> BrokerPositionSnapshot:
        upd = parse_iso_utc(str(raw["updated_at_utc"])) if raw.get("updated_at_utc") else datetime.now(timezone.utc)
        return BrokerPositionSnapshot(
            position_id=str(raw.get("position_id") or f"MGW-POS-{account_id}-{raw['instrument_id']}"),
            account_id=account_id,
            instrument_id=str(raw["instrument_id"]),
            net_qty_lots=int(raw["net_qty_lots"]),
            side=str(raw["side"]),
            avg_entry_price=ensure_decimal(raw["avg_entry_price"], "avg_entry_price"),
            mark_price=ensure_decimal(raw["mark_price"], "mark_price"),
            unrealized_pnl_vnd=ensure_decimal(raw["unrealized_pnl_vnd"], "unrealized_pnl_vnd"),
            initial_margin_used_vnd=ensure_decimal(
                raw["initial_margin_used_vnd"], "initial_margin_used_vnd"
            ),
            maintenance_margin_used_vnd=ensure_decimal(
                raw["maintenance_margin_used_vnd"], "maintenance_margin_used_vnd"
            ),
            updated_at_utc=upd,
        )

    @staticmethod
    def parse_account_snapshot(
        raw: Dict[str, Any], account_id: str, account_mode: str, fx_rate_usd_vnd: Decimal
    ) -> BrokerAccountSnapshot:
        as_of = parse_iso_utc(str(raw["as_of_utc"])) if raw.get("as_of_utc") else datetime.now(timezone.utc)
        cash = ensure_decimal(raw["cash_balance_vnd"], "cash_balance_vnd")
        unreal = ensure_decimal(raw.get("unrealized_pnl_vnd", "0"), "unrealized_pnl_vnd")
        realized = ensure_decimal(raw.get("realized_pnl_vnd", "0"), "realized_pnl_vnd")
        init_m = ensure_decimal(raw.get("initial_margin_used_vnd", "0"), "initial_margin_used_vnd")
        maint_m = ensure_decimal(
            raw.get("maintenance_margin_used_vnd", "0"), "maintenance_margin_used_vnd"
        )
        eq = ensure_decimal(raw.get("equity_vnd", str(cash + unreal)), "equity_vnd")
        avail = ensure_decimal(raw.get("available_margin_vnd", str(eq - init_m)), "available_margin_vnd")
        return BrokerAccountSnapshot(
            account_id=account_id,
            provider_code="MXV_MEMBER_GW",
            account_mode=account_mode,
            base_currency="VND",
            cash_balance_vnd=cash,
            equity_vnd=eq,
            unrealized_pnl_vnd=unreal,
            realized_pnl_vnd=realized,
            initial_margin_used_vnd=init_m,
            maintenance_margin_used_vnd=maint_m,
            available_margin_vnd=avail,
            fx_rate_usd_vnd=ensure_decimal(fx_rate_usd_vnd, "fx_rate_usd_vnd"),
            as_of_utc=as_of,
        )
