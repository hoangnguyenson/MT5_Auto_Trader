import datetime
import hashlib
import json
import secrets
import time
from typing import Any, Callable, Dict, Optional
import urllib.error
import urllib.parse
import urllib.request

from .dpapi_store import DPAPICredentialVault, sanitize_config_for_disk_or_cloud
from .engine_adapter import AMBIGUOUS_UNCERTAIN_RETCODES, SafeMT5OrderGateway
from .lease_verifier import EntitlementLeaseVerifier
from .local_state import AgentLocalStateStore
from .risk_guard import IndependentRiskGuard

_LOCALHOST_HOSTS = {"127.0.0.1", "localhost", "::1"}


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


def build_agent_request_canonical_string(
    *,
    method: str,
    path_with_query: str,
    device_id: str,
    timestamp_ms: int,
    nonce: str,
    raw_body_bytes: bytes,
) -> str:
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


class CloudApiHttpError(Exception):
    def __init__(self, status_code: int, error_code: str, message: str, payload: Dict[str, Any]):
        super().__init__(f"HTTP {status_code} [{error_code}]: {message}")
        self.status_code = status_code
        self.error_code = error_code
        self.payload = payload


class SignedAgentCloudClient:
    """
    Outbound-only HTTPS client for the Windows Customer-Side MT5 Execution Agent (`ADR-002`, `ADR-003`, `HIGH-T10-02`):
    - Enforces `https://` for all non-loopback endpoints (`http://` permitted ONLY on loopback when `allow_insecure_localhost=True`).
    - Signs every request with the DPAPI-protected Ed25519 device key.
    - Automatically refreshes 15-minute `deviceAccessToken` via signed `POST /api/v1/agent/token/refresh` and retries once.
    - Automatically syncs `_clock_offset_ms` from authoritative `serverTimeIso` and retries once on `401 CLOCK_SKEW_EXCEEDED`.
    """

    def __init__(
        self,
        *,
        base_url: str,
        vault: DPAPICredentialVault,
        agent_version: str = "3.0.0",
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
        elif (
            parsed.scheme == "http"
            and allow_insecure_localhost
            and host_low in _LOCALHOST_HOSTS
        ):
            pass
        else:
            raise ValueError(
                "SignedAgentCloudClient requires an https:// SaaS endpoint (non-TLS http:// is prohibited outside localhost test mode)."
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

    def refresh_session(self) -> Dict[str, Any]:
        sess = self.vault.load_device_session()
        device_id = str(sess.get("device_id") or "")
        agent_id = str(sess.get("agent_id") or "")
        license_id = str(sess.get("license_id") or "")
        refresh_token = str(sess.get("device_refresh_token") or "")
        if not device_id or not refresh_token:
            raise RuntimeError("Cannot refresh device session: missing device_id or device_refresh_token.")

        resp = self._send_once(
            "POST",
            "/api/v1/agent/token/refresh",
            {"refreshToken": refresh_token},
            include_bearer=False,
        )
        data = resp.get("data") or {}
        new_access = str(data["deviceAccessToken"])
        new_refresh = str(data["deviceRefreshToken"])
        signed_lease = data.get("signedEntitlementLease")

        self.vault.save_device_session(
            device_id=device_id,
            agent_id=agent_id,
            license_id=license_id,
            access_token=new_access,
            refresh_token=new_refresh,
            signed_lease=signed_lease,
        )
        return data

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
            raise RuntimeError("Device is not activated (missing device_id in DPAPI vault).")

        if path_with_query == "/api/v1/agent/token/refresh" and isinstance(body, dict):
            # Token refresh explicitly carries the single-use `refreshToken` field over TLS
            safe_body = {"refreshToken": str(body.get("refreshToken") or "")}
        else:
            safe_body = sanitize_config_for_disk_or_cloud(body) if isinstance(body, dict) else {}

        raw_bytes = (
            json.dumps(safe_body, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
            if body is not None
            else b"{}"
        )

        ts_ms = self._now_synced_ms()
        nonce = secrets.token_hex(16)
        canonical = build_agent_request_canonical_string(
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
            raise CloudApiHttpError(err.code, code, msg, parsed) from err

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
            except CloudApiHttpError as exc:
                if (
                    exc.status_code == 401
                    and exc.error_code == "CLOCK_SKEW_EXCEEDED"
                    and not retried_clock
                ):
                    retried_clock = True
                    continue
                if (
                    include_bearer
                    and path_with_query != "/api/v1/agent/token/refresh"
                    and exc.status_code == 401
                    and exc.error_code in ("DEVICE_TOKEN_EXPIRED", "ACCESS_TOKEN_EXPIRED")
                    and not retried_refresh
                ):
                    retried_refresh = True
                    self.refresh_session()
                    continue
                raise


class AgentJobDispatcher:
    """
    Executes the 7 canonical `job_type` commands (`TRADING_JOB_STATE_MACHINE.md` Section 1)
    strictly enforcing the synchronous Cloud CAS Claim Fence (`POST /api/v1/agent/jobs/:id/start`)
    and reporting truthful `FAILED` / `UNKNOWN` outcomes when position flattening fails (`HIGH-T10-02`).
    """

    def __init__(
        self,
        *,
        state_store: AgentLocalStateStore,
        risk_guard: IndependentRiskGuard,
        lease_verifier: EntitlementLeaseVerifier,
        gateway: SafeMT5OrderGateway,
        safe_close_fn: Callable[..., Dict[str, Any]],
        cloud_start_cas_fn: Callable[[str], Dict[str, Any]],
        cloud_ack_fn: Callable[[str], Dict[str, Any]],
        cloud_complete_fn: Callable[
            [str, str, Dict[str, Any], Optional[str], Optional[str]], Dict[str, Any]
        ],
        apply_config_fn: Optional[Callable[[Dict[str, Any]], None]] = None,
    ):
        self.state_store = state_store
        self.risk_guard = risk_guard
        self.lease_verifier = lease_verifier
        self.gateway = gateway
        self.safe_close_fn = safe_close_fn
        self.cloud_start_cas_fn = cloud_start_cas_fn
        self.cloud_ack_fn = cloud_ack_fn
        self.cloud_complete_fn = cloud_complete_fn
        self.apply_config_fn = apply_config_fn

    def _evaluate_close_report_status(
        self,
        close_res: Dict[str, Any],
        *,
        require_at_least_one_target: bool = False,
    ) -> tuple[str, Optional[str], Optional[str]]:
        failed_list = list(close_res.get("failedTickets") or [])
        closed_list = list(close_res.get("closedTickets") or [])

        if failed_list:
            has_ambiguous = any(
                (item.get("retcode") is None)
                or (int(item.get("retcode", -1)) == -1)
                or (int(item.get("retcode", -1)) in AMBIGUOUS_UNCERTAIN_RETCODES)
                for item in failed_list
            )
            if has_ambiguous:
                return (
                    "UNKNOWN",
                    "POSITION_CLOSE_UNCERTAIN",
                    f"{len(failed_list)} position(s) had ambiguous close response; reconciliation required",
                )
            return (
                "FAILED",
                "POSITION_CLOSE_FAILED",
                f"Failed to close {len(failed_list)} position(s) at broker",
            )

        if require_at_least_one_target and not closed_list:
            return (
                "FAILED",
                "POSITION_NOT_FOUND",
                "Target bot position ticket was not found among open bot positions",
            )

        return "SUCCEEDED", None, None

    def dispatch_job(self, job: Dict[str, Any]) -> Dict[str, Any]:
        job_id = str(job["jobId"])
        job_type = str(job["jobType"])
        mt5_account_id = str(job["mt5AccountId"])
        payload = dict(job.get("payload") or {})

        self.state_store.persist_local_job(job_id, job_type, mt5_account_id, "ACKNOWLEDGED", payload)
        try:
            self.cloud_ack_fn(job_id)
        except CloudApiHttpError as exc:
            if exc.status_code == 409:
                self.state_store.persist_local_job(job_id, job_type, mt5_account_id, "CANCELLED", payload)
                return {"jobId": job_id, "status": "CANCELLED"}
            raise

        try:
            self.cloud_start_cas_fn(job_id)
        except CloudApiHttpError as exc:
            if exc.status_code in (403, 409):
                self.state_store.persist_local_job(
                    job_id, job_type, mt5_account_id, "ABORTED_AT_CAS", payload
                )
                return {"jobId": job_id, "status": "ABORTED_AT_CAS", "errorCode": exc.error_code}
            raise

        self.state_store.persist_local_job(job_id, job_type, mt5_account_id, "EXECUTING", payload)

        try:
            result_summary: Dict[str, Any] = {"jobType": job_type}
            final_status = "SUCCEEDED"
            err_code: Optional[str] = None
            err_msg: Optional[str] = None

            if job_type == "START_AUTO_TRADE":
                if self.risk_guard.kill_switch_latched:
                    final_status = "FAILED"
                    err_code = "KILL_SWITCH_LATCHED"
                    err_msg = "Cannot start auto-trade while local Emergency Kill-Switch is latched."
                else:
                    is_real = self.gateway._is_real_mt5_account()
                    lease_ok, lease_reason = self.lease_verifier.can_open_new_trades(
                        cloud_online=self.risk_guard.cloud_online,
                        is_real_account=is_real,
                    )
                    if not lease_ok:
                        final_status = "FAILED"
                        err_code = lease_reason
                        err_msg = f"Local entitlement lease verification denied START_AUTO_TRADE: {lease_reason}"
                    else:
                        self.risk_guard.trading_enabled = True
                        result_summary["autoTradeEnabled"] = True

            elif job_type == "STOP_AUTO_TRADE":
                self.risk_guard.trading_enabled = False
                result_summary["autoTradeEnabled"] = False

            elif job_type == "APPLY_CONFIG":
                if self.apply_config_fn:
                    self.apply_config_fn(payload)
                result_summary["appliedConfigVersion"] = job.get("configVersion", 1)

            elif job_type == "KILL_SWITCH_FLATTEN_BOT":
                self.risk_guard.latch_kill_switch(str(payload.get("reason") or "REMOTE_KILL_SWITCH"))
                close_res = self.safe_close_fn(
                    "KILL_SWITCH_FLATTEN_BOT",
                    scope="BOT_POSITIONS_ONLY",
                )
                result_summary["closeReport"] = close_res
                final_status, err_code, err_msg = self._evaluate_close_report_status(close_res)

            elif job_type == "KILL_SWITCH_FLATTEN_ALL":
                self.risk_guard.latch_kill_switch(
                    str(payload.get("reason") or "REMOTE_KILL_SWITCH_ALL")
                )
                close_res = self.safe_close_fn(
                    "KILL_SWITCH_FLATTEN_ALL",
                    scope="ALL_ACCOUNT_POSITIONS",
                    explicit_flatten_all_confirmed=bool(payload.get("confirmFlattenAll")),
                )
                result_summary["closeReport"] = close_res
                final_status, err_code, err_msg = self._evaluate_close_report_status(close_res)

            elif job_type == "CLOSE_BOT_POSITION":
                ticket = int(payload["mt5Ticket"])
                close_res = self.safe_close_fn(
                    f"CLOSE_BOT_POSITION_{ticket}",
                    scope="BOT_POSITIONS_ONLY",
                    only_ticket=ticket,
                )
                result_summary["closeReport"] = close_res
                final_status, err_code, err_msg = self._evaluate_close_report_status(
                    close_res, require_at_least_one_target=True
                )

            elif job_type == "RECONCILE_ACCOUNT":
                rec_outcomes = self.gateway.reconcile_uncertain_orders()
                result_summary["reconciledOrders"] = rec_outcomes

            else:
                raise ValueError(f"Unsupported canonical job_type: {job_type}")

            self.state_store.persist_local_job(
                job_id, job_type, mt5_account_id, final_status, payload, result_summary
            )
            self.cloud_complete_fn(job_id, final_status, result_summary, err_code, err_msg)
            return {
                "jobId": job_id,
                "status": final_status,
                "errorCode": err_code,
                "resultSummary": result_summary,
            }
        except Exception as exc:
            exc_msg = f"{type(exc).__name__}: {str(exc)}"[:240]
            self.state_store.persist_local_job(job_id, job_type, mt5_account_id, "FAILED", payload)
            self.cloud_complete_fn(job_id, "FAILED", {}, "LOCAL_EXECUTION_ERROR", exc_msg)
            return {"jobId": job_id, "status": "FAILED", "error": exc_msg}
