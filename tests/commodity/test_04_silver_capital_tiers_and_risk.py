from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import os
import tempfile
import unittest

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from commodity_agent.app.connectors import (
    BrokerAccountSnapshot,
    OrderRequest,
    OrderSide,
    OrderType,
)
from commodity_agent.app.risk import (
    AdvisoryMandate,
    CapitalTier,
    CapitalTierPolicyConfig,
    CapitalTierRouter,
    CommodityRiskGuard,
    RiskLimitsConfig,
    compute_advisory_mandate_checksum,
)
from commodity_agent.app.security import (
    CommodityLeaseAndPolicyVerifier,
    sign_commodity_lease_bundle,
    sign_commodity_policy_bundle,
)
from commodity_agent.app.sync import CommodityLocalJournal
from commodity_quant.market_data import (
    NormalizedQuote,
    QuoteQualityStatus,
    build_mxv_paper_catalog_v1,
)


def _build_signed_guard(
    tmpdir: str,
    *,
    account_id: str = "MXV-RISK-01",
    device_id: str = "DEV-RISK-01",
    now_utc: datetime,
    allow_live_lease: bool = False,
    live_policy_approved: bool = False,
) -> tuple[CommodityRiskGuard, CommodityLocalJournal, Ed25519PrivateKey]:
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
        expected_device_id=device_id,
        expected_account_id=account_id,
    )
    lease = sign_commodity_lease_bundle(
        {
            "leaseId": "LEASE-RISK-1",
            "iss": "apex-sniper-saas",
            "userId": "USR-1",
            "licenseId": "LIC-1",
            "licenseCode": "CMDTY-VIP",
            "deviceId": device_id,
            "entitlementVersion": 1,
            "effectiveStatus": "ACTIVE",
            "canExecuteNewTrades": True,
            "commodity": {
                "enabled": True,
                "allowPaper": True,
                "allowDemo": True,
                "allowLive": allow_live_lease,
            },
            "issuedAt": now_utc.isoformat(),
            "leaseExpiresAt": (now_utc + timedelta(minutes=15)).isoformat(),
            "offlineGraceExpiresAt": (now_utc + timedelta(hours=2)).isoformat(),
        },
        priv,
    )
    policy = sign_commodity_policy_bundle(
        {
            "policyId": "POL-RISK-1",
            "iss": "apex-sniper-saas",
            "accountId": account_id,
            "deviceId": device_id,
            "policyVersion": 1,
            "assignedCapitalTier": "TIER_2_MICRO_MINI_200M_500M",
            "liveTradingApproved": live_policy_approved,
            "killSwitchLatched": False,
            "riskPerTradePct": "0.005",
            "dailyLossLimitPct": "0.02",
            "maxDrawdownPct": "0.05",
            "maxExposurePerInstrumentPct": "0.30",
            "maxSingleContractMarginPct": "0.35",
            "preFndCutoffHours": "48",
            "dynamicNanoDownshiftEnabled": True,
            "maxDownshiftNanoLots": 5,
            "issuedAt": now_utc.isoformat(),
            "expiresAt": (now_utc + timedelta(hours=2)).isoformat(),
        },
        priv,
    )
    verifier.verify_and_install_lease(lease)
    verifier.verify_and_install_risk_policy(policy)

    journal = CommodityLocalJournal(os.path.join(tmpdir, "risk_test.db"))
    guard = CommodityRiskGuard(
        journal=journal,
        lease_verifier=verifier,
        tier_router=CapitalTierRouter(CapitalTierPolicyConfig()),
        risk_limits=RiskLimitsConfig(),
    )
    return guard, journal, priv


