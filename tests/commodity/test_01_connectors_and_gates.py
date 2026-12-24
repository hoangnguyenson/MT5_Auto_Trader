from __future__ import annotations

from collections import deque
from datetime import datetime, timezone
from decimal import Decimal
import json
import unittest

from commodity_agent.app.connectors import (
    BlockedApiGateError,
    BrokerRejectedError,
    ClientRateLimitExceededError,
    CqgOrderRateLimiter,
    CqgWebApiConnector,
    MemberGatewayConnector,
    OrderLifecycleState,
    OrderModifyChanges,
    OrderRequest,
    OrderSide,
    OrderType,
    PaperSimConnector,
)
from commodity_agent.app.connectors.cqg import (
    decode_cqg_protobuf_frame,
    encode_cqg_protobuf_frame,
)
from commodity_agent.app.connectors.member_gateway import MemberGatewayCredentials
from commodity_quant.market_data import build_mxv_paper_catalog_v1


class _MockCqgDemoWebSocketTransport:
    """
    Deterministic mock WebSocket transport exchanging binary Protobuf CQG WebAPI frames
    for offline protocol conformance testing.
    """

    def __init__(self) -> None:
        self.connected_url: str | None = None
        self.closed: bool = False
        self.sent_messages: list[dict] = []
        self._reply_queue: deque[bytes] = deque()

    def queue_server_msg(self, server_msg: dict) -> None:
        self._reply_queue.append(encode_cqg_protobuf_frame(server_msg))

    async def connect(self, wss_url: str) -> None:
        self.connected_url = wss_url

    async def close(self) -> None:
        self.closed = True

    async def send_bytes(self, frame: bytes) -> None:
        self.sent_messages.append(decode_cqg_protobuf_frame(frame))

    async def recv_bytes(self) -> bytes:
        return self._reply_queue.popleft()


class _MockMemberGatewayTransport:
    def __init__(self) -> None:
        self.connected_url: str | None = None
        self.sent_frames: list[dict] = []
        self._replies: deque[str] = deque()

    def queue_reply(self, payload: dict) -> None:
        self._replies.append(json.dumps(payload))

    async def connect(self, endpoint_url: str) -> None:
        self.connected_url = endpoint_url

    async def close(self) -> None:
        pass

    async def send_json(self, raw_json: str) -> None:
        self.sent_frames.append(json.loads(raw_json))

    async def recv_json(self) -> str:
        return self._replies.popleft()


