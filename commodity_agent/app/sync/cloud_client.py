from __future__ import annotations

import datetime
import hashlib
import json
import secrets
import time
from typing import Any, Callable, Dict, Optional
import urllib.error
import urllib.parse
import urllib.request

from ..security.dpapi_vault import CommodityDPAPIVault, sanitize_for_cloud_or_log

_LOCALHOST_HOSTS = {"127.0.0.1", "localhost", "::1"}
_TOKEN_REFRESH_PATH = "/api/v1/commodity-agent/token/refresh"


def _parse_iso_epoch_ms(iso_str: str) -> Optional[int]:
    try:
        cleaned = str(iso_str).strip()
        if cleaned.endswith("Z"):
            cleaned = cleaned[:-1] + "+00:00"
        dt = datetime.datetime.fromisoformat(cleaned)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=datetime.timezone.utc)
        return int(dt.timestamp() * 1000)
    except Exception:
        return None


def build_commodity_agent_canonical_string(
    *,
    method: str,
    path_with_query: str,
    device_id: str,
    timestamp_ms: int,
    nonce: str,
    raw_body_bytes: bytes,
) -> str:
    """
    Canonical Ed25519 request signing string matching SaaS Backend agent authentication:
    `METHOD\\nPATH_WITH_QUERY\\nDEVICE_ID\\nTIMESTAMP_MS\\nNONCE\\nSHA256_HEX(RAW_BODY)`
    """
    body_sha256 = hashlib.sha256(raw_body_bytes).hexdigest()
    return "\n".join(
        [
            method.upper(),
            path_with_query,
            device_id,
            str(int(timestamp_ms)),
            nonce,
            body_sha256,
        ]
    )


class CommodityCloudHttpError(Exception):
    def __init__(self, status_code: int, error_code: str, message: str, payload: Dict[str, Any]):
        super().__init__(f"HTTP {status_code} [{error_code}]: {message}")
        self.status_code = status_code
        self.error_code = error_code
        self.payload = payload


