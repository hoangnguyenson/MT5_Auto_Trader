from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal
import json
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
from .auth import MemberGatewayCredentials, build_member_auth_handshake
from .mapper import MemberGatewayMapper
from .market_data import MemberMarketDataAdapter
from .trading import MemberTradingAdapter


class MemberGatewayTransport(Protocol):
    async def connect(self, endpoint_url: str) -> None: ...
    async def close(self) -> None: ...
    async def send_json(self, raw_json: str) -> None: ...
    async def recv_json(self) -> str | Dict[str, Any]: ...


class MemberGatewayConnector(TradingConnector):
    """
    Pluggable MXV Trading Member REST/WS Gateway Adapter.

    COMPLIANCE GATE INVARIANT:
    - Zero fake or guessed MXV Member production URLs.
    - Explicitly raises `BlockedApiGateError` unless `gate_a_verified=True`,
      `gate_d_approved=True` (when `LIVE`), verified credentials, TLS endpoint (`wss://`/`https://`),
      and an injected transport are provisioned.
    """

    def __init__(
        self,
        *,
        account_id: str,
        account_mode: str = "DEMO",
        endpoint_url: Optional[str] = None,
        credentials: Optional[MemberGatewayCredentials] = None,
        gate_a_verified: bool = False,
        gate_d_approved: bool = False,
        transport: Optional[MemberGatewayTransport] = None,
        catalog: Optional[Dict[str, VersionedInstrumentSpec]] = None,
        fx_rate_usd_vnd: Decimal = Decimal("25850"),
    ):
        self.account_id = account_id
        self.account_mode = str(account_mode).upper()
        self._endpoint_url = endpoint_url
        self._credentials = credentials
        self._gate_a_verified = bool(gate_a_verified)
        self._gate_d_approved = bool(gate_d_approved)
        self._transport = transport
        self._fx_rate_usd_vnd = ensure_decimal(fx_rate_usd_vnd, "fx_rate_usd_vnd")
        self._catalog = (
            dict(catalog) if catalog is not None else build_mxv_paper_catalog_v1(self._fx_rate_usd_vnd)
        )

        self._capabilities = ConnectorCapabilities(
            provider_code="MXV_MEMBER_GW",
            paper_mode_only=False,
            supports_streaming_quotes=True,
            supports_order_modify=True,
            supports_partial_fills=True,
            supports_client_order_id=True,
            max_cl_order_id_bytes=64,
            max_orders_per_second_account=10,
            max_orders_per_10s_session=100,
            gate_a_verified=self._gate_a_verified,
            gate_d_approved=self._gate_d_approved,
            live_routing_enabled=(
                self._gate_a_verified and self._gate_d_approved and self.account_mode == "LIVE"
            ),
        )
        self._md = MemberMarketDataAdapter(self.account_id, self._catalog)
        self._trading = MemberTradingAdapter(self.account_id, self.account_mode, self._fx_rate_usd_vnd)
        self._connected = False

    @property
    def capabilities(self) -> Dict[str, Any]:
        return self._capabilities.to_dict()

    def _enforce_gates(self) -> None:
        if not self._gate_a_verified:
            raise BlockedApiGateError(BLOCKED_GATE_DEFAULT_MESSAGE)
        if self.account_mode == "LIVE" and not self._gate_d_approved:
            raise BlockedApiGateError(BLOCKED_GATE_DEFAULT_MESSAGE)
        if (
            not self._endpoint_url
            or not (
                self._endpoint_url.startswith("wss://")
                or self._endpoint_url.startswith("https://")
            )
            or self._transport is None
            or self._credentials is None
        ):
            raise BlockedApiGateError(BLOCKED_GATE_DEFAULT_MESSAGE)

    def _require_connected(self) -> None:
        if not self._connected or self._transport is None:
            raise BrokerDisconnectedError("MemberGatewayConnector is not connected.")

    async def _exchange_frame(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        assert self._transport is not None
        await self._transport.send_json(json.dumps(payload, separators=(",", ":")))
        raw = await self._transport.recv_json()
        parsed = dict(raw) if isinstance(raw, dict) else json.loads(raw)
        if "quotes" in parsed and isinstance(parsed["quotes"], list):
            self._md.ingest_quotes_payload(parsed["quotes"])
        self._trading.ingest_frame(parsed)
        return parsed

    async def connect(self) -> None:
        self._enforce_gates()
        assert self._transport is not None and self._endpoint_url is not None
        auth_msg = build_member_auth_handshake(self._credentials)
        await self._transport.connect(self._endpoint_url)
        reply = await self._exchange_frame(auth_msg)
        if not reply.get("authenticated", False):
            await self._transport.close()
            raise BrokerRejectedError("MEMBER_AUTH_REJECTED", "Member gateway rejected authentication.")
        self._connected = True

    async def disconnect(self) -> None:
        if self._transport is not None and self._connected:
            await self._transport.close()
        self._connected = False

    async def get_account_info(self) -> BrokerAccountSnapshot:
        self._require_connected()
        if self._trading.account_snapshot is not None:
            return self._trading.account_snapshot
        await self._exchange_frame({"op": "GET_ACCOUNT", "account_id": self.account_id})
        if self._trading.account_snapshot is not None:
            return self._trading.account_snapshot
        return BrokerAccountSnapshot(
            account_id=self.account_id,
            provider_code="MXV_MEMBER_GW",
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
        if instrument_ids is not None:
            missing = [i for i in instrument_ids if i not in self._md.quotes]
            if missing:
                await self._exchange_frame({"op": "GET_QUOTES", "instrument_ids": missing})
            return {i: self._md.quotes[i] for i in instrument_ids if i in self._md.quotes}
        return dict(self._md.quotes)

    async def get_positions(self) -> List[BrokerPositionSnapshot]:
        self._require_connected()
        return list(self._trading.positions_by_inst.values())

    async def get_orders(self, include_working_only: bool = False) -> List[BrokerOrderSnapshot]:
        self._require_connected()
        working = {
            OrderLifecycleState.ACKNOWLEDGED.value,
            OrderLifecycleState.PARTIALLY_FILLED.value,
        }
        items = list(self._trading.orders_by_cl_id.values())
        return [o for o in items if o.status in working] if include_working_only else items

    async def place_order(self, order: OrderRequest) -> BrokerOrderSnapshot:
        self._require_connected()
        reply = await self._exchange_frame(MemberGatewayMapper.map_order_to_wire(order))
        snap = self._trading.orders_by_cl_id.get(order.cl_order_id)
        if snap is None:
            raise BrokerRejectedError(
                "MISSING_MEMBER_ORDER_ACK",
                str(reply.get("error") or "Member gateway did not return order snapshot."),
            )
        return snap

    async def modify_order(
        self, cl_order_id_or_ext_id: str, changes: OrderModifyChanges
    ) -> BrokerOrderSnapshot:
        self._require_connected()
        await self._exchange_frame(
            MemberGatewayMapper.map_modify_to_wire(self.account_id, cl_order_id_or_ext_id, changes)
        )
        snap = self._trading.orders_by_cl_id.get(cl_order_id_or_ext_id)
        if snap is None:
            raise BrokerRejectedError("ORDER_NOT_FOUND", f"Order {cl_order_id_or_ext_id} not found.")
        return snap

    async def cancel_order(self, cl_order_id_or_ext_id: str) -> BrokerOrderSnapshot:
        self._require_connected()
        await self._exchange_frame(
            MemberGatewayMapper.map_cancel_to_wire(self.account_id, cl_order_id_or_ext_id)
        )
        snap = self._trading.orders_by_cl_id.get(cl_order_id_or_ext_id)
        if snap is None:
            raise BrokerRejectedError("ORDER_NOT_FOUND", f"Order {cl_order_id_or_ext_id} not found.")
        return snap