class Test01ConnectorsAndGates(unittest.IsolatedAsyncioTestCase):
    async def test_paper_sim_connector_orders_margins_partial_fills_and_bust(self) -> None:
        conn = PaperSimConnector(
            account_id="MXV-PAPER-T01",
            initial_cash_vnd=Decimal("300000000"),
            fx_rate_usd_vnd=Decimal("25850"),
            slippage_ticks=1,
        )
        self.assertTrue(conn.capabilities["paper_mode_only"])
        await conn.connect()

        instruments = await conn.get_instruments()
        self.assertEqual(set(instruments.keys()), {"SI5COH27", "SILH27", "XCH27", "XBH27"})

        # 1. MARKET BUY on Silver Nano (SI5COH27): ask=30.505 + 1 tick slippage (0.005) = 30.510
        conn.inject_quote("SI5COH27", bid=Decimal("30.500"), ask=Decimal("30.505"))
        ord_nano = OrderRequest(
            account_id="MXV-PAPER-T01",
            instrument_id="SI5COH27",
            cl_order_id="CL_NANO_001",
            idempotency_key="IDEM_NANO_001",
            side=OrderSide.BUY.value,
            order_type=OrderType.MARKET.value,
            qty_lots=2,
        )
        snap_nano = await conn.place_order(ord_nano)
        self.assertEqual(snap_nano.status, OrderLifecycleState.FILLED.value)
        self.assertEqual(snap_nano.avg_fill_price, Decimal("30.510"))

        acct_after_nano = await conn.get_account_info()
        # 2 lots * 95,000 VND fee = 190,000 VND deducted from cash
        self.assertEqual(acct_after_nano.cash_balance_vnd, Decimal("299810000"))
        # 2 lots * 10,857,000 VND MXV 120% initial margin = 21,714,000 VND
        self.assertEqual(acct_after_nano.initial_margin_used_vnd, Decimal("21714000"))

        # 2. Non-tick-aligned LIMIT order on XC Mini Corn (tick=0.125) must reject
        bad_xc = OrderRequest(
            account_id="MXV-PAPER-T01",
            instrument_id="XCH27",
            cl_order_id="CL_XC_BAD",
            idempotency_key="IDEM_XC_BAD",
            side=OrderSide.BUY.value,
            order_type=OrderType.LIMIT.value,
            qty_lots=1,
            limit_price=Decimal("450.100"),
        )
        with self.assertRaises(BrokerRejectedError) as ctx:
            await conn.place_order(bad_xc)
        self.assertEqual(ctx.exception.reason_code, "NON_TICK_ALIGNED_PRICE")

        # 3. Working LIMIT order + Modify + Fill on XCH27 & XBH27
        conn.inject_quote("XCH27", bid=Decimal("450.000"), ask=Decimal("450.250"))
        lmt_xc = OrderRequest(
            account_id="MXV-PAPER-T01",
            instrument_id="XCH27",
            cl_order_id="CL_XC_LMT_1",
            idempotency_key="IDEM_XC_LMT_1",
            side=OrderSide.BUY.value,
            order_type=OrderType.LIMIT.value,
            qty_lots=1,
            limit_price=Decimal("449.750"),
        )
        snap_xc = await conn.place_order(lmt_xc)
        self.assertEqual(snap_xc.status, OrderLifecycleState.ACKNOWLEDGED.value)

        mod_xc = await conn.modify_order(
            "CL_XC_LMT_1", OrderModifyChanges(new_limit_price=Decimal("450.000"))
        )
        self.assertEqual(mod_xc.limit_price, Decimal("450.000"))
        conn.inject_quote("XCH27", bid=Decimal("449.875"), ask=Decimal("450.000"))
        orders_now = {o.cl_order_id: o for o in await conn.get_orders()}
        self.assertEqual(orders_now["CL_XC_LMT_1"].status, OrderLifecycleState.FILLED.value)

        # 4. Partial fill simulation + Trade Bust on XB Mini Soybean
        conn.configure_partial_fill("CL_XB_PARTIAL", first_fill_qty_lots=1)
        ord_xb = OrderRequest(
            account_id="MXV-PAPER-T01",
            instrument_id="XBH27",
            cl_order_id="CL_XB_PARTIAL",
            idempotency_key="IDEM_XB_PARTIAL",
            side=OrderSide.SELL.value,
            order_type=OrderType.MARKET.value,
            qty_lots=3,
        )
        snap_xb = await conn.place_order(ord_xb)
        self.assertEqual(snap_xb.status, OrderLifecycleState.PARTIALLY_FILLED.value)
        self.assertEqual(snap_xb.filled_qty_lots, 1)
        self.assertEqual(snap_xb.remaining_qty_lots, 2)

        completed_xb = conn.complete_remaining_fill("CL_XB_PARTIAL")
        self.assertEqual(completed_xb.status, OrderLifecycleState.FILLED.value)
        self.assertEqual(completed_xb.filled_qty_lots, 3)

        xb_fills = await conn.get_fills("CL_XB_PARTIAL")
        self.assertEqual(len(xb_fills), 2)
        conn.bust_fill(xb_fills[1].fill_id)
        positions_by_inst = {p.instrument_id: p for p in await conn.get_positions()}
        self.assertEqual(positions_by_inst["XBH27"].net_qty_lots, 1)

        await conn.disconnect()

    async def test_cqg_cl_order_id_limit_rate_limiter_and_blocked_gates(self) -> None:
        # 1. Unapproved CQG connector (no endpoint / Gate A=False) MUST raise BlockedApiGateError
        unapproved_cqg = CqgWebApiConnector(account_id="CQG-LIVE-01", account_mode="LIVE")
        with self.assertRaises(BlockedApiGateError) as gate_err:
            await unapproved_cqg.connect()
        self.assertIn("Compliance Gates A & D approval required", str(gate_err.exception))

        # 2. LIVE mode with Gate A=True but Gate D=False MUST still raise BlockedApiGateError
        mock_ws_blocked = _MockCqgDemoWebSocketTransport()
        half_gated_cqg = CqgWebApiConnector(
            account_id="CQG-LIVE-01",
            account_mode="LIVE",
            wss_endpoint="wss://demo-injected.local/cqg",
            user_name="demo_u",
            password="demo_p",
            client_app_id="cmdty_test",
            gate_a_verified=True,
            gate_d_approved=False,
            transport=mock_ws_blocked,
        )
        with self.assertRaises(BlockedApiGateError):
            await half_gated_cqg.connect()

        # 3. cl_order_id > 64 bytes MUST fail validation
        with self.assertRaises(ValueError):
            OrderRequest(
                account_id="CQG-DEMO-01",
                instrument_id="SI5COH27",
                cl_order_id="X" * 65,
                idempotency_key="IDEM_TOO_LONG",
                side="BUY",
                order_type="MARKET",
                qty_lots=1,
            )

        # 4. CQG sliding-window local client rate limiter (10 orders/s/account)
        fake_clock = [100.0]
        limiter = CqgOrderRateLimiter(
            max_per_sec_account=10,
            max_per_10s_session=300,
            monotonic_fn=lambda: fake_clock[0],
        )
        for _ in range(10):
            limiter.check_and_record("ACCT_A")
        with self.assertRaises(ClientRateLimitExceededError):
            limiter.check_and_record("ACCT_A")

        # Advance 1.05s -> window clears and allows again
        fake_clock[0] = 101.05
        limiter.check_and_record("ACCT_A")

        # 5. Session-wide 300 orders / 10s ceiling across multiple accounts
        sess_limiter = CqgOrderRateLimiter(
            max_per_sec_account=1000,
            max_per_10s_session=5,
            monotonic_fn=lambda: fake_clock[0],
        )
        for idx in range(5):
            sess_limiter.check_and_record(f"ACCT_{idx}")
        with self.assertRaises(ClientRateLimitExceededError) as sess_err:
            sess_limiter.check_and_record("ACCT_99")
        self.assertEqual(sess_err.exception.scope, "CQG_SESSION_10S_LIMIT")

    async def test_cqg_and_member_gateway_succeed_on_mocked_demo_websocket_frames(self) -> None:
        # 1. CQG Demo session with injected mock Protobuf WebSocket frames
        ws = _MockCqgDemoWebSocketTransport()
        catalog = build_mxv_paper_catalog_v1()
        cqg = CqgWebApiConnector(
            account_id="CQG-DEMO-99",
            cqg_numeric_account_id=7788,
            account_mode="DEMO",
            wss_endpoint="wss://conformance-mock.local/webapi",
            user_name="conformance_user",
            password="conformance_password",
            client_app_id="mxv_cmdty_conformance",
            gate_a_verified=True,
            gate_d_approved=False,
            transport=ws,
            catalog=catalog,
        )

        # Queue LogonResult (SUCCESS=0) + initial TradeSubscription snapshot
        ws.queue_server_msg({"logon_result": {"result_code": 0, "base_time": "2026-12-23T10:00:00Z"}})
        ws.queue_server_msg(
            {
                "account_summary_statuses": [
                    {
                        "currency": "VND",
                        "cash_balance": "240000000",
                        "ote": "0",
                        "profit_loss": "0",
                        "initial_margin": "0",
                        "maintenance_margin": "0",
                        "timestamp_utc": "2026-12-23T10:00:01Z",
                    }
                ]
            }
        )
        await cqg.connect()
        acct = await cqg.get_account_info()
        self.assertEqual(acct.equity_vnd, Decimal("240000000"))

        # Queue SymbolResolution + RealTimeMarketData for SI5COH27 (tick=0.005 -> 30.500 = 6100)
        ws.queue_server_msg(
            {
                "information_reports": [
                    {
                        "symbol_resolution_report": {
                            "symbol": "SI5COH27",
                            "contract_metadata": {
                                "instrument_id": "SI5COH27",
                                "contract_id": 501,
                            },
                        }
                    }
                ]
            }
        )
        ws.queue_server_msg(
            {
                "real_time_market_data": [
                    {
                        "contract_id": 501,
                        "scaled_bid_price": 6100,
                        "scaled_ask_price": 6101,
                        "scaled_last_price": 6100,
                        "volume": "25",
                        "sequence_number": 10,
                        "timestamp_utc": "2026-12-23T10:00:02Z",
                    }
                ]
            }
        )
        md = await cqg.get_market_data(["SI5COH27"])
        self.assertEqual(md["SI5COH27"].bid, Decimal("30.500"))
        self.assertEqual(md["SI5COH27"].ask, Decimal("30.505"))

        # Queue CQG OrderStatus FILLED (status=8)
        ws.queue_server_msg(
            {
                "order_statuses": [
                    {
                        "contract_id": 501,
                        "cl_order_id": "CQG_CL_01",
                        "order_id": "CQG_EXT_9001",
                        "side": 1,
                        "order_type": 2,
                        "qty": 2,
                        "fill_qty": 2,
                        "remaining_qty": 0,
                        "status": 8,
                        "scaled_limit_price": 6101,
                        "scaled_avg_fill_price": 6101,
                        "status_utc_timestamp": "2026-12-23T10:00:03Z",
                    }
                ]
            }
        )
        req = OrderRequest(
            account_id="CQG-DEMO-99",
            instrument_id="SI5COH27",
            cl_order_id="CQG_CL_01",
            idempotency_key="CQG_IDEM_01",
            side="BUY",
            order_type="LIMIT",
            qty_lots=2,
            limit_price=Decimal("30.505"),
        )
        ord_snap = await cqg.place_order(req)
        self.assertEqual(ord_snap.status, OrderLifecycleState.FILLED.value)
        self.assertEqual(ord_snap.avg_fill_price, Decimal("30.505"))
        await cqg.disconnect()

        # 2. MemberGatewayConnector: unapproved raises BlockedApiGateError; mocked demo succeeds
        unapproved_mgw = MemberGatewayConnector(account_id="MGW-01")
        with self.assertRaises(BlockedApiGateError):
            await unapproved_mgw.connect()

        mgw_tr = _MockMemberGatewayTransport()
        mgw = MemberGatewayConnector(
            account_id="MGW-DEMO-01",
            account_mode="DEMO",
            endpoint_url="wss://member-conformance.local/ws",
            credentials=MemberGatewayCredentials(
                member_code="MXV099",
                account_id="MGW-DEMO-01",
                api_key="demo_key",
                member_token="demo_tok",
            ),
            gate_a_verified=True,
            gate_d_approved=False,
            transport=mgw_tr,
        )
        mgw_tr.queue_reply({"authenticated": True})
        await mgw.connect()

        mgw_tr.queue_reply(
            {
                "order": {
                    "cl_order_id": "MGW_CL_1",
                    "external_order_id": "MGW_EXT_1",
                    "instrument_id": "SI5COH27",
                    "side": "BUY",
                    "order_type": "MARKET",
                    "qty_lots": 1,
                    "filled_qty_lots": 1,
                    "remaining_qty_lots": 0,
                    "status": "FILLED",
                    "avg_fill_price": "30.505",
                    "updated_at_utc": datetime(2026, 12, 23, 10, 0, tzinfo=timezone.utc).isoformat(),
                }
            }
        )
        mgw_ord = await mgw.place_order(
            OrderRequest(
                account_id="MGW-DEMO-01",
                instrument_id="SI5COH27",
                cl_order_id="MGW_CL_1",
                idempotency_key="MGW_IDEM_1",
                side="BUY",
                order_type="MARKET",
                qty_lots=1,
            )
        )
        self.assertEqual(mgw_ord.status, "FILLED")
        self.assertEqual(mgw_ord.avg_fill_price, Decimal("30.505"))
        await mgw.disconnect()


if __name__ == "__main__":
    unittest.main()