def _make_acct(
    equity_vnd: str,
    now_utc: datetime,
    *,
    account_id: str = "MXV-RISK-01",
    account_mode: str = "PAPER",
    margin_used_vnd: str = "0",
) -> BrokerAccountSnapshot:
    eq = Decimal(equity_vnd)
    used = Decimal(margin_used_vnd)
    return BrokerAccountSnapshot(
        account_id=account_id,
        provider_code="PAPER_SIM",
        account_mode=account_mode,
        base_currency="VND",
        cash_balance_vnd=eq,
        equity_vnd=eq,
        unrealized_pnl_vnd=Decimal("0"),
        realized_pnl_vnd=Decimal("0"),
        initial_margin_used_vnd=used,
        maintenance_margin_used_vnd=Decimal("0"),
        available_margin_vnd=eq - used,
        fx_rate_usd_vnd=Decimal("25850"),
        as_of_utc=now_utc,
    )


def _fresh_quotes(now_utc: datetime, account_id: str = "MXV-RISK-01") -> dict[str, NormalizedQuote]:
    return {
        "SI5COH27": NormalizedQuote(
            provider="PAPER_SIM",
            account_or_entitlement_scope=account_id,
            instrument_id="SI5COH27",
            bid=Decimal("30.500"),
            ask=Decimal("30.505"),
            last=Decimal("30.500"),
            volume=Decimal("10"),
            provider_timestamp=now_utc,
            received_at_utc=now_utc,
            sequence_number=1,
            quality_status=QuoteQualityStatus.OK.value,
        ),
        "SILH27": NormalizedQuote(
            provider="PAPER_SIM",
            account_or_entitlement_scope=account_id,
            instrument_id="SILH27",
            bid=Decimal("30.500"),
            ask=Decimal("30.505"),
            last=Decimal("30.500"),
            volume=Decimal("10"),
            provider_timestamp=now_utc,
            received_at_utc=now_utc,
            sequence_number=1,
            quality_status=QuoteQualityStatus.OK.value,
        ),
        "XCH27": NormalizedQuote(
            provider="PAPER_SIM",
            account_or_entitlement_scope=account_id,
            instrument_id="XCH27",
            bid=Decimal("450.000"),
            ask=Decimal("450.125"),
            last=Decimal("450.000"),
            volume=Decimal("10"),
            provider_timestamp=now_utc,
            received_at_utc=now_utc,
            sequence_number=1,
            quality_status=QuoteQualityStatus.OK.value,
        ),
    }