class SignedCommodityCloudClient:
    """
    Outbound-only HTTPS Ed25519-signed client targeting `/api/v1/commodity-agent/*`:
    - Enforces `https://` for all non-loopback hosts (`http://` allowed ONLY on loopback with `allow_insecure_localhost=True`).
    - Recursively strips broker secrets (`sanitize_for_cloud_or_log`) on every outbound payload.
    - Signs every request with the DPAPI-protected Ed25519 device key.
    - Handles clock-skew auto-calibration (`CLOCK_SKEW_EXCEEDED`) and single-retry access token rotation.
    """

    def __init__(
        self,
        *,
        base_url: str,
        vault: CommodityDPAPIVault,
        agent_version: str = "1.0.0",
        hwid_signal_hash: Optional[str] = None,
        timeout_sec: float = 15.0,
        allow_insecure_localhost: bool = False,
        transport_urlopen: Optional[Callable[..., Any]] = None,
    ):
        normalized_base = base_url.strip().rstrip("/")
        parsed = urllib.parse.urlparse(normalized_base)
        host_low = (parsed.hostname or "").lower()
        if parsed.scheme == "https":
            pass
        elif parsed.scheme == "http" and allow_insecure_localhost and host_low in _LOCALHOST_HOSTS:
            pass
        else:
            raise ValueError(
                "SignedCommodityCloudClient requires an https:// SaaS endpoint (non-TLS http:// is prohibited outside localhost test mode)."
            )

        self.base_url = normalized_base
        self.vault = vault
        self.agent_version = agent_version
        self.hwid_signal_hash = hwid_signal_hash
        self.timeout_sec = float(timeout_sec)
        self._clock_offset_ms: int = 0
        self._urlopen = transport_urlopen or urllib.request.urlopen

    @property
    def clock_offset_ms(self) -> int:
        return self._clock_offset_ms

    def _now_synced_ms(self) -> int:
        return int(time.time() * 1000) + self._clock_offset_ms

    def _sync_clock_from_server_iso(self, server_iso: Optional[str]) -> bool:
        if not server_iso:
            return False
        srv_ms = _parse_iso_epoch_ms(server_iso)
        if srv_ms is None:
            return False
        self._clock_offset_ms = int(srv_ms - int(time.time() * 1000))
        return True

    def _send_once(
        self,
        method: str,
        path_with_query: str,
        body: Optional[Dict[str, Any]],
        *,
        include_bearer: bool,
    ) -> Dict[str, Any]:
        sess = self.vault.load_device_session()
        device_id = str(sess.get("device_id") or "")
        access_token = str(sess.get("device_access_token") or "")
        if not device_id:
            raise RuntimeError("Device is not activated (missing device_id in CommodityDPAPIVault).")

        if path_with_query == _TOKEN_REFRESH_PATH and isinstance(body, dict):
            safe_body: Dict[str, Any] = {"refreshToken": str(body.get("refreshToken") or "")}
        else:
            safe_body = sanitize_for_cloud_or_log(body) if isinstance(body, dict) else {}

        raw_bytes = (
            json.dumps(safe_body, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
            if body is not None
            else b"{}"
        )

        ts_ms = self._now_synced_ms()
        nonce = secrets.token_hex(16)
        canonical = build_commodity_agent_canonical_string(
            method=method,
            path_with_query=path_with_query,
            device_id=device_id,
            timestamp_ms=ts_ms,
            nonce=nonce,
            raw_body_bytes=raw_bytes,
        )
        sig_b64 = self.vault.sign_canonical_message_base64(canonical)

        headers = {
            "Content-Type": "application/json",
            "X-Device-Id": device_id,
            "X-Timestamp": str(ts_ms),
            "X-Nonce": nonce,
            "X-Agent-Version": self.agent_version,
            "X-Agent-Domain": "commodity-mxv",
            "X-Signature-Ed25519": sig_b64,
        }
        if include_bearer and access_token:
            headers["Authorization"] = f"Bearer {access_token}"
        if self.hwid_signal_hash:
            headers["X-Hwid-Signal"] = self.hwid_signal_hash

        req = urllib.request.Request(
            url=f"{self.base_url}{path_with_query}",
            data=raw_bytes,
            headers=headers,
            method=method.upper(),
        )
        try:
            with self._urlopen(req, timeout=self.timeout_sec) as resp:
                resp_body = json.loads(resp.read().decode("utf-8"))
                srv_iso = (resp_body.get("data") or {}).get("serverTimeIso")
                self._sync_clock_from_server_iso(srv_iso)
                return resp_body
        except urllib.error.HTTPError as err:
            raw_err = err.read().decode("utf-8", errors="replace")
            try:
                parsed = json.loads(raw_err)
            except Exception:
                parsed = {}
            err_obj = parsed.get("error") or {}
            code = str(err_obj.get("code") or "HTTP_ERROR")
            msg = str(err_obj.get("message") or raw_err)
            details = err_obj.get("details") or {}
            if isinstance(details, dict) and details.get("serverTimeIso"):
                self._sync_clock_from_server_iso(str(details["serverTimeIso"]))
            if err.code == 403 and code in ("DEVICE_REVOKED_OR_DEACTIVATED", "ACCOUNT_SUSPENDED"):
                self.vault.wipe_session_tokens()
            raise CommodityCloudHttpError(err.code, code, msg, parsed) from err

    def request_signed(
        self,
        method: str,
        path_with_query: str,
        body: Optional[Dict[str, Any]] = None,
        *,
        include_bearer: bool = True,
    ) -> Dict[str, Any]:
        retried_clock = False
        retried_refresh = False

        while True:
            try:
                return self._send_once(
                    method,
                    path_with_query,
                    body,
                    include_bearer=include_bearer,
                )
            except CommodityCloudHttpError as exc:
                if (
                    exc.status_code == 401
                    and exc.error_code == "CLOCK_SKEW_EXCEEDED"
                    and not retried_clock
                ):
                    retried_clock = True
                    continue
                if (
                    include_bearer
                    and path_with_query != _TOKEN_REFRESH_PATH
                    and exc.status_code == 401
                    and exc.error_code in ("DEVICE_TOKEN_EXPIRED", "ACCESS_TOKEN_EXPIRED")
                    and not retried_refresh
                ):
                    retried_refresh = True
                    self.refresh_session()
                    continue
                raise

    # ------------------------------------------------------------------
    # Canonical `/api/v1/commodity-agent/*` Gateway Methods
    # ------------------------------------------------------------------

    def refresh_session(self) -> Dict[str, Any]:
        sess = self.vault.load_device_session()
        device_id = str(sess.get("device_id") or "")
        agent_id = str(sess.get("commodity_agent_id") or "")
        license_id = str(sess.get("license_id") or "")
        refresh_token = str(sess.get("device_refresh_token") or "")
        if not device_id or not refresh_token:
            raise RuntimeError("Cannot refresh commodity session: missing device_id or refresh_token.")

        resp = self._send_once(
            "POST",
            _TOKEN_REFRESH_PATH,
            {"refreshToken": refresh_token},
            include_bearer=False,
        )
        data = resp.get("data") or {}
        self.vault.save_device_session(
            device_id=device_id,
            commodity_agent_id=agent_id,
            license_id=license_id,
            access_token=str(data["deviceAccessToken"]),
            refresh_token=str(data["deviceRefreshToken"]),
            signed_lease=data.get("signedEntitlementLease"),
            signed_risk_policy=data.get("signedCommodityRiskPolicy"),
        )
        return data

    def enroll(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        return self.request_signed("POST", "/api/v1/commodity-agent/enroll", payload)

    def verify_account_ownership(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        return self.request_signed(
            "POST", "/api/v1/commodity-agent/accounts/verify-ownership", payload
        )

    def poll(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        return self.request_signed("POST", "/api/v1/commodity-agent/poll", payload)

    def heartbeat(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        return self.request_signed("POST", "/api/v1/commodity-agent/heartbeat", payload)

    def sync_state(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        return self.request_signed("POST", "/api/v1/commodity-agent/sync/state", payload)

    def ack_job(self, job_id: str, payload: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        return self.request_signed(
            "POST", f"/api/v1/commodity-agent/jobs/{job_id}/ack", payload or {}
        )

    def start_job(self, job_id: str, payload: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        return self.request_signed(
            "POST", f"/api/v1/commodity-agent/jobs/{job_id}/start", payload or {}
        )

    def complete_job(self, job_id: str, payload: Dict[str, Any]) -> Dict[str, Any]:
        return self.request_signed(
            "POST", f"/api/v1/commodity-agent/jobs/{job_id}/complete", payload
        )
