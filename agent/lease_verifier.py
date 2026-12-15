import base64
from dataclasses import dataclass
import datetime
import json
from typing import Any, Dict, List, Optional, Tuple

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

MAX_OFFLINE_GRACE_SECONDS = 2 * 3600


def _b64url_decode(data: str) -> bytes:
    padded = data + "=" * ((4 - len(data) % 4) % 4)
    return base64.urlsafe_b64decode(padded.encode("ascii"))


def _parse_iso_utc(iso_str: str) -> datetime.datetime:
    cleaned = iso_str.strip()
    if cleaned.endswith("Z"):
        cleaned = cleaned[:-1] + "+00:00"
    dt = datetime.datetime.fromisoformat(cleaned)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=datetime.timezone.utc)
    return dt.astimezone(datetime.timezone.utc)


@dataclass
class VerifiedLease:
    lease_id: str
    user_id: str
    license_id: str
    license_code: str
    device_id: str
    entitlement_version: int
    effective_status: str
    can_execute_new_trades: bool
    allow_demo_mt5: bool
    allow_real_mt5: bool
    max_lot_size: Optional[float]
    allowed_strategies: List[str]
    allowed_categories: List[str]
    allow_ai_18d: bool
    allow_prop_firm_shield: bool
    issued_at: datetime.datetime
    lease_expires_at: datetime.datetime
    offline_grace_expires_at: datetime.datetime


class EntitlementLeaseVerifier:
    """
    Verifies Ed25519-signed `APEX-LEASE-V1.<payloadBase64Url>` bundles minted by the SaaS Backend
    (`backend/src/security/crypto.ts:signEntitlementLease`).

    Enforces explicit offline & expiration behavior (`MT5_AGENT_ARCHITECTURE.md` Section 3):
    - Cloud / Internet outage: NEVER automatically force-closes open customer positions;
      permits new trade entries ONLY while `now <= min(offline_grace_expires_at, issued_at + 2h)`.
    - License / Subscription expiration or revocation: immediately halts new trade entries
      (`can_open_new_trades() == False`) while leaving protective SL/TP management intact.
    """

    def __init__(self, server_ed25519_public_key_pem: str, expected_device_id: str):
        pub_key = serialization.load_pem_public_key(
            server_ed25519_public_key_pem.strip().encode("utf-8")
        )
        if not isinstance(pub_key, Ed25519PublicKey):
            raise ValueError("Server lease verification key must be an Ed25519 public key.")
        self._server_pub_key = pub_key
        self._expected_device_id = expected_device_id
        self._current_lease: Optional[VerifiedLease] = None

    @property
    def current_lease(self) -> Optional[VerifiedLease]:
        return self._current_lease

    def verify_and_install_lease(self, signed_bundle: Dict[str, Any]) -> VerifiedLease:
        payload_b64 = str(signed_bundle.get("payloadBase64Url") or "")
        sig_b64 = str(signed_bundle.get("signatureBase64Url") or "")
        if not payload_b64 or not sig_b64:
            raise ValueError("Malformed signed entitlement lease bundle.")

        signing_input = f"APEX-LEASE-V1.{payload_b64}".encode("utf-8")
        sig_bytes = _b64url_decode(sig_b64)

        try:
            self._server_pub_key.verify(sig_bytes, signing_input)
        except InvalidSignature as exc:
            raise ValueError("Invalid Ed25519 signature on entitlement lease.") from exc

        payload = json.loads(_b64url_decode(payload_b64).decode("utf-8"))
        if payload.get("iss") != "apex-sniper-saas":
            raise ValueError("Untrusted entitlement lease issuer.")
        if str(payload.get("deviceId") or "") != self._expected_device_id:
            raise ValueError("Entitlement lease deviceId mismatch (anti-replay across devices).")

        issued_at = _parse_iso_utc(str(payload["issuedAt"]))
        lease_exp = _parse_iso_utc(str(payload["leaseExpiresAt"]))
        raw_grace_exp = _parse_iso_utc(str(payload["offlineGraceExpiresAt"]))

        # Client-side defense-in-depth cap: offline grace can NEVER exceed issued_at + 2 hours!
        max_grace = issued_at + datetime.timedelta(seconds=MAX_OFFLINE_GRACE_SECONDS)
        bounded_grace_exp = min(raw_grace_exp, max_grace)

        raw_max_lot = payload.get("maxLotSize")
        parsed_max_lot = float(raw_max_lot) if raw_max_lot not in (None, "") else None

        verified = VerifiedLease(
            lease_id=str(payload["leaseId"]),
            user_id=str(payload["userId"]),
            license_id=str(payload["licenseId"]),
            license_code=str(payload["licenseCode"]),
            device_id=str(payload["deviceId"]),
            entitlement_version=int(payload["entitlementVersion"]),
            effective_status=str(payload["effectiveStatus"]),
            can_execute_new_trades=bool(payload["canExecuteNewTrades"]),
            allow_demo_mt5=bool(payload["allowDemoMt5"]),
            allow_real_mt5=bool(payload["allowRealMt5"]),
            max_lot_size=parsed_max_lot,
            allowed_strategies=list(payload.get("allowedStrategies") or []),
            allowed_categories=list(payload.get("allowedCategories") or []),
            allow_ai_18d=bool(payload.get("allowAi18d")),
            allow_prop_firm_shield=bool(payload.get("allowPropFirmShield")),
            issued_at=issued_at,
            lease_expires_at=lease_exp,
            offline_grace_expires_at=bounded_grace_exp,
        )
        self._current_lease = verified
        return verified

    def can_open_new_trades(
        self,
        *,
        cloud_online: bool,
        is_real_account: bool,
        strategy_code: Optional[str] = None,
        asset_category: Optional[str] = None,
        now_utc: Optional[datetime.datetime] = None,
    ) -> Tuple[bool, str]:
        lease = self._current_lease
        if lease is None:
            return False, "NO_VERIFIED_ENTITLEMENT_LEASE"

        now = now_utc or datetime.datetime.now(datetime.timezone.utc)
        if not lease.can_execute_new_trades:
            return False, f"LEASE_TRADING_DISABLED:{lease.effective_status}"

        if cloud_online:
            if now > lease.lease_expires_at:
                return False, "ONLINE_LEASE_TTL_EXPIRED"
        else:
            if now > lease.offline_grace_expires_at:
                return False, "OFFLINE_GRACE_WINDOW_EXPIRED"

        if is_real_account and not lease.allow_real_mt5:
            return False, "REAL_MT5_NOT_ENTITLED_ON_CURRENT_PLAN"
        if (not is_real_account) and not lease.allow_demo_mt5:
            return False, "DEMO_MT5_NOT_ENTITLED"

        if strategy_code:
            if strategy_code == "AI_SUPER_SYNTHESIS" and not lease.allow_ai_18d:
                return False, "AI_18D_NOT_ENTITLED_ON_CURRENT_PLAN"
            if lease.allowed_strategies and strategy_code not in lease.allowed_strategies:
                return False, f"STRATEGY_NOT_ENTITLED:{strategy_code}"

        if asset_category and lease.allowed_categories:
            if asset_category.upper() not in [c.upper() for c in lease.allowed_categories]:
                return False, f"ASSET_CATEGORY_NOT_ENTITLED:{asset_category.upper()}"

        return True, "APPROVED"

    @staticmethod
    def cloud_disconnect_open_position_action() -> str:
        """
        Explicit invariant (`TASK 02` Section 4.5):
        NEVER automatically close customer open positions when the Agent loses cloud connectivity.
        """
        return "PROTECT_EXISTING_POSITIONS_DO_NOT_FORCE_CLOSE"
