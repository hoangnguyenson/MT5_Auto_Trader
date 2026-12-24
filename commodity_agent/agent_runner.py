from __future__ import annotations

import base64
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal
import hashlib
import os
from typing import Any, Dict, Optional

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import (
    Ed25519PrivateKey,
    Ed25519PublicKey,
)

from .app.connectors.base.connector import TradingConnector
from .app.connectors.paper.paper_connector import PaperSimConnector
from .app.execution.order_manager import CommodityOrderManager
from .app.execution.reconciler import CommodityBrokerReconciler
from .app.monitoring.telemetry import TelemetryCollector
from .app.risk.capital_tier_router import CapitalTierPolicyConfig, CapitalTierRouter
from .app.risk.risk_guard import CommodityRiskGuard, RiskLimitsConfig
from .app.security.dpapi_vault import CommodityDPAPIVault, sanitize_for_cloud_or_log
from .app.security.lease_verifier import CommodityLeaseAndPolicyVerifier
from .app.sync.cloud_client import CommodityCloudHttpError, SignedCommodityCloudClient
from .app.sync.local_journal import CommodityLocalJournal


class ReleaseVerificationError(ValueError):
    """Raised when an installer/update artifact fails SHA-256 or Ed25519 verification."""


def _b64url_decode(data: str) -> bytes:
    padded = data + "=" * ((4 - len(data) % 4) % 4)
    return base64.urlsafe_b64decode(padded.encode("ascii"))


def sign_release_artifact_sha256(
    artifact_bytes: bytes, release_private_key: Ed25519PrivateKey
) -> tuple[str, str]:
    """
    Signs an installer/release bundle digest (`APEX-CMDTY-RELEASE-V1.<sha256_hex>`).
    Returns `(sha256_hex, signature_base64url)`.
    """
    sha256_hex = hashlib.sha256(artifact_bytes).hexdigest()
    sig = release_private_key.sign(f"APEX-CMDTY-RELEASE-V1.{sha256_hex}".encode("utf-8"))
    sig_b64 = base64.urlsafe_b64encode(sig).decode("ascii").rstrip("=")
    return sha256_hex, sig_b64


def verify_release_sha256_and_ed25519(
    *,
    artifact_bytes: bytes,
    expected_sha256_hex: str,
    signature_base64url: str,
    release_public_key_pem: str,
) -> bool:
    """
    Rollback-safe release verifier checking both SHA-256 binary integrity and
    Ed25519 release signature (`APEX-CMDTY-RELEASE-V1.<sha256_hex>`).
    Raises `ReleaseVerificationError` on mismatch so updater preserves prior working slot.
    """
    actual_sha256 = hashlib.sha256(artifact_bytes).hexdigest().lower()
    expected_clean = expected_sha256_hex.strip().lower()
    if actual_sha256 != expected_clean:
        raise ReleaseVerificationError(
            f"Release SHA-256 mismatch: expected {expected_clean}, computed {actual_sha256}."
        )

    pub_key = serialization.load_pem_public_key(release_public_key_pem.strip().encode("utf-8"))
    if not isinstance(pub_key, Ed25519PublicKey):
        raise ReleaseVerificationError("Release verification key must be an Ed25519 public key.")

    signing_input = f"APEX-CMDTY-RELEASE-V1.{expected_clean}".encode("utf-8")
    try:
        sig_bytes = _b64url_decode(signature_base64url.strip())
        pub_key.verify(sig_bytes, signing_input)
    except (InvalidSignature, ValueError) as exc:
        raise ReleaseVerificationError(
            "Invalid Ed25519 release signature; aborting update and retaining rollback slot."
        ) from exc
    return True


@dataclass(frozen=True)
class AgentRuntimeConfig:
    data_dir: str
    account_id: str
    device_id: str
    server_ed25519_public_key_pem: str
    cloud_base_url: Optional[str] = None
    allow_insecure_localhost: bool = False
    initial_paper_cash_vnd: Decimal = Decimal("250000000")


