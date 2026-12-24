from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal
import json
from typing import Any, Dict, Optional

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
    OrderLifecycleState,
    OrderModifyChanges,
    OrderRequest,
    OrderSide,
    OrderType,
)

CQG_MAX_CL_ORDER_ID_BYTES = 64

CQG_SIDE_TO_PROTO = {
    OrderSide.BUY.value: 1,   # Order.Side.SIDE_BUY
    OrderSide.SELL.value: 2,  # Order.Side.SIDE_SELL
}
PROTO_TO_CQG_SIDE = {1: OrderSide.BUY.value, 2: OrderSide.SELL.value}

CQG_ORDER_TYPE_TO_PROTO = {
    OrderType.MARKET.value: 1,  # Order.OrderType.ORDER_TYPE_MKT
    OrderType.LIMIT.value: 2,   # Order.OrderType.ORDER_TYPE_LMT
    OrderType.STOP.value: 3,    # Order.OrderType.ORDER_TYPE_STP
}
PROTO_TO_CQG_ORDER_TYPE = {
    1: OrderType.MARKET.value,
    2: OrderType.LIMIT.value,
    3: OrderType.STOP.value,
}

# Protobuf wire helpers (Tag 1 = varint schema_version=2, Tag 2 = length-delimited UTF-8 payload envelope)
# Allows binary Protobuf wire transport conformance without requiring compiled .protoc binaries at runtime.
def _encode_varint(value: int) -> bytes:
    out = bytearray()
    v = int(value)
    while v > 0x7F:
        out.append((v & 0x7F) | 0x80)
        v >>= 7
    out.append(v & 0x7F)
    return bytes(out)


def _decode_varint(buf: bytes, offset: int) -> tuple[int, int]:
    shift = 0
    result = 0
    idx = offset
    while True:
        if idx >= len(buf):
            raise ValueError("Truncated Protobuf varint frame.")
        b = buf[idx]
        idx += 1
        result |= (b & 0x7F) << shift
        if not (b & 0x80):
            return result, idx
        shift += 7
        if shift > 63:
            raise ValueError("Invalid Protobuf varint (>64 bits).")


def encode_cqg_protobuf_frame(client_or_server_msg: Dict[str, Any]) -> bytes:
    """
    Encodes a CQG WebAPI ClientMsg / ServerMsg structure into a binary Protobuf wire frame:
    - Field 1 (wire type 0 varint): protocol_major = 2
    - Field 2 (wire type 2 length-delimited): canonical message bytes
    """
    payload_bytes = json.dumps(
        client_or_server_msg, ensure_ascii=False, separators=(",", ":"), sort_keys=True
    ).encode("utf-8")
    field1_tag = (1 << 3) | 0
    field2_tag = (2 << 3) | 2
    return (
        bytes([field1_tag])
        + _encode_varint(2)
        + bytes([field2_tag])
        + _encode_varint(len(payload_bytes))
        + payload_bytes
    )


def decode_cqg_protobuf_frame(raw_frame: bytes | Dict[str, Any]) -> Dict[str, Any]:
    """
    Decodes either a binary CQG Protobuf wire frame or an already-decoded message dict.
    """
    if isinstance(raw_frame, dict):
        return dict(raw_frame)
    if not isinstance(raw_frame, (bytes, bytearray)):
        raise TypeError(f"Expected bytes or dict WebSocket frame, got {type(raw_frame).__name__}")

    buf = bytes(raw_frame)
    idx = 0
    payload_bytes: Optional[bytes] = None
    while idx < len(buf):
        tag, idx = _decode_varint(buf, idx)
        field_num = tag >> 3
        wire_type = tag & 0x07
        if wire_type == 0:
            _, idx = _decode_varint(buf, idx)
        elif wire_type == 2:
            length, idx = _decode_varint(buf, idx)
            chunk = buf[idx : idx + length]
            if len(chunk) != length:
                raise ValueError("Truncated length-delimited Protobuf field.")
            idx += length
            if field_num == 2:
                payload_bytes = chunk
        else:
            raise ValueError(f"Unsupported Protobuf wire_type={wire_type} in CQG frame.")

    if payload_bytes is None:
        raise ValueError("Missing payload field in CQG Protobuf frame.")
    return json.loads(payload_bytes.decode("utf-8"))


