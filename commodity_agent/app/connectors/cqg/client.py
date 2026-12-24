from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal
from typing import Any, Dict, List, Optional, Protocol, Sequence

from commodity_quant.market_data.models import (
    NormalizedQuote,
    VersionedInstrumentSpec,
    build_mxv_paper_catalog_v1,
    ensure_decimal,
)

from ..base.capabilities import ConnectorCapabilities
from ..base.connector import TradingConnector
from ..base.errors import (
    BLOCKED_GATE_DEFAULT_MESSAGE,
    BlockedApiGateError,
    BrokerDisconnectedError,
    BrokerRejectedError,
)
from ..base.normalized_models import (
    BrokerAccountSnapshot,
    BrokerOrderSnapshot,
    BrokerPositionSnapshot,
    OrderLifecycleState,
    OrderModifyChanges,
    OrderRequest,
)
from .mapper import (
    CqgProtobufMapper,
    decode_cqg_protobuf_frame,
    encode_cqg_protobuf_frame,
    validate_cqg_cl_order_id,
)
from .market_data import CqgMarketDataHandler
from .trading import CqgOrderRateLimiter, CqgTradingHandler


class CqgWebSocketTransport(Protocol):
    """
    Injectable async WebSocket transport interface (`wss://`) enabling offline protocol
    conformance testing without inventing fake production CQG endpoints.
    """

    async def connect(self, wss_url: str) -> None: ...
    async def close(self) -> None: ...
    async def send_bytes(self, frame: bytes) -> None: ...
    async def recv_bytes(self) -> bytes | Dict[str, Any]: ...