class CommodityAgentRuntime:
    """
    Top-level Customer-Side Commodity Agent Orchestrator wiring:
    - `CommodityDPAPIVault` (`commodity_vault.dpapi`)
    - `CommodityLeaseAndPolicyVerifier` (`APEX-LEASE-V1` + `APEX-CMDTY-POLICY-V1`)
    - `CommodityLocalJournal` (`commodity_state.db` SQLite WAL)
    - `CommodityRiskGuard` + `CapitalTierRouter` (3-Tier Silver Suitability & Nano Down-Shift)
    - `TradingConnector` (`PaperSimConnector` default)
    - `CommodityOrderManager` + `CommodityBrokerReconciler`
    - Optional `SignedCommodityCloudClient` (`/api/v1/commodity-agent/*`)
    """

    def __init__(
        self,
        config: AgentRuntimeConfig,
        *,
        connector: Optional[TradingConnector] = None,
        risk_limits: Optional[RiskLimitsConfig] = None,
        tier_policy: Optional[CapitalTierPolicyConfig] = None,
        cloud_client: Optional[SignedCommodityCloudClient] = None,
    ):
        os.makedirs(config.data_dir, exist_ok=True)
        self.config = config
        self.vault = CommodityDPAPIVault(
            os.path.join(config.data_dir, "commodity_vault.dpapi")
        )
        self.journal = CommodityLocalJournal(
            os.path.join(config.data_dir, "commodity_state.db")
        )
        self.lease_verifier = CommodityLeaseAndPolicyVerifier(
            server_ed25519_public_key_pem=config.server_ed25519_public_key_pem,
            expected_device_id=config.device_id,
            expected_account_id=config.account_id,
        )
        self.tier_router = CapitalTierRouter(policy=tier_policy)
        self.risk_guard = CommodityRiskGuard(
            journal=self.journal,
            lease_verifier=self.lease_verifier,
            tier_router=self.tier_router,
            risk_limits=risk_limits,
        )
        self.connector: TradingConnector = connector or PaperSimConnector(
            account_id=config.account_id,
            initial_cash_vnd=config.initial_paper_cash_vnd,
        )
        self.telemetry = TelemetryCollector()
        self.order_manager = CommodityOrderManager(
            connector=self.connector,
            journal=self.journal,
            risk_guard=self.risk_guard,
            telemetry=self.telemetry,
        )
        self.reconciler = CommodityBrokerReconciler(
            connector=self.connector,
            journal=self.journal,
            risk_guard=self.risk_guard,
            order_manager=self.order_manager,
        )

        if cloud_client is not None:
            self.cloud_client: Optional[SignedCommodityCloudClient] = cloud_client
        elif config.cloud_base_url:
            self.cloud_client = SignedCommodityCloudClient(
                base_url=config.cloud_base_url,
                vault=self.vault,
                allow_insecure_localhost=config.allow_insecure_localhost,
            )
        else:
            self.cloud_client = None

    async def start(self) -> None:
        """
        Connects broker/paper session, restores cached lease/policy from DPAPI vault if available,
        and reconciles any crash-interrupted or `UNKNOWN` in-flight orders before enabling execution.
        """
        sess = self.vault.load_device_session()
        if isinstance(sess.get("signed_entitlement_lease"), dict):
            self.lease_verifier.verify_and_install_lease(sess["signed_entitlement_lease"])
        if isinstance(sess.get("signed_risk_policy"), dict):
            self.lease_verifier.verify_and_install_risk_policy(sess["signed_risk_policy"])

        await self.connector.connect()
        await self.reconciler.reconcile_unknown_orders(self.config.account_id)

    async def stop(self) -> None:
        """Gracefully disconnects connector and closes SQLite WAL without force-closing open positions."""
        await self.connector.disconnect()
        self.journal.close()

    async def execute_control_job(self, job: Dict[str, Any]) -> Dict[str, Any]:
        """
        Executes enum-validated SaaS control jobs (`API_INTEGRATION.md` Section 1.1):
        `START_STRATEGY`, `STOP_STRATEGY`, `APPLY_POLICY`, `KILL_SWITCH_STOP_NEW`,
        `EMERGENCY_CLOSE_POSITIONS`, `RECONCILE_BROKER_STATE`.
        """
        job_id = str(job["jobId"])
        job_type = str(job["jobType"])
        account_id = str(job.get("accountId") or self.config.account_id)
        payload = dict(job.get("payload") or {})

        self.journal.persist_control_job(
            job_id=job_id,
            account_id=account_id,
            job_type=job_type,
            status="ACKNOWLEDGED",
            payload=payload,
        )

        if self.cloud_client is not None:
            try:
                self.cloud_client.ack_job(job_id)
                self.cloud_client.start_job(job_id)
            except CommodityCloudHttpError as exc:
                if exc.status_code in (403, 409):
                    self.journal.persist_control_job(
                        job_id=job_id,
                        account_id=account_id,
                        job_type=job_type,
                        status="ABORTED_AT_CAS",
                        payload=payload,
                    )
                    return {"jobId": job_id, "status": "ABORTED_AT_CAS", "errorCode": exc.error_code}
                raise

        status = "SUCCEEDED"
        result_summary: Dict[str, Any] = {"jobType": job_type}

        if job_type == "START_STRATEGY":
            if self.risk_guard.kill_switch_latched:
                status = "FAILED"
                result_summary["errorCode"] = "KILL_SWITCH_LATCHED"
            else:
                self.risk_guard.trading_enabled = True
                result_summary["tradingEnabled"] = True

        elif job_type == "STOP_STRATEGY":
            self.risk_guard.trading_enabled = False
            result_summary["tradingEnabled"] = False

        elif job_type == "APPLY_POLICY":
            signed_policy = payload.get("signedCommodityRiskPolicy")
            if isinstance(signed_policy, dict):
                pol = self.lease_verifier.verify_and_install_risk_policy(signed_policy)
                self.vault.save_cached_risk_policy(signed_policy)
                result_summary["appliedPolicyVersion"] = pol.policy_version
            else:
                status = "FAILED"
                result_summary["errorCode"] = "MISSING_SIGNED_POLICY"

        elif job_type == "KILL_SWITCH_STOP_NEW":
            self.risk_guard.latch_kill_switch(
                str(payload.get("reason") or "REMOTE_KILL_SWITCH_STOP_NEW"),
                account_id=account_id,
            )
            result_summary["killSwitchLatched"] = True

        elif job_type == "EMERGENCY_CLOSE_POSITIONS":
            rep = await self.reconciler.kill_switch_and_emergency_close(
                account_id,
                reason=str(payload.get("reason") or "REMOTE_EMERGENCY_CLOSE"),
            )
            status = rep.status
            result_summary["emergencyClose"] = {
                "status": rep.status,
                "cancelledOrders": list(rep.cancelled_working_orders),
                "closedPositions": list(rep.closed_positions),
                "remainingOpenPositions": list(rep.remaining_open_positions),
            }

        elif job_type == "RECONCILE_BROKER_STATE":
            outcomes = await self.reconciler.reconcile_unknown_orders(account_id)
            drift = await self.reconciler.detect_position_drift_and_freeze(account_id)
            result_summary["reconciledCount"] = len(outcomes)
            result_summary["hasPositionDrift"] = drift.has_drift

        else:
            raise ValueError(f"Unsupported Commodity control jobType: {job_type}")

        safe_summary = sanitize_for_cloud_or_log(result_summary)
        self.journal.persist_control_job(
            job_id=job_id,
            account_id=account_id,
            job_type=job_type,
            status=status,
            payload=payload,
            result=safe_summary,
        )
        if self.cloud_client is not None:
            self.cloud_client.complete_job(
                job_id,
                {
                    "status": status,
                    "resultSummary": safe_summary,
                    "completedAtUtc": datetime.now(timezone.utc).isoformat(),
                },
            )
        return {"jobId": job_id, "status": status, "resultSummary": safe_summary}
