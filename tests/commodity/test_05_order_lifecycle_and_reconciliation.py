from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal
import os
import tempfile
import unittest

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from commodity_agent.agent_runner import AgentRuntimeConfig, CommodityAgentRuntime
from commodity_agent.app.connectors import (
    OrderLifecycleState,
    OrderRequest,
    OrderSide,
    OrderType,
    PaperSimConnector,
)
from commodity_agent.app.execution import (
    CommodityBrokerReconciler,
    CommodityOrderManager,
)
from commodity_agent.app.risk import CommodityRiskGuard
from commodity_agent.app.security import (
    CommodityLeaseAndPolicyVerifier,
    sign_commodity_lease_bundle,
    sign_commodity_policy_bundle,
)
from commodity_agent.app.sync import CommodityLocalJournal


def _build_runtime_stack(
    tmpdir: str,
    now_utc: datetime,
    account_id: str = "MXV-EXEC-01",
) -> tuple[
    PaperSimConnector,
    CommodityLocalJournal,
    CommodityRiskGuard,
    CommodityOrderManager,
    CommodityBrokerReconciler,
    str,
    Ed25519PrivateKey,
]:
    priv = Ed25519PrivateKey.generate()
    pub_pem = (
        priv.public_key()
        .public_bytes(
            encoding=serialization.Encoding.PEM,
            format=serialization.PublicFormat.SubjectPublicKeyInfo,
        )
        .decode("utf-8")
    )
    verifier = CommodityLeaseAndPolicyVerifier(
        server_ed25519_public_key_pem=pub_pem,
        expected_device_id="DEV-EXEC-01",
        expected_account_id=account_id,
    )
    verifier.verify_and_install_lease(
        sign_commodity_lease_bundle(
            {
                "leaseId": "L-EXEC-1",
                "iss": "apex-sniper-saas",
                "userId": "U-1",
                "licenseId": "LIC-1",
                "licenseCode": "CMDTY",
                "deviceId": "DEV-EXEC-01",
                "entitlementVersion": 1,
                "effectiveStatus": "ACTIVE",
                "canExecuteNewTrades": True,
                "commodity": {
                    "enabled": True,
                    "allowPaper": True,
                    "allowDemo": True,
                    "allowLive": False,
                },
                "issuedAt": now_utc.isoformat(),
                "leaseExpiresAt": (now_utc + timedelta(minutes=15)).isoformat(),
                "offlineGraceExpiresAt": (now_utc + timedelta(hours=2)).isoformat(),
            },
            priv,
        )
    )
    verifier.verify_and_install_risk_policy(
        sign_commodity_policy_bundle(
            {
                "policyId": "P-EXEC-1",
                "iss": "apex-sniper-saas",
                "accountId": account_id,
                "deviceId": "DEV-EXEC-01",
                "policyVersion": 1,
                "assignedCapitalTier": "TIER_2_MICRO_MINI_200M_500M",
                "liveTradingApproved": False,
                "killSwitchLatched": False,
                "issuedAt": now_utc.isoformat(),
                "expiresAt": (now_utc + timedelta(hours=2)).isoformat(),
            },
            priv,
        )
    )

    conn = PaperSimConnector(
        account_id=account_id,
        initial_cash_vnd=Decimal("260000000"),
        clock_fn=lambda: now_utc,
    )
    db_path = os.path.join(tmpdir, "commodity_state.db")
    journal = CommodityLocalJournal(db_path)
    guard = CommodityRiskGuard(journal=journal, lease_verifier=verifier)
    mgr = CommodityOrderManager(connector=conn, journal=journal, risk_guard=guard)
    rec = CommodityBrokerReconciler(
        connector=conn, journal=journal, risk_guard=guard, order_manager=mgr
    )
    return conn, journal, guard, mgr, rec, pub_pem, priv


