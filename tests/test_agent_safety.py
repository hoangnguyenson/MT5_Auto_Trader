import base64
from collections import namedtuple
import datetime
import json
import os
import tempfile
import unittest

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from agent.cloud_client import AgentJobDispatcher, CloudApiHttpError, SignedAgentCloudClient
from agent.dpapi_store import DPAPICredentialVault, sanitize_config_for_disk_or_cloud
from agent.engine_adapter import (
    DEAL_ENTRY_IN,
    ORDER_FILLING_FOK,
    ORDER_FILLING_IOC,
    ORDER_FILLING_RETURN,
    ORDER_TYPE_BUY,
    POSITION_TYPE_BUY,
    SafeMT5OrderGateway,
    TRADE_ACTION_DEAL,
    TRADE_ACTION_SLTP,
    TRADE_RETCODE_DONE,
    TRADE_RETCODE_INVALID_FILL,
    TRADE_RETCODE_TIMEOUT,
    install_engine_safety_hooks,
)
from agent.lease_verifier import EntitlementLeaseVerifier
from agent.local_state import AgentLocalStateStore
from agent.risk_guard import IndependentRiskGuard

MockAccount = namedtuple("MockAccount", ["login", "server", "trade_mode", "balance", "equity"])
MockTick = namedtuple("MockTick", ["bid", "ask", "time", "time_msc"])
MockOrderResult = namedtuple("MockOrderResult", ["retcode", "order", "deal", "comment"])
MockPosition = namedtuple(
    "MockPosition",
    ["ticket", "symbol", "type", "volume", "price_open", "magic", "time", "time_msc", "comment"],
)
MockWorkingOrder = namedtuple(
    "MockWorkingOrder",
    ["ticket", "symbol", "type", "volume_initial", "magic", "time_setup", "time_setup_msc", "comment"],
)
MockHistDeal = namedtuple(
    "MockHistDeal",
    ["ticket", "order", "position_id", "symbol", "type", "entry", "volume", "magic", "time", "time_msc", "comment"],
)
MockHistOrder = namedtuple(
    "MockHistOrder",
    ["ticket", "symbol", "type", "state", "volume_initial", "magic", "time_setup", "time_setup_msc", "comment"],
)