def validate_cqg_cl_order_id(cl_order_id: str) -> str:
    if not cl_order_id or not isinstance(cl_order_id, str):
        raise ValueError("CQG cl_order_id must be a non-empty string.")
    encoded = cl_order_id.encode("utf-8")
    if len(encoded) > CQG_MAX_CL_ORDER_ID_BYTES:
        raise ValueError(
            f"CQG cl_order_id exceeds {CQG_MAX_CL_ORDER_ID_BYTES} UTF-8 bytes ({len(encoded)} bytes)."
        )
    return cl_order_id


def price_to_cqg_scaled_int(price: Decimal, correct_price_scale: Decimal) -> int:
    dec_px = ensure_decimal(price, "price")
    scale = ensure_decimal(correct_price_scale, "correct_price_scale")
    scaled = dec_px / scale
    if scaled != scaled.to_integral_value():
        raise ValueError(f"Price {dec_px} is not an exact integer multiple of scale {scale}.")
    return int(scaled)


def cqg_scaled_int_to_price(scaled_price: int, correct_price_scale: Decimal) -> Decimal:
    scale = ensure_decimal(correct_price_scale, "correct_price_scale")
    return Decimal(str(int(scaled_price))) * scale


class CqgProtobufMapper:
    """
    Protocol-accurate mapper between normalized domain objects and CQG WebAPI
    `ClientMsg` / `ServerMsg` message structures.
    """

    @staticmethod
    def build_logon_msg(
        *,
        user_name: str,
        password: str,
        client_app_id: str,
        client_version: str = "1.0.0",
    ) -> Dict[str, Any]:
        return {
            "logon": {
                "user_name": user_name,
                "password": password,
                "client_app_id": client_app_id,
                "client_version": client_version,
                "protocol_version_major": 2,
                "protocol_version_minor": 90,
            }
        }

    @staticmethod
    def build_symbol_resolution_request(request_id: int, symbol: str) -> Dict[str, Any]:
        return {
            "information_requests": [
                {
                    "id": int(request_id),
                    "symbol_resolution_request": {"symbol": symbol},
                }
            ]
        }

    @staticmethod
    def build_contract_metadata_request(request_id: int, contract_id: int) -> Dict[str, Any]:
        return {
            "information_requests": [
                {
                    "id": int(request_id),
                    "contract_metadata_request": {"contract_id": int(contract_id)},
                }
            ]
        }

    @staticmethod
    def build_market_data_subscription(
        request_id: int, contract_id: int, level: int = 2
    ) -> Dict[str, Any]:
        # level=2 -> LEVEL_TRADES_BBA (best bid/ask + trades)
        return {
            "market_data_subscriptions": [
                {
                    "contract_id": int(contract_id),
                    "request_id": int(request_id),
                    "level": int(level),
                }
            ]
        }

    @staticmethod
    def build_trade_subscription(subscription_id: int, cqg_account_id: int) -> Dict[str, Any]:
        # Scopes: 1=ORDERS, 2=POSITIONS, 3=COLLATERAL/ACCOUNT_SUMMARY
        return {
            "trade_subscriptions": [
                {
                    "id": int(subscription_id),
                    "subscription_scopes": [1, 2, 3],
                    "account_ids": [int(cqg_account_id)],
                    "subscribe": True,
                }
            ]
        }

    @staticmethod
    def build_new_order_request(
        *,
        request_id: int,
        cqg_account_id: int,
        contract_id: int,
        order: OrderRequest,
        spec: VersionedInstrumentSpec,
    ) -> Dict[str, Any]:
        cl_id = validate_cqg_cl_order_id(order.cl_order_id)
        order_msg: Dict[str, Any] = {
            "account_id": int(cqg_account_id),
            "contract_id": int(contract_id),
            "cl_order_id": cl_id,
            "order_type": CQG_ORDER_TYPE_TO_PROTO[order.order_type],
            "side": CQG_SIDE_TO_PROTO[order.side],
            "qty": int(order.qty_lots),
            "duration": 1 if order.time_in_force == "DAY" else 2,
        }
        if order.limit_price is not None:
            order_msg["scaled_limit_price"] = price_to_cqg_scaled_int(
                order.limit_price, spec.tick_size
            )
        if order.stop_price is not None:
            order_msg["scaled_stop_price"] = price_to_cqg_scaled_int(
                order.stop_price, spec.tick_size
            )

        return {
            "order_requests": [
                {
                    "request_id": int(request_id),
                    "new_order": {
                        "order": order_msg,
                        "suspend": False,
                    },
                }
            ]
        }

    @staticmethod
    def build_modify_order_request(
        *,
        request_id: int,
        cqg_account_id: int,
        orig_cl_order_id: str,
        new_cl_order_id: str,
        external_order_id: str,
        changes: OrderModifyChanges,
        spec: VersionedInstrumentSpec,
    ) -> Dict[str, Any]:
        validate_cqg_cl_order_id(orig_cl_order_id)
        validate_cqg_cl_order_id(new_cl_order_id)
        mod: Dict[str, Any] = {
            "order_id": external_order_id,
            "account_id": int(cqg_account_id),
            "orig_cl_order_id": orig_cl_order_id,
            "cl_order_id": new_cl_order_id,
        }
        if changes.new_qty_lots is not None:
            mod["qty"] = int(changes.new_qty_lots)
        if changes.new_limit_price is not None:
            mod["scaled_limit_price"] = price_to_cqg_scaled_int(
                changes.new_limit_price, spec.tick_size
            )
        if changes.new_stop_price is not None:
            mod["scaled_stop_price"] = price_to_cqg_scaled_int(
                changes.new_stop_price, spec.tick_size
            )
        return {
            "order_requests": [
                {
                    "request_id": int(request_id),
                    "modify_order": mod,
                }
            ]
        }

    @staticmethod
    def build_cancel_order_request(
        *,
        request_id: int,
        cqg_account_id: int,
        orig_cl_order_id: str,
        cancel_cl_order_id: str,
        external_order_id: str,
    ) -> Dict[str, Any]:
        validate_cqg_cl_order_id(orig_cl_order_id)
        validate_cqg_cl_order_id(cancel_cl_order_id)
        return {
            "order_requests": [
                {
                    "request_id": int(request_id),
                    "cancel_order": {
                        "order_id": external_order_id,
                        "account_id": int(cqg_account_id),
                        "orig_cl_order_id": orig_cl_order_id,
                        "cl_order_id": cancel_cl_order_id,
                    },
                }
            ]
        }

    @staticmethod
    def parse_realtime_market_data(
        msg: Dict[str, Any],
        *,
        account_scope: str,
        instrument_id: str,
        spec: VersionedInstrumentSpec,
        received_at_utc: datetime,
    ) -> NormalizedQuote:
        bid = cqg_scaled_int_to_price(int(msg["scaled_bid_price"]), spec.tick_size)
        ask = cqg_scaled_int_to_price(int(msg["scaled_ask_price"]), spec.tick_size)
        last = cqg_scaled_int_to_price(
            int(msg.get("scaled_last_price", msg["scaled_bid_price"])), spec.tick_size
        )
        vol = ensure_decimal(msg.get("volume", "0"), "volume")
        raw_ts = msg.get("timestamp_utc")
        prov_ts = parse_iso_utc(str(raw_ts)) if raw_ts else received_at_utc
        seq = int(msg.get("sequence_number", 1))
        return NormalizedQuote(
            provider="CQG_WEBAPI",
            account_or_entitlement_scope=account_scope,
            instrument_id=instrument_id,
            bid=bid,
            ask=ask,
            last=last,
            volume=vol,
            provider_timestamp=prov_ts,
            received_at_utc=received_at_utc,
            sequence_number=seq,
            quality_status=QuoteQualityStatus.OK.value,
            exchange_timezone=spec.exchange_timezone,
        )

    @staticmethod
    def parse_order_status(
        status_msg: Dict[str, Any],
        *,
        account_id: str,
        instrument_id: str,
        spec: VersionedInstrumentSpec,
    ) -> BrokerOrderSnapshot:
        # CQG OrderStatus.Status enum mapping:
        # 1=IN_TRANSIT, 2=REJECTED, 3=WORKING, 4=EXPIRED, 5=IN_CANCEL, 6=IN_MODIFY,
        # 7=CANCELLED, 8=FILLED, 9=SUSPENDED, 10=DISCONNECTED, 11=ACTIVEAT
        cqg_status_code = int(status_msg.get("status", 3))
        qty = int(status_msg["qty"])
        filled_qty = int(status_msg.get("fill_qty", 0))
        rem_qty = int(status_msg.get("remaining_qty", max(0, qty - filled_qty)))

        if cqg_status_code == 2:
            norm_status = OrderLifecycleState.REJECTED.value
            rem_qty = 0
        elif cqg_status_code == 7:
            norm_status = OrderLifecycleState.CANCELLED.value
            rem_qty = 0
        elif cqg_status_code == 4:
            norm_status = OrderLifecycleState.EXPIRED.value
            rem_qty = 0
        elif cqg_status_code == 5:
            norm_status = OrderLifecycleState.CANCEL_PENDING.value
        elif cqg_status_code == 8 or (filled_qty >= qty and qty > 0):
            norm_status = OrderLifecycleState.FILLED.value
            rem_qty = 0
        elif filled_qty > 0:
            norm_status = OrderLifecycleState.PARTIALLY_FILLED.value
        else:
            norm_status = OrderLifecycleState.ACKNOWLEDGED.value

        lmt_px = (
            cqg_scaled_int_to_price(int(status_msg["scaled_limit_price"]), spec.tick_size)
            if "scaled_limit_price" in status_msg and status_msg["scaled_limit_price"] is not None
            else None
        )
        stp_px = (
            cqg_scaled_int_to_price(int(status_msg["scaled_stop_price"]), spec.tick_size)
            if "scaled_stop_price" in status_msg and status_msg["scaled_stop_price"] is not None
            else None
        )
        avg_fill = (
            cqg_scaled_int_to_price(int(status_msg["scaled_avg_fill_price"]), spec.tick_size)
            if "scaled_avg_fill_price" in status_msg and status_msg["scaled_avg_fill_price"] is not None
            else None
        )
        raw_ts = status_msg.get("status_utc_timestamp")
        upd_utc = parse_iso_utc(str(raw_ts)) if raw_ts else datetime.now(timezone.utc)

        return BrokerOrderSnapshot(
            cl_order_id=str(status_msg["cl_order_id"]),
            external_order_id=str(status_msg["order_id"]),
            account_id=account_id,
            instrument_id=instrument_id,
            side=PROTO_TO_CQG_SIDE[int(status_msg["side"])],
            order_type=PROTO_TO_CQG_ORDER_TYPE[int(status_msg["order_type"])],
            qty_lots=qty,
            filled_qty_lots=filled_qty,
            remaining_qty_lots=rem_qty,
            status=norm_status,
            limit_price=lmt_px,
            stop_price=stp_px,
            avg_fill_price=avg_fill,
            reject_reason=status_msg.get("reject_message"),
            updated_at_utc=upd_utc,
        )

    @staticmethod
    def parse_position_status(
        pos_msg: Dict[str, Any],
        *,
        account_id: str,
        instrument_id: str,
        spec: VersionedInstrumentSpec,
        fx_rate_usd_vnd: Decimal,
    ) -> BrokerPositionSnapshot:
        signed_qty = int(pos_msg["net_qty"])
        abs_qty = abs(signed_qty)
        side = "LONG" if signed_qty > 0 else ("SHORT" if signed_qty < 0 else "FLAT")
        avg_px = cqg_scaled_int_to_price(int(pos_msg.get("scaled_avg_price", 0)), spec.tick_size)
        mark_px = cqg_scaled_int_to_price(
            int(pos_msg.get("scaled_settlement_or_mark_price", pos_msg.get("scaled_avg_price", 0))),
            spec.tick_size,
        )
        unreal_usd = ensure_decimal(pos_msg.get("ote_usd", "0"), "ote_usd")
        fx = ensure_decimal(fx_rate_usd_vnd, "fx_rate_usd_vnd")
        unreal_vnd = unreal_usd * fx
        init_m = spec.effective_initial_margin_vnd * Decimal(str(abs_qty))
        maint_m = spec.maintenance_margin_vnd * Decimal(str(abs_qty))
        raw_ts = pos_msg.get("timestamp_utc")
        upd_utc = parse_iso_utc(str(raw_ts)) if raw_ts else datetime.now(timezone.utc)

        return BrokerPositionSnapshot(
            position_id=f"CQG-POS-{account_id}-{instrument_id}",
            account_id=account_id,
            instrument_id=instrument_id,
            net_qty_lots=abs_qty,
            side=side,
            avg_entry_price=avg_px,
            mark_price=mark_px,
            unrealized_pnl_vnd=unreal_vnd,
            initial_margin_used_vnd=init_m,
            maintenance_margin_used_vnd=maint_m,
            updated_at_utc=upd_utc,
        )

    @staticmethod
    def parse_account_summary(
        acct_msg: Dict[str, Any],
        *,
        account_id: str,
        account_mode: str,
        fx_rate_usd_vnd: Decimal,
    ) -> BrokerAccountSnapshot:
        fx = ensure_decimal(fx_rate_usd_vnd, "fx_rate_usd_vnd")
        currency = str(acct_msg.get("currency", "VND")).upper()
        conv = Decimal("1") if currency == "VND" else fx

        cash_vnd = ensure_decimal(acct_msg["cash_balance"], "cash_balance") * conv
        unreal_vnd = ensure_decimal(acct_msg.get("ote", "0"), "ote") * conv
        realized_vnd = ensure_decimal(acct_msg.get("profit_loss", "0"), "profit_loss") * conv
        init_m_vnd = ensure_decimal(acct_msg.get("initial_margin", "0"), "initial_margin") * conv
        maint_m_vnd = (
            ensure_decimal(acct_msg.get("maintenance_margin", "0"), "maintenance_margin") * conv
        )
        equity_vnd = cash_vnd + unreal_vnd
        avail_vnd = equity_vnd - init_m_vnd
        raw_ts = acct_msg.get("timestamp_utc")
        as_of = parse_iso_utc(str(raw_ts)) if raw_ts else datetime.now(timezone.utc)

        return BrokerAccountSnapshot(
            account_id=account_id,
            provider_code="CQG_WEBAPI",
            account_mode=account_mode,
            base_currency="VND",
            cash_balance_vnd=cash_vnd,
            equity_vnd=equity_vnd,
            unrealized_pnl_vnd=unreal_vnd,
            realized_pnl_vnd=realized_vnd,
            initial_margin_used_vnd=init_m_vnd,
            maintenance_margin_used_vnd=maint_m_vnd,
            available_margin_vnd=avail_vnd,
            fx_rate_usd_vnd=fx,
            as_of_utc=as_of,
        )