class CqgWebApiConnector(TradingConnector):
    """
    Honest CQG WebAPI (`wss://` + Protobuf framing) Connector Adapter.

    COMPLIANCE GATE INVARIANT:
    - Contains ZERO fake or guessed CQG production URLs.
    - Refuses unapproved or unprovisioned connections with `BlockedApiGateError` unless
      `gate_a_verified=True`, an explicit `wss://` endpoint, and an injected/approved transport
      session are supplied (plus `gate_d_approved=True` when `account_mode == 'LIVE'`).
    """

    def __init__(
        self,
        *,
        account_id: str,
        cqg_numeric_account_id: int = 10001,
        account_mode: str = "DEMO",
        wss_endpoint: Optional[str] = None,
        user_name: Optional[str] = None,
        password: Optional[str] = None,
        client_app_id: Optional[str] = None,
        gate_a_verified: bool = False,
        gate_d_approved: bool = False,
        transport: Optional[CqgWebSocketTransport] = None,
        catalog: Optional[Dict[str, VersionedInstrumentSpec]] = None,
        fx_rate_usd_vnd: Decimal = Decimal("25850"),
        rate_limiter: Optional[CqgOrderRateLimiter] = None,
    ):
        self.account_id = account_id
        self.cqg_numeric_account_id = int(cqg_numeric_account_id)
        self.account_mode = str(account_mode).upper()
        self._wss_endpoint = wss_endpoint
        self._user_name = user_name
        self._password = password
        self._client_app_id = client_app_id
        self._gate_a_verified = bool(gate_a_verified)
        self._gate_d_approved = bool(gate_d_approved)
        self._transport = transport
        self._fx_rate_usd_vnd = ensure_decimal(fx_rate_usd_vnd, "fx_rate_usd_vnd")
        self._catalog = (
            dict(catalog) if catalog is not None else build_mxv_paper_catalog_v1(self._fx_rate_usd_vnd)
        )

        self._capabilities = ConnectorCapabilities(
            provider_code="CQG_WEBAPI",
            paper_mode_only=False,
            supports_streaming_quotes=True,
            supports_order_modify=True,
            supports_partial_fills=True,
            supports_client_order_id=True,
            max_cl_order_id_bytes=64,
            max_orders_per_second_account=10,
            max_orders_per_10s_session=300,
            gate_a_verified=self._gate_a_verified,
            gate_d_approved=self._gate_d_approved,
            live_routing_enabled=(
                self._gate_a_verified and self._gate_d_approved and self.account_mode == "LIVE"
            ),
        )

        self._md_handler = CqgMarketDataHandler(
            account_scope=self.account_id,
            catalog=self._catalog,
        )
        self._trading_handler = CqgTradingHandler(
            account_id=self.account_id,
            account_mode=self.account_mode,
            catalog=self._catalog,
            fx_rate_usd_vnd=self._fx_rate_usd_vnd,
            rate_limiter=rate_limiter,
        )
        self._connected: bool = False
        self._req_seq: int = 0

        # Seed deterministic contract IDs for default catalog symbols unless overridden by SymbolResolution
        for idx, inst_id in enumerate(sorted(self._catalog.keys()), start=101):
            self._md_handler.register_contract_mapping(inst_id, idx)

    @property
    def capabilities(self) -> Dict[str, Any]:
        return self._capabilities.to_dict()

    def _next_req_id(self) -> int:
        self._req_seq += 1
        return self._req_seq

    def _enforce_compliance_gates(self) -> None:
        if not self._gate_a_verified:
            raise BlockedApiGateError(BLOCKED_GATE_DEFAULT_MESSAGE)
        if self.account_mode == "LIVE" and not self._gate_d_approved:
            raise BlockedApiGateError(BLOCKED_GATE_DEFAULT_MESSAGE)
        if (
            not self._wss_endpoint
            or not self._wss_endpoint.startswith("wss://")
            or self._transport is None
            or not self._user_name
            or not self._password
            or not self._client_app_id
        ):
            raise BlockedApiGateError(BLOCKED_GATE_DEFAULT_MESSAGE)

    def _require_connected(self) -> None:
        if not self._connected or self._transport is None:
            raise BrokerDisconnectedError("CqgWebApiConnector is not connected.")

    async def _send_and_receive(self, client_msg: Dict[str, Any]) -> Dict[str, Any]:
        assert self._transport is not None
        wire_bytes = encode_cqg_protobuf_frame(client_msg)
        await self._transport.send_bytes(wire_bytes)
        raw_reply = await self._transport.recv_bytes()
        server_msg = decode_cqg_protobuf_frame(raw_reply)
        self._ingest_server_msg(server_msg)
        return server_msg

    def _ingest_server_msg(self, server_msg: Dict[str, Any]) -> None:
        for info_rep in server_msg.get("information_reports") or []:
            self._md_handler.handle_information_report(info_rep)
        for md_item in server_msg.get("real_time_market_data") or []:
            self._md_handler.handle_realtime_market_data(md_item)
        self._trading_handler.handle_server_trade_messages(
            server_msg, self._md_handler.instrument_by_contract_id
        )

    async def connect(self) -> None:
        self._enforce_compliance_gates()
        assert self._transport is not None and self._wss_endpoint is not None
        assert self._user_name is not None and self._password is not None and self._client_app_id is not None

        await self._transport.connect(self._wss_endpoint)
        logon_msg = CqgProtobufMapper.build_logon_msg(
            user_name=self._user_name,
            password=self._password,
            client_app_id=self._client_app_id,
        )
        reply = await self._send_and_receive(logon_msg)
        logon_res = reply.get("logon_result") or {}
        # CQG LogonResult.ResultCode.SUCCESS == 0
        if int(logon_res.get("result_code", -1)) != 0:
            await self._transport.close()
            raise BrokerRejectedError(
                "CQG_LOGON_FAILED",
                str(logon_res.get("text_message") or "CQG WebAPI logon rejected."),
            )

        self._connected = True
        sub_msg = CqgProtobufMapper.build_trade_subscription(
            self._next_req_id(), self.cqg_numeric_account_id
        )
        await self._send_and_receive(sub_msg)

    async def disconnect(self) -> None:
        if self._transport is not None and self._connected:
            await self._transport.close()
        self._connected = False

    async def resolve_symbol_and_subscribe(self, instrument_id: str) -> Optional[NormalizedQuote]:
        self._require_connected()
        res_req = CqgProtobufMapper.build_symbol_resolution_request(
            self._next_req_id(), instrument_id
        )
        await self._send_and_receive(res_req)
        cid = self._md_handler.contract_id_by_instrument.get(instrument_id)
        if cid is None:
            return None
        md_sub = CqgProtobufMapper.build_market_data_subscription(self._next_req_id(), cid)
        await self._send_and_receive(md_sub)
        return self._md_handler.quotes_by_instrument.get(instrument_id)

    async def get_account_info(self) -> BrokerAccountSnapshot:
        self._require_connected()
        if self._trading_handler.latest_account_snapshot is not None:
            return self._trading_handler.latest_account_snapshot
        return BrokerAccountSnapshot(
            account_id=self.account_id,
            provider_code="CQG_WEBAPI",
            account_mode=self.account_mode,
            base_currency="VND",
            cash_balance_vnd=Decimal("0"),
            equity_vnd=Decimal("0"),
            unrealized_pnl_vnd=Decimal("0"),
            realized_pnl_vnd=Decimal("0"),
            initial_margin_used_vnd=Decimal("0"),
            maintenance_margin_used_vnd=Decimal("0"),
            available_margin_vnd=Decimal("0"),
            fx_rate_usd_vnd=self._fx_rate_usd_vnd,
            as_of_utc=datetime.now(timezone.utc),
        )

    async def get_instruments(self) -> Dict[str, VersionedInstrumentSpec]:
        self._require_connected()
        return dict(self._catalog)

    async def get_market_data(
        self, instrument_ids: Optional[Sequence[str]] = None
    ) -> Dict[str, NormalizedQuote]:
        self._require_connected()
        if instrument_ids is None:
            return dict(self._md_handler.quotes_by_instrument)
        out: Dict[str, NormalizedQuote] = {}
        for inst_id in instrument_ids:
            if inst_id not in self._md_handler.quotes_by_instrument:
                await self.resolve_symbol_and_subscribe(inst_id)
            if inst_id in self._md_handler.quotes_by_instrument:
                out[inst_id] = self._md_handler.quotes_by_instrument[inst_id]
        return out

    async def get_positions(self) -> List[BrokerPositionSnapshot]:
        self._require_connected()
        return list(self._trading_handler.positions_by_instrument.values())

    async def get_orders(self, include_working_only: bool = False) -> List[BrokerOrderSnapshot]:
        self._require_connected()
        working = {
            OrderLifecycleState.ACKNOWLEDGED.value,
            OrderLifecycleState.PARTIALLY_FILLED.value,
            OrderLifecycleState.CANCEL_PENDING.value,
        }
        all_orders = list(self._trading_handler.orders_by_cl_id.values())
        if include_working_only:
            return [o for o in all_orders if o.status in working]
        return all_orders

    async def place_order(self, order: OrderRequest) -> BrokerOrderSnapshot:
        # Validate cl_order_id <= 64B and rate limit BEFORE touching network
        self._trading_handler.preflight_order_check(order.cl_order_id)
        self._require_connected()

        if order.instrument_id not in self._catalog:
            raise BrokerRejectedError("UNKNOWN_INSTRUMENT", f"Unknown instrument {order.instrument_id}")
        spec = self._catalog[order.instrument_id]
        cid = self._md_handler.contract_id_by_instrument[order.instrument_id]

        req_msg = CqgProtobufMapper.build_new_order_request(
            request_id=self._next_req_id(),
            cqg_account_id=self.cqg_numeric_account_id,
            contract_id=cid,
            order=order,
            spec=spec,
        )
        await self._send_and_receive(req_msg)

        snap = self._trading_handler.orders_by_cl_id.get(order.cl_order_id)
        if snap is None:
            raise BrokerRejectedError(
                "MISSING_CQG_ORDER_STATUS",
                f"CQG ServerMsg did not include OrderStatus for cl_order_id={order.cl_order_id}",
            )
        if snap.status == OrderLifecycleState.REJECTED.value:
            raise BrokerRejectedError("CQG_ORDER_REJECTED", snap.reject_reason or "Rejected by CQG")
        return snap

    async def modify_order(
        self, cl_order_id_or_ext_id: str, changes: OrderModifyChanges
    ) -> BrokerOrderSnapshot:
        validate_cqg_cl_order_id(cl_order_id_or_ext_id)
        new_cl_id = validate_cqg_cl_order_id(f"{cl_order_id_or_ext_id[:58]}_M")
        self._trading_handler.preflight_order_check(new_cl_id)
        self._require_connected()

        existing = self._trading_handler.orders_by_cl_id.get(cl_order_id_or_ext_id)
        if existing is None:
            raise BrokerRejectedError("ORDER_NOT_FOUND", f"Order {cl_order_id_or_ext_id} not found.")
        spec = self._catalog[existing.instrument_id]

        req_msg = CqgProtobufMapper.build_modify_order_request(
            request_id=self._next_req_id(),
            cqg_account_id=self.cqg_numeric_account_id,
            orig_cl_order_id=existing.cl_order_id,
            new_cl_order_id=new_cl_id,
            external_order_id=existing.external_order_id,
            changes=changes,
            spec=spec,
        )
        await self._send_and_receive(req_msg)
        return self._trading_handler.orders_by_cl_id.get(new_cl_id) or self._trading_handler.orders_by_cl_id[existing.cl_order_id]

    async def cancel_order(self, cl_order_id_or_ext_id: str) -> BrokerOrderSnapshot:
        validate_cqg_cl_order_id(cl_order_id_or_ext_id)
        cancel_cl_id = validate_cqg_cl_order_id(f"{cl_order_id_or_ext_id[:58]}_C")
        self._trading_handler.preflight_order_check(cancel_cl_id)
        self._require_connected()

        existing = self._trading_handler.orders_by_cl_id.get(cl_order_id_or_ext_id)
        if existing is None:
            raise BrokerRejectedError("ORDER_NOT_FOUND", f"Order {cl_order_id_or_ext_id} not found.")

        req_msg = CqgProtobufMapper.build_cancel_order_request(
            request_id=self._next_req_id(),
            cqg_account_id=self.cqg_numeric_account_id,
            orig_cl_order_id=existing.cl_order_id,
            cancel_cl_order_id=cancel_cl_id,
            external_order_id=existing.external_order_id,
        )
        await self._send_and_receive(req_msg)
        return self._trading_handler.orders_by_cl_id.get(existing.cl_order_id, existing)