class Test04SilverCapitalTiersAndRisk(unittest.TestCase):
    def test_three_capital_tiers_dynamic_nano_downshift_and_hysteresis(self) -> None:
        # Wednesday 16:00 UTC -> OPEN across ACM, COMEX, and CBOT day session (10:00 CST)
        now_utc = datetime(2026, 12, 23, 16, 0, 0, tzinfo=timezone.utc)
        catalog = build_mxv_paper_catalog_v1(Decimal("25850"))
        quotes = _fresh_quotes(now_utc)

        with tempfile.TemporaryDirectory() as tmpdir:
            guard, journal, _ = _build_signed_guard(tmpdir, now_utc=now_utc)
            try:
                # --------------------------------------------------------------
                # 1. TIER 1 (< 200M VND, e.g. 150M VND): allows SI5CO, blocks SIL & XC
                # --------------------------------------------------------------
                acct_t1 = _make_acct("150000000", now_utc)
                dec_t1_nano = guard.evaluate_pre_trade(
                    order=OrderRequest(
                        account_id="MXV-RISK-01",
                        instrument_id="SI5COH27",
                        cl_order_id="T1_NANO_OK",
                        idempotency_key="IDEM_T1_NANO_OK",
                        side=OrderSide.BUY.value,
                        order_type=OrderType.MARKET.value,
                        qty_lots=1,
                        stop_loss_ticks=20,
                    ),
                    catalog=catalog,
                    quotes=quotes,
                    account_snapshot=acct_t1,
                    open_positions=[],
                    working_orders=[],
                    now_utc=now_utc,
                )
                self.assertTrue(dec_t1_nano.allowed)
                self.assertEqual(dec_t1_nano.capital_tier, CapitalTier.TIER_1_NANO_UNDER_200M)

                for forbidden_sym in ("SILH27", "XCH27"):
                    dec_forbid = guard.evaluate_pre_trade(
                        order=OrderRequest(
                            account_id="MXV-RISK-01",
                            instrument_id=forbidden_sym,
                            cl_order_id=f"T1_BLK_{forbidden_sym}",
                            idempotency_key=f"IDEM_T1_BLK_{forbidden_sym}",
                            side="BUY",
                            order_type="MARKET",
                            qty_lots=1,
                        ),
                        catalog=catalog,
                        quotes=quotes,
                        account_snapshot=acct_t1,
                        open_positions=[],
                        working_orders=[],
                        now_utc=now_utc,
                    )
                    self.assertFalse(dec_forbid.allowed)
                    self.assertEqual(dec_forbid.reason_code, "CAPITAL_TIER_INSTRUMENT_FORBIDDEN")

                # --------------------------------------------------------------
                # 2. TIER 2 (200M-500M VND, e.g. 260M VND):
                #    - Allows XC Mini Corn directly
                #    - Auto DOWN-SHIFTS 1 lot SILH27 (179.9M margin = 69.2% > 35%) -> SI5COH27!
                # --------------------------------------------------------------
                acct_t2 = _make_acct("260000000", now_utc)
                dec_t2_xc = guard.evaluate_pre_trade(
                    order=OrderRequest(
                        account_id="MXV-RISK-01",
                        instrument_id="XCH27",
                        cl_order_id="T2_XC_OK",
                        idempotency_key="IDEM_T2_XC_OK",
                        side="BUY",
                        order_type="MARKET",
                        qty_lots=1,
                        stop_loss_ticks=20,
                    ),
                    catalog=catalog,
                    quotes=quotes,
                    account_snapshot=acct_t2,
                    open_positions=[],
                    working_orders=[],
                    now_utc=now_utc,
                )
                self.assertTrue(dec_t2_xc.allowed)
                self.assertFalse(dec_t2_xc.downshifted)
                self.assertEqual(dec_t2_xc.capital_tier, CapitalTier.TIER_2_MICRO_MINI_200M_500M)

                dec_t2_sil_downshift = guard.evaluate_pre_trade(
                    order=OrderRequest(
                        account_id="MXV-RISK-01",
                        instrument_id="SILH27",
                        cl_order_id="T2_SIL_DS",
                        idempotency_key="IDEM_T2_SIL_DS",
                        side="BUY",
                        order_type="MARKET",
                        qty_lots=1,
                        stop_loss_ticks=20,
                    ),
                    catalog=catalog,
                    quotes=quotes,
                    account_snapshot=acct_t2,
                    open_positions=[],
                    working_orders=[],
                    now_utc=now_utc,
                )
                self.assertTrue(dec_t2_sil_downshift.allowed)
                self.assertTrue(dec_t2_sil_downshift.downshifted)
                self.assertEqual(
                    dec_t2_sil_downshift.reason_code, "DYNAMIC_SILVER_NANO_DOWNSHIFT"
                )
                assert dec_t2_sil_downshift.approved_order is not None
                self.assertEqual(dec_t2_sil_downshift.approved_order.instrument_id, "SI5COH27")
                self.assertGreaterEqual(dec_t2_sil_downshift.approved_order.qty_lots, 2)
                self.assertLessEqual(dec_t2_sil_downshift.approved_order.qty_lots, 5)

                # If no active SI5CO contract exists when SIL needs down-shift -> MUST block SIL
                catalog_no_nano = {k: v for k, v in catalog.items() if k != "SI5COH27"}
                dec_no_nano = guard.evaluate_pre_trade(
                    order=OrderRequest(
                        account_id="MXV-RISK-01",
                        instrument_id="SILH27",
                        cl_order_id="T2_SIL_NONANO",
                        idempotency_key="IDEM_T2_SIL_NONANO",
                        side="BUY",
                        order_type="MARKET",
                        qty_lots=1,
                    ),
                    catalog=catalog_no_nano,
                    quotes=quotes,
                    account_snapshot=acct_t2,
                    open_positions=[],
                    working_orders=[],
                    now_utc=now_utc,
                )
                self.assertFalse(dec_no_nano.allowed)
                self.assertEqual(
                    dec_no_nano.reason_code, "SIL_DOWNSHIFT_NO_ACTIVE_NANO_CONTRACT"
                )

                # Also verify Tier 2 allows SIL directly when SIL margin <= 30%/35% (e.g. calm margin regime)
                calm_sil = replace(
                    catalog["SILH27"],
                    initial_margin_exchange_usd=Decimal("3200"),
                    effective_initial_margin_vnd=Decimal("99264000"),
                    maintenance_margin_vnd=Decimal("84374400"),
                )
                calm_cat = dict(catalog, SILH27=calm_sil)
                acct_t2_450m = _make_acct("450000000", now_utc)
                dec_t2_sil_direct = guard.evaluate_pre_trade(
                    order=OrderRequest(
                        account_id="MXV-RISK-01",
                        instrument_id="SILH27",
                        cl_order_id="T2_SIL_DIRECT",
                        idempotency_key="IDEM_T2_SIL_DIRECT",
                        side="BUY",
                        order_type="MARKET",
                        qty_lots=1,
                        stop_loss_ticks=15,
                    ),
                    catalog=calm_cat,
                    quotes=quotes,
                    account_snapshot=acct_t2_450m,
                    open_positions=[],
                    working_orders=[],
                    now_utc=now_utc,
                )
                self.assertTrue(dec_t2_sil_direct.allowed)
                self.assertFalse(dec_t2_sil_direct.downshifted)
                assert dec_t2_sil_direct.approved_order is not None
                self.assertEqual(dec_t2_sil_direct.approved_order.instrument_id, "SILH27")

                # --------------------------------------------------------------
                # 3. HYSTERESIS BUFFER (±10M VND) & DRAIN_AND_PROTECT
                # --------------------------------------------------------------
                # Account is currently in TIER_2; dip to 195M VND (within 200M - 10M = 190M buffer)
                # MUST stay in TIER_2 and NEVER force-close open positions!
                tier_195m, action_195m = guard.tier_router.update_tier(
                    "MXV-RISK-01", Decimal("195000000")
                )
                self.assertEqual(tier_195m, CapitalTier.TIER_2_MICRO_MINI_200M_500M)
                self.assertEqual(action_195m, "DRAIN_AND_PROTECT")

                # Dip further to 185M VND (< 190M) downgrades to TIER_1 with DRAIN_AND_PROTECT
                tier_185m, action_185m = guard.tier_router.update_tier(
                    "MXV-RISK-01", Decimal("185000000")
                )
                self.assertEqual(tier_185m, CapitalTier.TIER_1_NANO_UNDER_200M)
                self.assertEqual(action_185m, "DRAIN_AND_PROTECT")

                # --------------------------------------------------------------
                # 4. TIER 3 (> 500M VND, e.g. 750M VND): Bespoke Advisory Mode
                # --------------------------------------------------------------
                acct_t3 = _make_acct("750000000", now_utc)
                dec_t3_blocked = guard.evaluate_pre_trade(
                    order=OrderRequest(
                        account_id="MXV-RISK-01",
                        instrument_id="SILH27",
                        cl_order_id="T3_NO_MANDATE",
                        idempotency_key="IDEM_T3_NO_MANDATE",
                        side="BUY",
                        order_type="MARKET",
                        qty_lots=1,
                    ),
                    catalog=catalog,
                    quotes=quotes,
                    account_snapshot=acct_t3,
                    open_positions=[],
                    working_orders=[],
                    now_utc=now_utc,
                )
                self.assertFalse(dec_t3_blocked.allowed)
                self.assertEqual(
                    dec_t3_blocked.reason_code, "BESPOKE_ADVISORY_APPROVAL_REQUIRED"
                )

                # Install valid signed & customer-confirmed AdvisoryMandate -> ALLOWED
                valid_checksum = compute_advisory_mandate_checksum(
                    mandate_id="MANDATE-01",
                    account_id="MXV-RISK-01",
                    profile_version=1,
                    approved_symbols=("SILH27", "SI5COH27"),
                    max_lots_per_symbol={"SILH27": 2, "SI5COH27": 5},
                )
                mandate = AdvisoryMandate(
                    mandate_id="MANDATE-01",
                    account_id="MXV-RISK-01",
                    profile_version=1,
                    approved_symbols=("SILH27", "SI5COH27"),
                    max_lots_per_symbol={"SILH27": 2, "SI5COH27": 5},
                    advisor_approved=True,
                    customer_confirmed=True,
                    checksum_sha256=valid_checksum,
                    expires_at_utc=now_utc + timedelta(days=30),
                )
                guard.tier_router.install_advisory_mandate(mandate)

                dec_t3_ok = guard.evaluate_pre_trade(
                    order=OrderRequest(
                        account_id="MXV-RISK-01",
                        instrument_id="SILH27",
                        cl_order_id="T3_MANDATE_OK",
                        idempotency_key="IDEM_T3_MANDATE_OK",
                        side="BUY",
                        order_type="MARKET",
                        qty_lots=1,
                        stop_loss_ticks=20,
                    ),
                    catalog=catalog,
                    quotes=quotes,
                    account_snapshot=acct_t3,
                    open_positions=[],
                    working_orders=[],
                    now_utc=now_utc,
                )
                self.assertTrue(dec_t3_ok.allowed)
                self.assertEqual(dec_t3_ok.capital_tier, CapitalTier.TIER_3_BESPOKE_OVER_500M)
            finally:
                journal.close()

    def test_stale_feed_fat_finger_margin_fnd_cutoff_and_kill_switch(self) -> None:
        now_utc = datetime(2026, 12, 23, 16, 0, 0, tzinfo=timezone.utc)
        catalog = build_mxv_paper_catalog_v1(Decimal("25850"))
        quotes = _fresh_quotes(now_utc)
        acct = _make_acct("150000000", now_utc)

        with tempfile.TemporaryDirectory() as tmpdir:
            guard, journal, _ = _build_signed_guard(tmpdir, now_utc=now_utc)
            try:
                # 1. Stale feed rejection (> 5000 ms old)
                stale_quotes = dict(
                    quotes,
                    SI5COH27=replace(
                        quotes["SI5COH27"],
                        provider_timestamp=now_utc - timedelta(seconds=12),
                    ),
                )
                res_stale = guard.evaluate_pre_trade(
                    order=OrderRequest(
                        account_id="MXV-RISK-01",
                        instrument_id="SI5COH27",
                        cl_order_id="CL_STALE",
                        idempotency_key="IDEM_STALE",
                        side="BUY",
                        order_type="MARKET",
                        qty_lots=1,
                    ),
                    catalog=catalog,
                    quotes=stale_quotes,
                    account_snapshot=acct,
                    open_positions=[],
                    working_orders=[],
                    now_utc=now_utc,
                )
                self.assertFalse(res_stale.allowed)
                self.assertEqual(res_stale.reason_code, "STALE_OR_DEGRADED_MARKET_DATA")

                # 2. Fat-finger price deviation rejection (mid=30.5025, limit=32.000 -> +300 ticks > 40 ticks)
                res_fat = guard.evaluate_pre_trade(
                    order=OrderRequest(
                        account_id="MXV-RISK-01",
                        instrument_id="SI5COH27",
                        cl_order_id="CL_FAT",
                        idempotency_key="IDEM_FAT",
                        side="BUY",
                        order_type="LIMIT",
                        qty_lots=1,
                        limit_price=Decimal("32.000"),
                    ),
                    catalog=catalog,
                    quotes=quotes,
                    account_snapshot=acct,
                    open_positions=[],
                    working_orders=[],
                    now_utc=now_utc,
                )
                self.assertFalse(res_fat.allowed)
                self.assertEqual(res_fat.reason_code, "FAT_FINGER_PRICE_DEVIATION_EXCEEDED")

                # 3. MXV 120% margin availability failure (only 5M VND available < 10.857M VND required)
                tight_acct = _make_acct(
                    "150000000", now_utc, margin_used_vnd="145000000"
                )
                res_margin = guard.evaluate_pre_trade(
                    order=OrderRequest(
                        account_id="MXV-RISK-01",
                        instrument_id="SI5COH27",
                        cl_order_id="CL_MARGIN_FAIL",
                        idempotency_key="IDEM_MARGIN_FAIL",
                        side="BUY",
                        order_type="MARKET",
                        qty_lots=1,
                    ),
                    catalog=catalog,
                    quotes=quotes,
                    account_snapshot=tight_acct,
                    open_positions=[],
                    working_orders=[],
                    now_utc=now_utc,
                )
                self.assertFalse(res_margin.allowed)
                self.assertEqual(res_margin.reason_code, "INSUFFICIENT_AVAILABLE_MXV_MARGIN")

                # 4. Pre-FND / mandatory close cutoff failure (20 hours left <= 48h cutoff)
                expiring_nano = replace(
                    catalog["SI5COH27"],
                    mandatory_close_at_utc=now_utc + timedelta(hours=20),
                )
                res_fnd = guard.evaluate_pre_trade(
                    order=OrderRequest(
                        account_id="MXV-RISK-01",
                        instrument_id="SI5COH27",
                        cl_order_id="CL_FND_FAIL",
                        idempotency_key="IDEM_FND_FAIL",
                        side="BUY",
                        order_type="MARKET",
                        qty_lots=1,
                    ),
                    catalog=dict(catalog, SI5COH27=expiring_nano),
                    quotes=quotes,
                    account_snapshot=acct,
                    open_positions=[],
                    working_orders=[],
                    now_utc=now_utc,
                )
                self.assertFalse(res_fnd.allowed)
                self.assertEqual(res_fnd.reason_code, "PRE_FND_MANDATORY_CLOSE_CUTOFF")

                # 5. Kill-Switch latched blocks all new entries while permitting risk-reducing close
                guard.latch_kill_switch("UNIT_TEST_KILL_SWITCH", account_id="MXV-RISK-01")
                res_ks = guard.evaluate_pre_trade(
                    order=OrderRequest(
                        account_id="MXV-RISK-01",
                        instrument_id="SI5COH27",
                        cl_order_id="CL_KS_BLK",
                        idempotency_key="IDEM_KS_BLK",
                        side="BUY",
                        order_type="MARKET",
                        qty_lots=1,
                    ),
                    catalog=catalog,
                    quotes=quotes,
                    account_snapshot=acct,
                    open_positions=[],
                    working_orders=[],
                    now_utc=now_utc,
                )
                self.assertFalse(res_ks.allowed)
                self.assertEqual(res_ks.reason_code, "KILL_SWITCH_LATCHED")

                res_close = guard.evaluate_pre_trade(
                    order=OrderRequest(
                        account_id="MXV-RISK-01",
                        instrument_id="SI5COH27",
                        cl_order_id="CL_KS_CLOSE_OK",
                        idempotency_key="IDEM_KS_CLOSE_OK",
                        side="SELL",
                        order_type="MARKET",
                        qty_lots=1,
                        is_risk_reducing=True,
                    ),
                    catalog=catalog,
                    quotes=quotes,
                    account_snapshot=acct,
                    open_positions=[],
                    working_orders=[],
                    now_utc=now_utc,
                )
                self.assertTrue(res_close.allowed)
            finally:
                journal.close()

    def test_live_feature_flag_gate_daily_loss_drawdown_and_risk_per_trade(self) -> None:
        now_utc = datetime(2026, 12, 23, 16, 0, 0, tzinfo=timezone.utc)
        catalog = build_mxv_paper_catalog_v1(Decimal("25850"))
        quotes = _fresh_quotes(now_utc)
        live_acct = _make_acct("150000000", now_utc, account_mode="LIVE")
        paper_acct = _make_acct("150000000", now_utc, account_mode="PAPER")

        with tempfile.TemporaryDirectory() as tmpdir:
            # Lease allows live, but policy has liveTradingApproved=False -> MUST BLOCK LIVE!
            guard, journal, _ = _build_signed_guard(
                tmpdir,
                now_utc=now_utc,
                allow_live_lease=True,
                live_policy_approved=False,
            )
            try:
                res_live_blocked = guard.evaluate_pre_trade(
                    order=OrderRequest(
                        account_id="MXV-RISK-01",
                        instrument_id="SI5COH27",
                        cl_order_id="CL_LIVE_FLAG_BLK",
                        idempotency_key="IDEM_LIVE_FLAG_BLK",
                        side="BUY",
                        order_type="MARKET",
                        qty_lots=1,
                    ),
                    catalog=catalog,
                    quotes=quotes,
                    account_snapshot=live_acct,
                    open_positions=[],
                    working_orders=[],
                    now_utc=now_utc,
                )
                self.assertFalse(res_live_blocked.allowed)
                self.assertEqual(
                    res_live_blocked.reason_code, "LIVE_TRADING_FEATURE_FLAG_NOT_APPROVED"
                )

                # Risk-per-trade exceeded: 150M * 0.5% = 750,000 VND max; 100 ticks * 12,925 * 1 lot = 1,292,500 VND
                res_rpt = guard.evaluate_pre_trade(
                    order=OrderRequest(
                        account_id="MXV-RISK-01",
                        instrument_id="SI5COH27",
                        cl_order_id="CL_RPT_BLK",
                        idempotency_key="IDEM_RPT_BLK",
                        side="BUY",
                        order_type="MARKET",
                        qty_lots=1,
                        stop_loss_ticks=100,
                    ),
                    catalog=catalog,
                    quotes=quotes,
                    account_snapshot=paper_acct,
                    open_positions=[],
                    working_orders=[],
                    now_utc=now_utc,
                )
                self.assertFalse(res_rpt.allowed)
                self.assertEqual(res_rpt.reason_code, "RISK_PER_TRADE_EXCEEDED")

                # Daily loss limit (2.0%) circuit breaker
                res_dl = guard.evaluate_pre_trade(
                    order=OrderRequest(
                        account_id="MXV-RISK-01",
                        instrument_id="SI5COH27",
                        cl_order_id="CL_DL_BLK",
                        idempotency_key="IDEM_DL_BLK",
                        side="BUY",
                        order_type="MARKET",
                        qty_lots=1,
                    ),
                    catalog=catalog,
                    quotes=quotes,
                    account_snapshot=paper_acct,
                    open_positions=[],
                    working_orders=[],
                    daily_loss_pct=Decimal("0.021"),
                    now_utc=now_utc,
                )
                self.assertFalse(res_dl.allowed)
                self.assertEqual(res_dl.reason_code, "DAILY_LOSS_LIMIT_REACHED")

                # Max drawdown (5.0%) circuit breaker
                res_dd = guard.evaluate_pre_trade(
                    order=OrderRequest(
                        account_id="MXV-RISK-01",
                        instrument_id="SI5COH27",
                        cl_order_id="CL_DD_BLK",
                        idempotency_key="IDEM_DD_BLK",
                        side="BUY",
                        order_type="MARKET",
                        qty_lots=1,
                    ),
                    catalog=catalog,
                    quotes=quotes,
                    account_snapshot=paper_acct,
                    open_positions=[],
                    working_orders=[],
                    current_drawdown_pct=Decimal("0.052"),
                    now_utc=now_utc,
                )
                self.assertFalse(res_dd.allowed)
                self.assertEqual(res_dd.reason_code, "MAX_DRAWDOWN_LIMIT_REACHED")
            finally:
                journal.close()


if __name__ == "__main__":
    unittest.main()