def _b64url_encode(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def mint_test_server_lease(
    server_priv: Ed25519PrivateKey,
    *,
    device_id: str,
    can_execute: bool = True,
    allow_real: bool = True,
    max_lot: str = "0.50",
    lease_ttl_sec: int = 900,
    offline_grace_sec: int = 7200,
) -> dict:
    now = datetime.datetime.now(datetime.timezone.utc)
    payload = {
        "leaseId": "01900000-0000-7000-8000-000000000001",
        "iss": "apex-sniper-saas",
        "userId": "01900000-0000-7000-8000-000000000010",
        "licenseId": "01900000-0000-7000-8000-000000000020",
        "licenseCode": "APEX-TEST-0001-9999",
        "deviceId": device_id,
        "entitlementVersion": 3,
        "effectiveStatus": "ACTIVE_PAID" if can_execute else "RESTRICTED_EXPIRED",
        "canExecuteNewTrades": can_execute,
        "allowDemoMt5": True,
        "allowRealMt5": allow_real,
        "maxDemoMt5Accounts": 1,
        "maxRealMt5Accounts": 1,
        "maxActivatedDevices": 1,
        "maxExecutionAgents": 1,
        "maxLotSize": max_lot,
        "allowedStrategies": ["TREND_PULLBACK_EMA", "SCALP_EMA_RIBBON_M5"],
        "allowedCategories": ["FOREX", "GOLD"],
        "allowAi18d": False,
        "allowPropFirmShield": False,
        "issuedAt": now.isoformat().replace("+00:00", "Z"),
        "leaseExpiresAt": (now + datetime.timedelta(seconds=lease_ttl_sec))
        .isoformat()
        .replace("+00:00", "Z"),
        "offlineGraceExpiresAt": (now + datetime.timedelta(seconds=offline_grace_sec))
        .isoformat()
        .replace("+00:00", "Z"),
    }
    payload_b64 = _b64url_encode(json.dumps(payload, separators=(",", ":")).encode("utf-8"))
    sig_b64 = _b64url_encode(server_priv.sign(f"APEX-LEASE-V1.{payload_b64}".encode("utf-8")))
    return {
        "kid": "test-server-ed25519",
        "alg": "EdDSA",
        "payloadBase64Url": payload_b64,
        "signatureBase64Url": sig_b64,
        "payload": payload,
    }


class MockMT5Module:
    """100% in-memory mocked MetaTrader5 module — NEVER submits real-money broker trades."""

    def __init__(self):
        self.now_msc = 1_765_000_000_000
        self.account = MockAccount(99112233, "Exness-MT5Real9", 2, 5000.0, 5000.0)
        self.positions = []
        self.working_orders = []
        self.history_deals = []
        self.history_orders = []
        self.order_send_calls = []
        self.scripted_responses = []

    def account_info(self):
        return self.account

    def symbol_info_tick(self, _symbol: str):
        return MockTick(2650.10, 2650.25, self.now_msc // 1000, self.now_msc)

    def positions_get(self, symbol=None):
        if symbol is None:
            return list(self.positions)
        return [p for p in self.positions if p.symbol == symbol]

    def orders_get(self, symbol=None):
        if symbol is None:
            return list(self.working_orders)
        return [o for o in self.working_orders if o.symbol == symbol]

    def history_deals_get(self, _dt_from, _dt_to):
        return list(self.history_deals)

    def history_orders_get(self, _dt_from, _dt_to):
        return list(self.history_orders)

    def order_send(self, request: dict):
        self.order_send_calls.append(dict(request))
        if self.scripted_responses:
            nxt = self.scripted_responses.pop(0)
            if isinstance(nxt, Exception):
                raise nxt
            return nxt
        return MockOrderResult(TRADE_RETCODE_DONE, 880001, 770001, request.get("comment", ""))


class DummyConfig:
    magic_number = 202609


class DummySignal:
    def __init__(self, symbol="XAUUSD", entry_tf="M15", direction="BUY"):
        self.symbol = symbol
        self.entry_tf = entry_tf
        self.direction = direction


class DummyEngineSimulatingExecuteSignalLoop:
    """
    Replicates `MT5TradingEngine.execute_signal()`'s multi-filling (`FOK -> IOC -> RETURN`)
    `mt5.order_send` retry loop (`mt5_engine.py:1156-1188`) against `MockMT5Module`.
    """

    def __init__(self, mt5_mod: MockMT5Module, volume: float = 0.25):
        self.mt5 = mt5_mod
        self.config = DummyConfig()
        self.volume = volume
        self.last_trade_time = {}
        self.last_entry_candle_time = {}

    def execute_signal(self, sig: DummySignal, lot_override=None) -> bool:
        lot = float(lot_override if lot_override is not None else self.volume)
        result = None
        for fill_mode in (ORDER_FILLING_FOK, ORDER_FILLING_IOC, ORDER_FILLING_RETURN):
            req = {
                "action": TRADE_ACTION_DEAL,
                "symbol": sig.symbol,
                "volume": lot,
                "type": ORDER_TYPE_BUY,
                "price": 2650.25,
                "sl": 2645.0,
                "tp": 2660.0,
                "magic": self.config.magic_number,
                "comment": "AI_M15_85",
                "type_filling": fill_mode,
            }
            result = self.mt5.order_send(req)
            if result is not None and result.retcode == TRADE_RETCODE_DONE:
                return True
        return False

    def close_all_positions(self, reason: str = ""):
        raise AssertionError("Original close_all_positions should be overridden by safety hook")


class TestCustomerSideAgentSafety(unittest.TestCase):
    def setUp(self):
        self.tmp_dir = tempfile.TemporaryDirectory()
        self.device_id = "01900000-0000-7000-8000-000000000099"
        self.server_priv = Ed25519PrivateKey.generate()
        self.server_pub_pem = (
            self.server_priv.public_key()
            .public_bytes(
                encoding=serialization.Encoding.PEM,
                format=serialization.PublicFormat.SubjectPublicKeyInfo,
            )
            .decode("utf-8")
        )
        self.state_store = AgentLocalStateStore(
            os.path.join(self.tmp_dir.name, "agent_state.db")
        )
        self.lease_verifier = EntitlementLeaseVerifier(self.server_pub_pem, self.device_id)
        self.lease_verifier.verify_and_install_lease(
            mint_test_server_lease(self.server_priv, device_id=self.device_id)
        )
        self.risk_guard = IndependentRiskGuard(
            state_store=self.state_store,
            lease_verifier=self.lease_verifier,
            max_lot_size=1.0,
            max_open_positions=2,
            max_total_exposure_lots=1.0,
            max_daily_loss_pct=4.0,
            max_overall_dd_pct=8.0,
        )
        self.mock_mt5 = MockMT5Module()
        self.gateway = SafeMT5OrderGateway(
            mt5_module=self.mock_mt5,
            state_store=self.state_store,
            risk_guard=self.risk_guard,
        )

    def tearDown(self):
        self.gateway.uninstall_order_send_hook()
        self.state_store.close()
        self.tmp_dir.cleanup()

    def test_01_windows_dpapi_vault_encrypts_secrets_and_strips_mt5_passwords(self):
        vault_path = os.path.join(self.tmp_dir.name, "device_credentials.dpapi")
        vault = DPAPICredentialVault(vault_path)
        _, pub_pem, fp = vault.get_or_create_device_ed25519_keypair()
        self.assertEqual(len(fp), 64)
        self.assertIn("BEGIN PUBLIC KEY", pub_pem)

        secret_rt = "SUPER_SENSITIVE_REFRESH_TOKEN_VALUE_998877"
        vault.save_device_session(
            device_id=self.device_id,
            agent_id="01900000-0000-7000-8000-000000000088",
            license_id="01900000-0000-7000-8000-000000000077",
            access_token="ACCESS_JWT_123",
            refresh_token=secret_rt,
        )

        # Raw DPAPI ciphertext on disk MUST NOT contain plaintext PEM or refresh token!
        with open(vault_path, "rb") as rf:
            raw_on_disk = rf.read()
        self.assertNotIn(b"PRIVATE KEY", raw_on_disk)
        self.assertNotIn(secret_rt.encode("utf-8"), raw_on_disk)

        loaded = vault.load_device_session()
        self.assertEqual(loaded["device_refresh_token"], secret_rt)

        vault.wipe_session_tokens()
        wiped = vault.load_device_session()
        self.assertIsNone(wiped["device_refresh_token"])

        cleaned_cfg = sanitize_config_for_disk_or_cloud(
            {
                "mt5_login": 99112233,
                "mt5_password": "TopSecretBrokerPassword!",
                "nested": {"investor_password": "Hidden!", "symbol": "XAUUSD"},
            }
        )
        self.assertNotIn("mt5_password", cleaned_cfg)
        self.assertNotIn("investor_password", cleaned_cfg["nested"])
        self.assertEqual(cleaned_cfg["nested"]["symbol"], "XAUUSD")

    def test_02_ed25519_lease_verifier_caps_offline_grace_and_never_force_closes_on_disconnect(self):
        # 1. Tampered signature rejected
        bad_bundle = mint_test_server_lease(self.server_priv, device_id=self.device_id)
        bad_bundle["signatureBase64Url"] = _b64url_encode(b"\x01" * 64)
        with self.assertRaises(ValueError):
            self.lease_verifier.verify_and_install_lease(bad_bundle)

        # 2. Cross-device lease replay rejected
        other_dev_bundle = mint_test_server_lease(
            self.server_priv, device_id="01900000-0000-7000-8000-111111111111"
        )
        with self.assertRaises(ValueError):
            self.lease_verifier.verify_and_install_lease(other_dev_bundle)

        # 3. Even if offlineGraceExpiresAt were set to +24h, verifier caps it strictly at issuedAt + 2h!
        over_grace = mint_test_server_lease(
            self.server_priv, device_id=self.device_id, offline_grace_sec=86_400
        )
        verified = self.lease_verifier.verify_and_install_lease(over_grace)
        self.assertLessEqual(
            (verified.offline_grace_expires_at - verified.issued_at).total_seconds(),
            7200.0,
        )

        # Within 2h offline window -> allowed; after 2h + 10s offline -> blocked!
        ok_1h, _ = self.lease_verifier.can_open_new_trades(
            cloud_online=False,
            is_real_account=True,
            now_utc=verified.issued_at + datetime.timedelta(hours=1),
        )
        self.assertTrue(ok_1h)

        ok_3h, reason_3h = self.lease_verifier.can_open_new_trades(
            cloud_online=False,
            is_real_account=True,
            now_utc=verified.issued_at + datetime.timedelta(hours=2, seconds=10),
        )
        self.assertFalse(ok_3h)
        self.assertEqual(reason_3h, "OFFLINE_GRACE_WINDOW_EXPIRED")

        # Cloud outage policy NEVER force-closes open customer positions!
        self.assertEqual(
            self.lease_verifier.cloud_disconnect_open_position_action(),
            "PROTECT_EXISTING_POSITIONS_DO_NOT_FORCE_CLOSE",
        )

    def test_03_independent_risk_guard_enforces_lot_cap_drawdown_idempotency_and_kill_switch(self):
        engine = DummyEngineSimulatingExecuteSignalLoop(self.mock_mt5, volume=0.80)
        install_engine_safety_hooks(
            engine=engine, gateway=self.gateway, state_store=self.state_store
        )

        # Lease maxLotSize is 0.50 -> 0.80 lot entry is blocked BEFORE touching raw mt5.order_send!
        ok_over_lot = engine.execute_signal(DummySignal("XAUUSD"), lot_override=0.80)
        self.assertFalse(ok_over_lot)
        self.assertEqual(len(self.mock_mt5.order_send_calls), 0)

        # Valid 0.25 lot entry passes RiskGuard, injects `AURA_<18hex>` comment, and records FILLED intent
        ok_valid = engine.execute_signal(DummySignal("XAUUSD"), lot_override=0.25)
        self.assertTrue(ok_valid)
        self.assertEqual(len(self.mock_mt5.order_send_calls), 1)
        self.assertTrue(self.mock_mt5.order_send_calls[0]["comment"].startswith("AURA_"))

        # Duplicate signal within same idempotency bucket is blocked (`order_send_calls` stays 1!)
        ok_dup = engine.execute_signal(DummySignal("XAUUSD"), lot_override=0.25)
        self.assertFalse(ok_dup)
        self.assertEqual(len(self.mock_mt5.order_send_calls), 1)

        # Latching Kill-Switch blocks new EURUSD entry, while protective SL/TP modification STILL passes!
        self.risk_guard.latch_kill_switch("TEST_HALT")
        ok_ks_entry = engine.execute_signal(DummySignal("EURUSD"), lot_override=0.10)
        self.assertFalse(ok_ks_entry)
        self.assertEqual(len(self.mock_mt5.order_send_calls), 1)

        sltp_res = self.mock_mt5.order_send(
            {"action": TRADE_ACTION_SLTP, "position": 880001, "sl": 2651.0, "tp": 2660.0}
        )
        self.assertEqual(sltp_res.retcode, TRADE_RETCODE_DONE)
        self.assertEqual(len(self.mock_mt5.order_send_calls), 2)

    def test_04_ambiguous_timeout_halts_fill_candidates_loop_and_reconciles_all_4_mt5_surfaces(self):
        engine = DummyEngineSimulatingExecuteSignalLoop(self.mock_mt5, volume=0.20)
        install_engine_safety_hooks(
            engine=engine, gateway=self.gateway, state_store=self.state_store
        )

        # Script a 10012 TIMEOUT on FOK followed by DONE if IOC were ever mistakenly called!
        self.mock_mt5.scripted_responses = [
            MockOrderResult(TRADE_RETCODE_TIMEOUT, 0, 0, "Request timeout"),
            MockOrderResult(TRADE_RETCODE_DONE, 999999, 999999, "SHOULD_NEVER_BE_CALLED"),
        ]

        ok = engine.execute_signal(DummySignal("XAUUSD"), lot_override=0.20)
        self.assertFalse(ok)
        # CRITICAL PROOF: SafeMT5OrderGateway halted `fill_candidates` (`IOC`, `RETURN`) immediately — raw `order_send` called ONLY ONCE!
        self.assertEqual(len(self.mock_mt5.order_send_calls), 1)

        uncertain = self.state_store.list_uncertain_intents()
        self.assertEqual(len(uncertain), 1)
        self.assertEqual(uncertain[0].status, "UNCERTAIN")

        # Subsequent signal on XAUUSD is blocked while UNCERTAIN intent is unresolved
        self.gateway.begin_execute_signal_scope("sig:XAUUSD:M15:BUY:202609:next_bar")
        blocked_res = self.mock_mt5.order_send(
            {
                "action": TRADE_ACTION_DEAL,
                "symbol": "XAUUSD",
                "volume": 0.10,
                "type": ORDER_TYPE_BUY,
                "magic": 202609,
            }
        )
        self.gateway.end_execute_signal_scope()
        self.assertIn("UNCERTAIN_ORDER_RECONCILIATION_PENDING", blocked_res.comment)
        self.assertEqual(len(self.mock_mt5.order_send_calls), 1)

        # Surface 1: Live working order present -> stays UNCERTAIN (`STILL_IN_FLIGHT_WORKING_ORDER`)
        self.mock_mt5.working_orders = [
            MockWorkingOrder(
                5001, "XAUUSD", ORDER_TYPE_BUY, 0.20, 202609,
                self.mock_mt5.now_msc // 1000, self.mock_mt5.now_msc + 500, "broker_overwrote_comment"
            )
        ]
        rec1 = self.gateway.reconcile_uncertain_orders()
        self.assertEqual(rec1[0]["resolution"], "STILL_IN_FLIGHT_WORKING_ORDER")
        self.assertEqual(len(self.state_store.list_uncertain_intents()), 1)

        # Surface 2: Working order fills into Open Position WITH broker-overwritten comment -> Fallback Composite Match resolves FILLED!
        self.mock_mt5.working_orders = []
        self.mock_mt5.positions = [
            MockPosition(
                5001, "XAUUSD", POSITION_TYPE_BUY, 0.20, 2650.25, 202609,
                self.mock_mt5.now_msc // 1000, self.mock_mt5.now_msc + 900, "[broker bridge]"
            )
        ]
        rec2 = self.gateway.reconcile_uncertain_orders()
        self.assertEqual(rec2[0]["resolution"], "FILLED")
        self.assertEqual(rec2[0]["mt5Ticket"], 5001)
        self.assertEqual(len(self.state_store.list_uncertain_intents()), 0)

        # Surface 3: Second uncertain order on EURUSD already opened & closed via fast TP in `history_deals_get` -> resolves FILLED!
        self.mock_mt5.scripted_responses = [None]
        self.gateway.begin_execute_signal_scope("sig:EURUSD:M5:BUY:202609:1")
        self.mock_mt5.order_send(
            {"action": TRADE_ACTION_DEAL, "symbol": "EURUSD", "volume": 0.15, "type": ORDER_TYPE_BUY, "magic": 202609}
        )
        self.gateway.end_execute_signal_scope()
        eur_intent = self.state_store.list_uncertain_intents()[0]
        self.mock_mt5.history_deals = [
            MockHistDeal(
                6001, 6002, 6003, "EURUSD", 0, DEAL_ENTRY_IN, 0.15, 202609,
                self.mock_mt5.now_msc // 1000, self.mock_mt5.now_msc + 400, eur_intent.client_order_id
            )
        ]
        rec3 = self.gateway.reconcile_uncertain_orders()
        self.assertEqual(rec3[0]["resolution"], "FILLED")
        self.assertEqual(rec3[0]["mt5Ticket"], 6003)

        # Surface 4: Third uncertain order on GBPUSD has zero matches across all 4 surfaces after +50s -> CONFIRMED_NOT_EXECUTED!
        self.mock_mt5.history_deals = []
        self.mock_mt5.scripted_responses = [None]
        self.gateway.begin_execute_signal_scope("sig:GBPUSD:M5:BUY:202609:1")
        self.mock_mt5.order_send(
            {"action": TRADE_ACTION_DEAL, "symbol": "GBPUSD", "volume": 0.10, "type": ORDER_TYPE_BUY, "magic": 202609}
        )
        self.gateway.end_execute_signal_scope()
        self.mock_mt5.now_msc += 50_000
        rec4 = self.gateway.reconcile_uncertain_orders()
        self.assertEqual(rec4[0]["resolution"], "CONFIRMED_NOT_EXECUTED")
        self.assertEqual(len(self.state_store.list_uncertain_intents()), 0)

    def test_05_magic_scoped_close_protects_manual_positions_and_dispatcher_respects_cloud_cas_fence(self):
        engine = DummyEngineSimulatingExecuteSignalLoop(self.mock_mt5, volume=0.10)
        hooks = install_engine_safety_hooks(
            engine=engine, gateway=self.gateway, state_store=self.state_store
        )

        # Populate 1 bot position (magic=202609), 1 manual trader position (magic=0), and 1 other EA position (magic=777777)
        self.mock_mt5.positions = [
            MockPosition(9001, "XAUUSD", POSITION_TYPE_BUY, 0.10, 2650.0, 202609, 0, 0, "AURA_bot"),
            MockPosition(9002, "EURUSD", POSITION_TYPE_BUY, 0.50, 1.0850, 0, 0, 0, "Manual trade"),
            MockPosition(9003, "GBPUSD", POSITION_TYPE_BUY, 0.20, 1.2700, 777777, 0, 0, "Other EA"),
        ]
        # First close attempt returns 10030 INVALID_FILL on FOK, then succeeds on IOC!
        self.mock_mt5.scripted_responses = [
            MockOrderResult(TRADE_RETCODE_INVALID_FILL, 0, 0, "Unsupported filling mode"),
            MockOrderResult(TRADE_RETCODE_DONE, 9001, 9101, "Closed on IOC"),
        ]

        close_report = engine.close_all_positions("Daily Drawdown Brake")
        self.assertEqual(close_report["closedTickets"], [9001])
        self.assertEqual(close_report["skippedManualTickets"], [9002, 9003])

        # ALL_ACCOUNT_POSITIONS without explicit_flatten_all_confirmed=True raises PermissionError
        with self.assertRaises(PermissionError):
            hooks["safe_close_positions"](
                "Unauthorized all close", scope="ALL_ACCOUNT_POSITIONS"
            )

        # AgentJobDispatcher aborts cleanly without touching MT5 if Cloud CAS `/start` rejects with 409!
        def reject_cas(_job_id: str):
            raise CloudApiHttpError(409, "JOB_ALREADY_CANCELLED_OR_EXPIRED", "Cancelled", {})

        dispatcher = AgentJobDispatcher(
            state_store=self.state_store,
            risk_guard=self.risk_guard,
            lease_verifier=self.lease_verifier,
            gateway=self.gateway,
            safe_close_fn=hooks["safe_close_positions"],
            cloud_ack_fn=lambda jid: {"jobId": jid, "status": "VALIDATING"},
            cloud_start_cas_fn=reject_cas,
            cloud_complete_fn=lambda *args: {},
        )
        calls_before = len(self.mock_mt5.order_send_calls)
        aborted = dispatcher.dispatch_job(
            {
                "jobId": "01900000-0000-7000-8000-000000000555",
                "jobType": "KILL_SWITCH_FLATTEN_BOT",
                "mt5AccountId": "01900000-0000-7000-8000-000000000666",
                "payload": {},
            }
        )
        self.assertEqual(aborted["status"], "ABORTED_AT_CAS")
        self.assertEqual(len(self.mock_mt5.order_send_calls), calls_before)

    def test_06_fill_candidate_retry_crash_safety_drawdown_categories_and_candle_locks(self):
        # 1. Live engine drawdown wiring (`engine.get_account_summary()`) blocks entry when daily_dd_pct >= 4.0% (HIGH-T10-01)
        engine = DummyEngineSimulatingExecuteSignalLoop(self.mock_mt5, volume=0.20)
        engine.dd_state = {"daily_dd_pct": 4.25, "overall_dd_pct": 4.25}
        engine.get_account_summary = lambda: dict(engine.dd_state)
        install_engine_safety_hooks(
            engine=engine, gateway=self.gateway, state_store=self.state_store
        )

        dd_blocked = engine.execute_signal(DummySignal("XAUUSD"), lot_override=0.20)
        self.assertFalse(dd_blocked)
        self.assertEqual(len(self.mock_mt5.order_send_calls), 0)

        # Reset drawdown to safe 0.5%
        engine.dd_state = {"daily_dd_pct": 0.5, "overall_dd_pct": 1.0}

        # 2. Lease `allowedCategories = ['FOREX', 'GOLD']` blocks BTCUSD (`CRYPTO`) and NAS100 (`INDEX`) (HIGH-T10-01)!
        crypto_blocked = engine.execute_signal(DummySignal("BTCUSD"), lot_override=0.10)
        self.assertFalse(crypto_blocked)
        self.assertEqual(len(self.mock_mt5.order_send_calls), 0)

        # 3. `10030 INVALID_FILL` on FOK followed by mid-send crash/exception on IOC leaves SQLite in `UNCERTAIN` (NEVER stale `REJECTED`!)
        self.mock_mt5.scripted_responses = [
            MockOrderResult(TRADE_RETCODE_INVALID_FILL, 0, 0, "FOK unsupported"),
            RuntimeError("Simulated MT5 IPC crash mid-IOC send"),
        ]
        sig_bar1 = DummySignal("EURUSD", "M15", "BUY")
        sig_bar1.bar_time = "2026-12-15T14:00:00Z"
        ok_crash = engine.execute_signal(sig_bar1, lot_override=0.15)
        self.assertFalse(ok_crash)
        self.assertEqual(len(self.mock_mt5.order_send_calls), 2)
        uncertain_after_ioc = self.state_store.list_uncertain_intents()
        self.assertEqual(len(uncertain_after_ioc), 1)
        self.assertEqual(uncertain_after_ioc[0].status, "UNCERTAIN")

        # Reconcile EURUSD as not executed after +50s so EURUSD is unlocked
        self.mock_mt5.now_msc += 50_000
        self.gateway.reconcile_uncertain_orders()
        self.assertEqual(len(self.state_store.list_uncertain_intents()), 0)

        # 4. Candle bar lock (`bar_iso`) persists to SQLite and blocks duplicate entry on same bar across simulated Agent restart!
        sig_bar2 = DummySignal("XAUUSD", "M15", "BUY")
        sig_bar2.bar_time = "2026-12-15T14:15:00Z"
        ok_bar2 = engine.execute_signal(sig_bar2, lot_override=0.20)
        self.assertTrue(ok_bar2)
        saved_locks = self.state_store.load_all_candle_locks()
        self.assertEqual(saved_locks["XAUUSD_M15"]["bar_iso"], "2026-12-15 14:15:00")

        # Simulate brand-new restarted engine instance attaching to the same SQLite DB
        restarted_engine = DummyEngineSimulatingExecuteSignalLoop(self.mock_mt5, volume=0.20)
        install_engine_safety_hooks(
            engine=restarted_engine, gateway=self.gateway, state_store=self.state_store
        )
        calls_before_dup_bar = len(self.mock_mt5.order_send_calls)
        dup_same_bar = restarted_engine.execute_signal(sig_bar2, lot_override=0.20)
        self.assertFalse(dup_same_bar)
        self.assertEqual(len(self.mock_mt5.order_send_calls), calls_before_dup_bar)

    def test_07_cloud_client_https_token_refresh_clock_resync_and_failed_close_reporting(self):
        import io
        import urllib.error

        vault_path = os.path.join(self.tmp_dir.name, "cloud_client.dpapi")
        vault = DPAPICredentialVault(vault_path)
        vault.get_or_create_device_ed25519_keypair()
        vault.save_device_session(
            device_id=self.device_id,
            agent_id="01900000-0000-7000-8000-000000000088",
            license_id="01900000-0000-7000-8000-000000000077",
            access_token="EXPIRED_JWT",
            refresh_token="OLD_REFRESH_TOK_1234567890",
        )

        # 1. Non-HTTPS remote endpoint is strictly rejected (`HIGH-T10-02`)
        with self.assertRaises(ValueError):
            SignedAgentCloudClient(base_url="http://api.aurafx.io", vault=vault)

        # 2. Simulate 401 CLOCK_SKEW_EXCEEDED -> resyncs _clock_offset_ms -> 401 DEVICE_TOKEN_EXPIRED -> calls /token/refresh -> retries /poll and succeeds!
        call_log = []
        future_srv_iso = (
            datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(seconds=180)
        ).isoformat().replace("+00:00", "Z")

        class FakeResp:
            def __init__(self, obj: dict):
                self._bytes = json.dumps(obj).encode("utf-8")

            def read(self):
                return self._bytes

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

        def fake_urlopen(req, timeout=15.0):
            call_log.append((req.full_url, req.headers.get("Authorization"), req.headers.get("X-timestamp")))
            if len(call_log) == 1:
                err_payload = {
                    "ok": False,
                    "error": {
                        "code": "CLOCK_SKEW_EXCEEDED",
                        "message": "Skew",
                        "details": {"serverTimeIso": future_srv_iso},
                    },
                }
                raise urllib.error.HTTPError(
                    req.full_url, 401, "Unauthorized", {}, io.BytesIO(json.dumps(err_payload).encode("utf-8"))
                )
            if len(call_log) == 2:
                err_payload = {
                    "ok": False,
                    "error": {"code": "DEVICE_TOKEN_EXPIRED", "message": "Expired"},
                }
                raise urllib.error.HTTPError(
                    req.full_url, 401, "Unauthorized", {}, io.BytesIO(json.dumps(err_payload).encode("utf-8"))
                )
            if req.full_url.endswith("/api/v1/agent/token/refresh"):
                return FakeResp(
                    {
                        "ok": True,
                        "data": {
                            "deviceAccessToken": "FRESH_ROTATED_JWT",
                            "deviceRefreshToken": "FRESH_ROTATED_RT_99999",
                        },
                    }
                )
            return FakeResp({"ok": True, "data": {"jobs": [], "serverTimeIso": future_srv_iso}})

        client = SignedAgentCloudClient(
            base_url="https://api.aurafx.io",
            vault=vault,
            transport_urlopen=fake_urlopen,
        )
        poll_resp = client.request_signed("POST", "/api/v1/agent/poll", {})
        self.assertTrue(poll_resp["ok"])
        self.assertEqual(len(call_log), 4)
        self.assertGreater(client.clock_offset_ms, 100_000)
        self.assertEqual(vault.load_device_session()["device_access_token"], "FRESH_ROTATED_JWT")

        # 3. AgentJobDispatcher NEVER falsely reports SUCCEEDED when KILL_SWITCH_FLATTEN_BOT fails to close open positions (`10018 MARKET_CLOSED` -> FAILED, `10012 TIMEOUT` -> UNKNOWN)!
        engine = DummyEngineSimulatingExecuteSignalLoop(self.mock_mt5, volume=0.10)
        hooks = install_engine_safety_hooks(
            engine=engine, gateway=self.gateway, state_store=self.state_store
        )
        self.mock_mt5.positions = [
            MockPosition(9501, "XAUUSD", POSITION_TYPE_BUY, 0.10, 2650.0, 202609, 0, 0, "AURA_bot")
        ]
        self.mock_mt5.scripted_responses = [
            MockOrderResult(10018, 0, 0, "Market closed")
        ]
        reported_completions = []
        dispatcher = AgentJobDispatcher(
            state_store=self.state_store,
            risk_guard=self.risk_guard,
            lease_verifier=self.lease_verifier,
            gateway=self.gateway,
            safe_close_fn=hooks["safe_close_positions"],
            cloud_ack_fn=lambda jid: {"jobId": jid},
            cloud_start_cas_fn=lambda jid: {"jobId": jid, "status": "EXECUTING"},
            cloud_complete_fn=lambda jid, st, summ, ec, em: reported_completions.append((st, ec)),
        )
        ks_fail = dispatcher.dispatch_job(
            {
                "jobId": "01900000-0000-7000-8000-000000000777",
                "jobType": "KILL_SWITCH_FLATTEN_BOT",
                "mt5AccountId": "01900000-0000-7000-8000-000000000666",
                "payload": {},
            }
        )
        self.assertEqual(ks_fail["status"], "FAILED")
        self.assertEqual(reported_completions[-1], ("FAILED", "POSITION_CLOSE_FAILED"))
        self.assertTrue(self.risk_guard.kill_switch_latched)

        # START_AUTO_TRADE while local Kill-Switch is latched MUST report FAILED (never re-enable trading!)
        start_while_ks = dispatcher.dispatch_job(
            {
                "jobId": "01900000-0000-7000-8000-000000000778",
                "jobType": "START_AUTO_TRADE",
                "mt5AccountId": "01900000-0000-7000-8000-000000000666",
                "payload": {},
            }
        )
        self.assertEqual(start_while_ks["status"], "FAILED")
        self.assertEqual(start_while_ks["errorCode"], "KILL_SWITCH_LATCHED")

    def test_08_real_signal_result_broker_alias_and_tz_naive_candle_lock_hydration(self):
        import pandas as pd
        from indicators import SignalResult

        # Real `SignalResult` from `indicators.py` has NO `.bar_time` attribute!
        real_sig = SignalResult(
            symbol="XAUUSDm",
            direction="BUY",
            confluence_score=84,
            buy_score=84,
            sell_score=22,
            h1_trend="BULLISH",
            adx_value=28.5,
            rsi_m15=56.0,
            atr_pips=22.0,
            sl_pips=20.0,
            tp_pips=40.0,
            entry_price=2650.25,
            sl_price=2648.25,
            tp_price=2654.25,
            entry_tf="M15",
        )
        self.assertFalse(hasattr(real_sig, "bar_time"))

        # Set mock broker server clock inside a specific M15 bar: 2026-12-15 14:37:20 UTC -> floors to 2026-12-15 14:30:00
        bar_open_dt = datetime.datetime(2026, 12, 15, 14, 30, 0)
        tick_dt = datetime.datetime(2026, 12, 15, 14, 37, 20, tzinfo=datetime.timezone.utc)
        self.mock_mt5.now_msc = int(tick_dt.timestamp() * 1000)

        engine = DummyEngineSimulatingExecuteSignalLoop(self.mock_mt5, volume=0.20)
        engine.symbol_map = {"XAUUSD": "XAUUSDm", "XAUUSDm": "XAUUSDm"}

        # Simulate `mt5_engine.py:4306-4309`: `scan_and_trade` assigns tz-naive `pd.Timestamp` AFTER `execute_signal` returns!
        def simulated_scan_and_trade():
            latest_bar_time = pd.Timestamp(bar_open_dt)  # tz-naive exactly like mt5_engine.py:752
            candle_lock_key = "XAUUSD_M15"
            if engine.last_entry_candle_time.get(candle_lock_key) == latest_bar_time:
                return "SAME_CANDLE_LOCKED"
            if engine.execute_signal(real_sig, lot_override=0.20):
                engine.last_entry_candle_time[candle_lock_key] = latest_bar_time
                return "ENTERED"
            return "REJECTED"

        engine.scan_and_trade = simulated_scan_and_trade
        install_engine_safety_hooks(
            engine=engine, gateway=self.gateway, state_store=self.state_store
        )

        first_outcome = engine.scan_and_trade()
        self.assertEqual(first_outcome, "ENTERED")
        self.assertEqual(len(self.mock_mt5.order_send_calls), 1)

        # Verify canonical key `XAUUSD_M15` and tz-naive bar_iso `2026-12-15 14:30:00` persisted in SQLite!
        locks = self.state_store.load_all_candle_locks()
        self.assertIn("XAUUSD_M15", locks)
        self.assertEqual(locks["XAUUSD_M15"]["bar_iso"], "2026-12-15 14:30:00")

        # Advance broker clock 3 minutes forward STILL inside the same 14:30 M15 bar (`14:40:25 UTC`) and simulate full Agent restart!
        self.mock_mt5.now_msc += 185_000
        restarted_engine = DummyEngineSimulatingExecuteSignalLoop(self.mock_mt5, volume=0.20)
        restarted_engine.symbol_map = {"XAUUSD": "XAUUSDm"}
        install_engine_safety_hooks(
            engine=restarted_engine, gateway=self.gateway, state_store=self.state_store
        )

        # 1. Hydrated `last_entry_candle_time["XAUUSD_M15"]` is tz-naive `pd.Timestamp` and equals tz-naive `pd.Timestamp(bar_open_dt)`!
        hydrated_ts = restarted_engine.last_entry_candle_time.get("XAUUSD_M15")
        self.assertIsNotNone(hydrated_ts)
        self.assertIsNone(hydrated_ts.tzinfo)
        self.assertEqual(hydrated_ts, pd.Timestamp(bar_open_dt))

        # 2. Calling `execute_signal(real_sig)` directly on the restarted engine within the same M15 bar is ALSO blocked!
        dup_direct = restarted_engine.execute_signal(real_sig, lot_override=0.20)
        self.assertFalse(dup_direct)
        self.assertEqual(len(self.mock_mt5.order_send_calls), 1)


if __name__ == "__main__":
    unittest.main()