class Test05OrderLifecycleAndReconciliation(unittest.IsolatedAsyncioTestCase):
    async def test_lifecycle_partial_fills_and_idempotency_deduplication(self) -> None:
        now_utc = datetime(2026, 12, 23, 16, 0, 0, tzinfo=timezone.utc)
        with tempfile.TemporaryDirectory() as tmpdir:
            conn, journal, _, mgr, _, _, _ = _build_runtime_stack(tmpdir, now_utc)
            try:
                await conn.connect()
                self.assertEqual(journal.get_wal_mode(), "wal")

                # Partial fill lifecycle: CREATED -> RISK_CHECKED -> SUBMITTING -> ACKNOWLEDGED -> PARTIALLY_FILLED -> FILLED
                conn.configure_partial_fill("SI5COH27", first_fill_qty_lots=1)
                res1 = await mgr.submit_order(
                    account_id="MXV-EXEC-01",
                    instrument_id="SI5COH27",
                    idempotency_key="IDEM_LIFECYCLE_01",
                    side=OrderSide.BUY.value,
                    order_type=OrderType.MARKET.value,
                    qty_lots=2,
                    stop_loss_ticks=20,
                    now_utc=now_utc,
                )
                self.assertTrue(res1.accepted)
                self.assertEqual(res1.status, OrderLifecycleState.PARTIALLY_FILLED.value)
                assert res1.journal_record is not None
                self.assertEqual(
                    res1.journal_record.state_history,
                    (
                        "CREATED",
                        "RISK_CHECKED",
                        "SUBMITTING",
                        "ACKNOWLEDGED",
                        "PARTIALLY_FILLED",
                    ),
                )

                # Duplicate submission with same idempotency_key MUST NOT send a second order to broker!
                res_dup = await mgr.submit_order(
                    account_id="MXV-EXEC-01",
                    instrument_id="SI5COH27",
                    idempotency_key="IDEM_LIFECYCLE_01",
                    side=OrderSide.BUY.value,
                    order_type=OrderType.MARKET.value,
                    qty_lots=2,
                    now_utc=now_utc,
                )
                self.assertTrue(res_dup.deduplicated)
                self.assertEqual(len(await conn.get_orders()), 1)

                # Complete remaining fill at broker and sync local state -> FILLED
                conn.complete_remaining_fill(res1.journal_record.cl_order_id)
                synced = await mgr.refresh_order_from_broker(res1.journal_record.cl_order_id)
                self.assertEqual(synced.status, OrderLifecycleState.FILLED.value)
                self.assertEqual(synced.filled_qty_lots, 2)
                self.assertEqual(
                    synced.state_history,
                    (
                        "CREATED",
                        "RISK_CHECKED",
                        "SUBMITTING",
                        "ACKNOWLEDGED",
                        "PARTIALLY_FILLED",
                        "FILLED",
                    ),
                )
            finally:
                await conn.disconnect()
                journal.close()

    async def test_unknown_timeout_reconciliation_both_landed_and_absent_plus_crash_recovery(
        self,
    ) -> None:
        now_utc = datetime(2026, 12, 23, 16, 0, 0, tzinfo=timezone.utc)
        with tempfile.TemporaryDirectory() as tmpdir:
            conn, journal, guard, mgr, reconciler, _, _ = _build_runtime_stack(tmpdir, now_utc)
            try:
                await conn.connect()

                # --------------------------------------------------------------
                # Case A: Timed-out order ACTUALLY FILLED at broker (`land_at_broker=True`)
                # --------------------------------------------------------------
                conn.inject_next_order_timeout(land_at_broker=True)
                res_timeout_landed = await mgr.submit_order(
                    account_id="MXV-EXEC-01",
                    instrument_id="SI5COH27",
                    idempotency_key="IDEM_TIMEOUT_LANDED",
                    side="BUY",
                    order_type="MARKET",
                    qty_lots=1,
                    now_utc=now_utc,
                )
                self.assertEqual(res_timeout_landed.status, OrderLifecycleState.UNKNOWN.value)
                assert res_timeout_landed.journal_record is not None
                self.assertTrue(res_timeout_landed.journal_record.reconciliation_required)

                # While UNKNOWN is unresolved, any new entry on SI5COH27 MUST be frozen!
                blocked_while_unknown = await mgr.submit_order(
                    account_id="MXV-EXEC-01",
                    instrument_id="SI5COH27",
                    idempotency_key="IDEM_WHILE_FROZEN",
                    side="BUY",
                    order_type="MARKET",
                    qty_lots=1,
                    now_utc=now_utc,
                )
                self.assertFalse(blocked_while_unknown.accepted)
                self.assertEqual(
                    blocked_while_unknown.reason_code, "UNCERTAIN_RECONCILIATION_PENDING"
                )
                # Confirm zero blind retry occurred (still only 1 order at broker)
                self.assertEqual(len(await conn.get_orders()), 1)

                # Reconcile -> resolves UNKNOWN -> FILLED without re-sending!
                outcomes_a = await reconciler.reconcile_unknown_orders("MXV-EXEC-01", now_utc=now_utc)
                self.assertEqual(len(outcomes_a), 1)
                self.assertTrue(outcomes_a[0].found_at_broker)
                self.assertEqual(outcomes_a[0].resolved_status, OrderLifecycleState.FILLED.value)

                # --------------------------------------------------------------
                # Case B: Timed-out order NEVER ARRIVED at broker (`land_at_broker=False`)
                # --------------------------------------------------------------
                conn.inject_next_order_timeout(land_at_broker=False)
                res_timeout_dropped = await mgr.submit_order(
                    account_id="MXV-EXEC-01",
                    instrument_id="XCH27",
                    idempotency_key="IDEM_TIMEOUT_DROPPED",
                    side="BUY",
                    order_type="MARKET",
                    qty_lots=1,
                    now_utc=now_utc,
                )
                self.assertEqual(res_timeout_dropped.status, OrderLifecycleState.UNKNOWN.value)

                outcomes_b = await reconciler.reconcile_unknown_orders("MXV-EXEC-01", now_utc=now_utc)
                self.assertEqual(len(outcomes_b), 1)
                self.assertFalse(outcomes_b[0].found_at_broker)
                self.assertEqual(outcomes_b[0].resolved_status, OrderLifecycleState.REJECTED.value)
                self.assertFalse(journal.has_unknown_or_inflight_order("MXV-EXEC-01", "XCH27"))

                # --------------------------------------------------------------
                # Case C: Crash Recovery from SQLite WAL (left in SUBMITTING before crash)
                # --------------------------------------------------------------
                crash_rec = journal.create_order_record(
                    account_id="MXV-EXEC-01",
                    instrument_id="XCH27",
                    cl_order_id="CMDTY_CRASH_SUBMITTING_1",
                    idempotency_key="IDEM_CRASH_1",
                    side="BUY",
                    order_type="MARKET",
                    qty_lots=1,
                    initial_status="CREATED",
                    now_utc=now_utc,
                )
                journal.transition_order_state(crash_rec.cl_order_id, new_status="RISK_CHECKED")
                journal.transition_order_state(crash_rec.cl_order_id, new_status="SUBMITTING")
                db_path = journal.db_path
                journal.close()

                # Simulate fresh agent restart opening the persisted SQLite WAL file
                reopened_journal = CommodityLocalJournal(db_path)
                reopened_guard = CommodityRiskGuard(
                    journal=reopened_journal, lease_verifier=guard.lease_verifier
                )
                reopened_mgr = CommodityOrderManager(
                    connector=conn, journal=reopened_journal, risk_guard=reopened_guard
                )
                reopened_reconciler = CommodityBrokerReconciler(
                    connector=conn,
                    journal=reopened_journal,
                    risk_guard=reopened_guard,
                    order_manager=reopened_mgr,
                )
                crash_outcomes = await reopened_reconciler.reconcile_unknown_orders(
                    "MXV-EXEC-01", now_utc=now_utc
                )
                self.assertEqual(len(crash_outcomes), 1)
                self.assertEqual(
                    crash_outcomes[0].resolved_status, OrderLifecycleState.REJECTED.value
                )
                reopened_journal.close()
            finally:
                await conn.disconnect()

    async def test_position_drift_freeze_and_emergency_close_workflow(self) -> None:
        now_utc = datetime(2026, 12, 23, 16, 0, 0, tzinfo=timezone.utc)
        with tempfile.TemporaryDirectory() as tmpdir:
            conn, journal, guard, mgr, reconciler, pub_pem, priv = _build_runtime_stack(
                tmpdir, now_utc
            )
            try:
                await conn.connect()

                # Place working LIMIT order on XCH27 + filled MARKET position on SI5COH27
                await mgr.submit_order(
                    account_id="MXV-EXEC-01",
                    instrument_id="SI5COH27",
                    idempotency_key="IDEM_POS_1",
                    side="BUY",
                    order_type="MARKET",
                    qty_lots=1,
                    now_utc=now_utc,
                )
                await mgr.submit_order(
                    account_id="MXV-EXEC-01",
                    instrument_id="XCH27",
                    idempotency_key="IDEM_WORK_LMT",
                    side="BUY",
                    order_type="LIMIT",
                    qty_lots=1,
                    limit_price=Decimal("449.500"),
                    now_utc=now_utc,
                )

                # Simulate unexpected external manual trade directly at broker causing position drift!
                await conn.place_order(
                    OrderRequest(
                        account_id="MXV-EXEC-01",
                        instrument_id="SI5COH27",
                        cl_order_id="EXTERNAL_MANUAL_TRADE_01",
                        idempotency_key="EXT_IDEM_1",
                        side="BUY",
                        order_type="MARKET",
                        qty_lots=1,
                    )
                )

                drift_report = await reconciler.detect_position_drift_and_freeze("MXV-EXEC-01")
                self.assertTrue(drift_report.has_drift)
                self.assertIn("SI5COH27", guard.frozen_drift_instruments)

                # New automated entry on drifted SI5COH27 is blocked
                blocked_drift = await mgr.submit_order(
                    account_id="MXV-EXEC-01",
                    instrument_id="SI5COH27",
                    idempotency_key="IDEM_BLOCKED_BY_DRIFT",
                    side="BUY",
                    order_type="MARKET",
                    qty_lots=1,
                    now_utc=now_utc,
                )
                self.assertFalse(blocked_drift.accepted)
                self.assertEqual(blocked_drift.reason_code, "POSITION_DRIFT_FROZEN")

                # Execute Emergency Close workflow -> cancels working orders, flattens 2 lots SI5COH27, confirms 0 open!
                emerg_rep = await reconciler.kill_switch_and_emergency_close(
                    "MXV-EXEC-01", reason="TEST_EMERGENCY_FLATTEN", now_utc=now_utc
                )
                self.assertEqual(emerg_rep.status, "SUCCEEDED")
                self.assertTrue(guard.kill_switch_latched)
                self.assertEqual(len(emerg_rep.cancelled_working_orders), 1)
                self.assertEqual(emerg_rep.closed_positions, ("SI5COH27",))
                self.assertEqual(len(await conn.get_positions()), 0)
            finally:
                await conn.disconnect()
                journal.close()

            # Also verify CommodityAgentRuntime control job execution in isolated data_dir
            rt_dir = os.path.join(tmpdir, "runtime_test")
            rt = CommodityAgentRuntime(
                AgentRuntimeConfig(
                    data_dir=rt_dir,
                    account_id="MXV-RT-01",
                    device_id="DEV-EXEC-01",
                    server_ed25519_public_key_pem=pub_pem,
                )
            )
            await rt.start()
            job_res = await rt.execute_control_job(
                {
                    "jobId": "JOB-STOP-1",
                    "jobType": "STOP_STRATEGY",
                    "accountId": "MXV-RT-01",
                    "payload": {},
                }
            )
            self.assertEqual(job_res["status"], "SUCCEEDED")
            self.assertFalse(rt.risk_guard.trading_enabled)
            await rt.stop()


if __name__ == "__main__":
    unittest.main()
