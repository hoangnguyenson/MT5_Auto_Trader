from __future__ import annotations

import base64
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import json
from typing import Any, Dict, List, Optional, Tuple

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import (
    Ed25519PrivateKey,
    Ed25519PublicKey,
)

from commodity_quant.market_data.models import ensure_decimal, ensure_utc, parse_iso_utc

MAX_OFFLINE_GRACE_SECONDS = 2 * 3600
DRAIN_AND_PROTECT_ACTION = "DRAIN_AND_PROTECT_DO_NOT_FORCE_CLOSE_OPEN_POSITIONS"


def _b64url_encode(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def _b64url_decode(data: str) -> bytes:
    padded = data + "=" * ((4 - len(data) % 4) % 4)
    return base64.urlsafe_b64decode(padded.encode("ascii"))


@dataclass(frozen=True)
class CommodityLeaseEntitlements:
    enabled: bool
    allow_paper: bool
    allow_demo: bool
    allow_live: bool


@dataclass(frozen=True)
class VerifiedCommodityLease:
    lease_id: str
    user_id: str
    license_id: str
    license_code: str
    device_id: str
    entitlement_version: int
    effective_status: str
    can_execute_new_trades: bool
    commodity: CommodityLeaseEntitlements
    allowed_strategies: Tuple[str, ...]
    issued_at_utc: datetime
    lease_expires_at_utc: datetime
    offline_grace_expires_at_utc: datetime


@dataclass(frozen=True)
class VerifiedCommodityRiskPolicy:
    policy_id: str
    account_id: str
    device_id: str
    policy_version: int
    assigned_capital_tier: str
    live_trading_approved: bool
    kill_switch_latched: bool
    risk_per_trade_pct: Decimal
    daily_loss_limit_pct: Decimal
    max_drawdown_pct: Decimal
    max_exposure_per_instrument_pct: Decimal
    max_single_contract_margin_pct: Decimal
    pre_fnd_cutoff_hours: Decimal
    dynamic_nano_downshift_enabled: bool
    max_downshift_nano_lots: int
    max_order_qty_lots: int
    max_position_lots_per_instrument: int
    max_simultaneous_positions: int
    max_concurrent_working_orders: int
    issued_at_utc: datetime
    expires_at_utc: datetime
    advisory_mandate_payload: Optional[Dict[str, Any]] = field(default=None)


def sign_commodity_lease_bundle(
    payload: Dict[str, Any],
    server_private_key: Ed25519PrivateKey,
    kid: str = "lease-ed25519-v1",
) -> Dict[str, Any]:
    """
    Mints an Ed25519-signed `APEX-LEASE-V1.<payloadBase64Url>` bundle matching SaaS Backend `crypto.ts`.
    """
    payload_b64 = _b64url_encode(
        json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    )
    sig_bytes = server_private_key.sign(f"APEX-LEASE-V1.{payload_b64}".encode("utf-8"))
    return {
        "kid": kid,
        "alg": "EdDSA",
        "payloadBase64Url": payload_b64,
        "signatureBase64Url": _b64url_encode(sig_bytes),
        "payload": payload,
    }


def sign_commodity_policy_bundle(
    payload: Dict[str, Any],
    server_private_key: Ed25519PrivateKey,
    kid: str = "cmdty-policy-ed25519-v1",
) -> Dict[str, Any]:
    """
    Mints an Ed25519-signed `APEX-CMDTY-POLICY-V1.<payloadBase64Url>` bundle matching SaaS Backend.
    """
    payload_b64 = _b64url_encode(
        json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    )
    sig_bytes = server_private_key.sign(f"APEX-CMDTY-POLICY-V1.{payload_b64}".encode("utf-8"))
    return {
        "kid": kid,
        "alg": "EdDSA",
        "payloadBase64Url": payload_b64,
        "signatureBase64Url": _b64url_encode(sig_bytes),
        "payload": payload,
    }


class CommodityLeaseAndPolicyVerifier:
    """
    Cryptographically verifies BOTH:
    1. `APEX-LEASE-V1.<payloadBase64Url>` (Entitlement Lease; hard `<= 2h` offline grace cap;
       checks `commodity.enabled`, `commodity.allowPaper`, `commodity.allowDemo`, `commodity.allowLive`).
    2. `APEX-CMDTY-POLICY-V1.<payloadBase64Url>` (`CommodityRiskPolicy`; enforces monotonic version
       pinning, `accountId` & `deviceId` binding, and TTL expiry).

    FAIL-SAFE DISCONNECT INVARIANT (`DRAIN_AND_PROTECT`):
    Cloud connectivity loss or lease/policy expiry immediately blocks new risk-increasing order entries
    once the bounded offline grace expires, and NEVER force-closes existing customer open positions.
    """

    def __init__(
        self,
        *,
        server_ed25519_public_key_pem: str,
        expected_device_id: str,
        expected_account_id: Optional[str] = None,
    ):
        pub_key = serialization.load_pem_public_key(
            server_ed25519_public_key_pem.strip().encode("utf-8")
        )
        if not isinstance(pub_key, Ed25519PublicKey):
            raise ValueError("Server verification key must be an Ed25519 public key.")
        self._server_pub_key = pub_key
        self._expected_device_id = expected_device_id
        self._expected_account_id = expected_account_id

        self._current_lease: Optional[VerifiedCommodityLease] = None
        self._policies_by_account: Dict[str, VerifiedCommodityRiskPolicy] = {}
        self._pinned_policy_versions: Dict[str, int] = {}

    @property
    def current_lease(self) -> Optional[VerifiedCommodityLease]:
        return self._current_lease

    def get_current_policy(self, account_id: str) -> Optional[VerifiedCommodityRiskPolicy]:
        return self._policies_by_account.get(account_id)

    def verify_and_install_lease(self, signed_bundle: Dict[str, Any]) -> VerifiedCommodityLease:
        payload_b64 = str(signed_bundle.get("payloadBase64Url") or "")
        sig_b64 = str(signed_bundle.get("signatureBase64Url") or "")
        if not payload_b64 or not sig_b64:
            raise ValueError("Malformed signed entitlement lease bundle.")

        signing_input = f"APEX-LEASE-V1.{payload_b64}".encode("utf-8")
        sig_bytes = _b64url_decode(sig_b64)

        try:
            self._server_pub_key.verify(sig_bytes, signing_input)
        except InvalidSignature as exc:
            raise ValueError("Invalid Ed25519 signature on APEX-LEASE-V1 bundle.") from exc

        payload = json.loads(_b64url_decode(payload_b64).decode("utf-8"))
        if payload.get("iss") != "apex-sniper-saas":
            raise ValueError("Untrusted entitlement lease issuer.")
        if str(payload.get("deviceId") or "") != self._expected_device_id:
            raise ValueError("Entitlement lease deviceId mismatch (anti-replay across devices).")

        issued_at = parse_iso_utc(str(payload["issuedAt"]), "issuedAt")
        lease_exp = parse_iso_utc(str(payload["leaseExpiresAt"]), "leaseExpiresAt")
        raw_grace_exp = parse_iso_utc(
            str(payload["offlineGraceExpiresAt"]), "offlineGraceExpiresAt"
        )

        # Defense-in-depth cap: offline grace window can NEVER exceed issued_at + 2 hours!
        max_grace = issued_at + timedelta(seconds=MAX_OFFLINE_GRACE_SECONDS)
        bounded_grace_exp = min(raw_grace_exp, max_grace)

        cmdty_obj = payload.get("commodity")
        if isinstance(cmdty_obj, dict):
            cmdty_ent = CommodityLeaseEntitlements(
                enabled=bool(cmdty_obj.get("enabled", False)),
                allow_paper=bool(cmdty_obj.get("allowPaper", False)),
                allow_demo=bool(cmdty_obj.get("allowDemo", False)),
                allow_live=bool(cmdty_obj.get("allowLive", False)),
            )
        else:
            cmdty_ent = CommodityLeaseEntitlements(
                enabled=bool(payload.get("commodityEnabled", False)),
                allow_paper=bool(payload.get("commodityAllowPaper", False)),
                allow_demo=bool(payload.get("commodityAllowDemo", False)),
                allow_live=bool(payload.get("commodityAllowLive", False)),
            )

        verified = VerifiedCommodityLease(
            lease_id=str(payload["leaseId"]),
            user_id=str(payload["userId"]),
            license_id=str(payload["licenseId"]),
            license_code=str(payload["licenseCode"]),
            device_id=str(payload["deviceId"]),
            entitlement_version=int(payload["entitlementVersion"]),
            effective_status=str(payload["effectiveStatus"]),
            can_execute_new_trades=bool(payload["canExecuteNewTrades"]),
            commodity=cmdty_ent,
            allowed_strategies=tuple(str(s) for s in (payload.get("allowedStrategies") or [])),
            issued_at_utc=issued_at,
            lease_expires_at_utc=lease_exp,
            offline_grace_expires_at_utc=bounded_grace_exp,
        )
        self._current_lease = verified
        return verified

    def verify_and_install_risk_policy(
        self,
        signed_bundle: Dict[str, Any],
        *,
        allow_admin_version_reset: bool = False,
    ) -> VerifiedCommodityRiskPolicy:
        payload_b64 = str(signed_bundle.get("payloadBase64Url") or "")
        sig_b64 = str(signed_bundle.get("signatureBase64Url") or "")
        if not payload_b64 or not sig_b64:
            raise ValueError("Malformed signed commodity risk policy bundle.")

        signing_input = f"APEX-CMDTY-POLICY-V1.{payload_b64}".encode("utf-8")
        sig_bytes = _b64url_decode(sig_b64)

        try:
            self._server_pub_key.verify(sig_bytes, signing_input)
        except InvalidSignature as exc:
            raise ValueError("Invalid Ed25519 signature on APEX-CMDTY-POLICY-V1 bundle.") from exc

        payload = json.loads(_b64url_decode(payload_b64).decode("utf-8"))
        if payload.get("iss") != "apex-sniper-saas":
            raise ValueError("Untrusted commodity policy issuer.")

        device_id = str(payload.get("deviceId") or "")
        if device_id != self._expected_device_id:
            raise ValueError("Commodity policy deviceId mismatch.")

        account_id = str(payload.get("accountId") or "")
        if not account_id:
            raise ValueError("Commodity policy missing accountId.")
        if self._expected_account_id is not None and account_id != self._expected_account_id:
            raise ValueError(
                f"Commodity policy accountId mismatch: expected {self._expected_account_id}, got {account_id}."
            )

        policy_version = int(payload["policyVersion"])
        prev_pinned = self._pinned_policy_versions.get(account_id)
        if (
            prev_pinned is not None
            and policy_version < prev_pinned
            and not allow_admin_version_reset
        ):
            raise ValueError(
                f"Commodity policy downgrade rejected (received v{policy_version} < pinned v{prev_pinned})."
            )

        issued_at = parse_iso_utc(str(payload["issuedAt"]), "issuedAt")
        raw_exp = parse_iso_utc(str(payload["expiresAt"]), "expiresAt")
        # Bound offline policy TTL to <= 2 hours from issuedAt as well
        bounded_exp = min(raw_exp, issued_at + timedelta(seconds=MAX_OFFLINE_GRACE_SECONDS))

        verified_policy = VerifiedCommodityRiskPolicy(
            policy_id=str(payload["policyId"]),
            account_id=account_id,
            device_id=device_id,
            policy_version=policy_version,
            assigned_capital_tier=str(payload["assignedCapitalTier"]),
            live_trading_approved=bool(payload.get("liveTradingApproved", False)),
            kill_switch_latched=bool(payload.get("killSwitchLatched", False)),
            risk_per_trade_pct=ensure_decimal(
                payload.get("riskPerTradePct", "0.005"), "riskPerTradePct"
            ),
            daily_loss_limit_pct=ensure_decimal(
                payload.get("dailyLossLimitPct", "0.02"), "dailyLossLimitPct"
            ),
            max_drawdown_pct=ensure_decimal(
                payload.get("maxDrawdownPct", "0.05"), "maxDrawdownPct"
            ),
            max_exposure_per_instrument_pct=ensure_decimal(
                payload.get("maxExposurePerInstrumentPct", "0.30"),
                "maxExposurePerInstrumentPct",
            ),
            max_single_contract_margin_pct=ensure_decimal(
                payload.get("maxSingleContractMarginPct", "0.35"),
                "maxSingleContractMarginPct",
            ),
            pre_fnd_cutoff_hours=ensure_decimal(
                payload.get("preFndCutoffHours", "48"), "preFndCutoffHours"
            ),
            dynamic_nano_downshift_enabled=bool(
                payload.get("dynamicNanoDownshiftEnabled", True)
            ),
            max_downshift_nano_lots=int(payload.get("maxDownshiftNanoLots", 5)),
            max_order_qty_lots=int(payload.get("maxOrderQtyLots", 5)),
            max_position_lots_per_instrument=int(
                payload.get("maxPositionLotsPerInstrument", 5)
            ),
            max_simultaneous_positions=int(payload.get("maxSimultaneousPositions", 3)),
            max_concurrent_working_orders=int(payload.get("maxConcurrentWorkingOrders", 5)),
            issued_at_utc=issued_at,
            expires_at_utc=bounded_exp,
            advisory_mandate_payload=(
                dict(payload["advisoryMandate"])
                if isinstance(payload.get("advisoryMandate"), dict)
                else None
            ),
        )
        self._policies_by_account[account_id] = verified_policy
        self._pinned_policy_versions[account_id] = policy_version
        return verified_policy

    def can_open_new_commodity_trades(
        self,
        *,
        account_id: str,
        account_mode: str,
        cloud_online: bool,
        strategy_id: Optional[str] = None,
        now_utc: Optional[datetime] = None,
    ) -> Tuple[bool, str]:
        now = ensure_utc(now_utc, "now_utc") if now_utc else datetime.now(timezone.utc)
        lease = self._current_lease
        if lease is None:
            return False, "NO_VERIFIED_ENTITLEMENT_LEASE"

        if not lease.can_execute_new_trades:
            return False, f"LEASE_TRADING_DISABLED:{lease.effective_status}"

        if not lease.commodity.enabled:
            return False, "COMMODITY_DOMAIN_NOT_ENTITLED"

        if cloud_online:
            if now > lease.lease_expires_at_utc:
                return False, "ONLINE_LEASE_TTL_EXPIRED"
        else:
            if now > lease.offline_grace_expires_at_utc:
                return False, "OFFLINE_GRACE_WINDOW_EXPIRED"

        mode_up = str(account_mode).upper()
        if mode_up == "PAPER" and not lease.commodity.allow_paper:
            return False, "COMMODITY_PAPER_MODE_NOT_ENTITLED"
        if mode_up == "DEMO" and not lease.commodity.allow_demo:
            return False, "COMMODITY_DEMO_MODE_NOT_ENTITLED"
        if mode_up == "LIVE" and not lease.commodity.allow_live:
            return False, "COMMODITY_LIVE_MODE_NOT_ENTITLED"
        if mode_up not in ("PAPER", "DEMO", "LIVE"):
            return False, f"UNSUPPORTED_ACCOUNT_MODE:{mode_up}"

        if strategy_id and lease.allowed_strategies:
            if strategy_id not in lease.allowed_strategies:
                return False, f"STRATEGY_NOT_ENTITLED:{strategy_id}"

        policy = self._policies_by_account.get(account_id)
        if policy is None:
            return False, "NO_VERIFIED_COMMODITY_RISK_POLICY"
        if policy.account_id != account_id:
            return False, "POLICY_ACCOUNT_BINDING_MISMATCH"
        if now > policy.expires_at_utc:
            return False, "COMMODITY_RISK_POLICY_EXPIRED"
        if policy.kill_switch_latched:
            return False, "CLOUD_POLICY_KILL_SWITCH_LATCHED"
        if mode_up == "LIVE" and not policy.live_trading_approved:
            return False, "LIVE_TRADING_FEATURE_FLAG_NOT_APPROVED"

        return True, "APPROVED"

    @staticmethod
    def cloud_disconnect_open_position_action() -> str:
        """
        Explicit safety invariant:
        NEVER automatically force-close open customer positions when cloud connectivity drops.
        """
        return DRAIN_AND_PROTECT_ACTION
