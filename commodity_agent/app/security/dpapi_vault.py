from __future__ import annotations

import base64
import ctypes
from ctypes import wintypes
import hashlib
import json
import os
import sys
from typing import Any, Dict, Optional, Tuple

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

CRYPTPROTECT_UI_FORBIDDEN = 0x01
_DPAPI_ENTROPY = b"COMMODITY_MXV_AGENT_DPAPI_V1"

_SENSITIVE_KEYS = frozenset(
    {
        "password",
        "passwd",
        "pwd",
        "cqg_password",
        "mt5_password",
        "investor_password",
        "master_password",
        "api_key",
        "apikey",
        "api_secret",
        "apisecret",
        "member_token",
        "membertoken",
        "private_key",
        "privatekey",
        "device_private_key_pem",
        "device_ed25519_private_pem",
        "refresh_token",
        "refreshtoken",
        "device_refresh_token",
        "access_token",
        "accesstoken",
        "device_access_token",
        "secret",
        "broker_credentials",
        "local_broker_credentials",
    }
)

_SENSITIVE_SUBSTRINGS = (
    "password",
    "private_key",
    "api_secret",
    "api_key",
    "member_token",
    "refresh_token",
    "access_token",
    "secret",
)


class _DATA_BLOB(ctypes.Structure):
    _fields_ = [
        ("cbData", wintypes.DWORD),
        ("pbData", ctypes.POINTER(ctypes.c_ubyte)),
    ]


def _dpapi_protect_windows(plaintext: bytes, entropy: bytes = _DPAPI_ENTROPY) -> bytes:
    crypt32 = ctypes.WinDLL("crypt32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

    fn_protect = crypt32.CryptProtectData
    fn_protect.argtypes = [
        ctypes.POINTER(_DATA_BLOB),
        wintypes.LPCWSTR,
        ctypes.POINTER(_DATA_BLOB),
        ctypes.c_void_p,
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.POINTER(_DATA_BLOB),
    ]
    fn_protect.restype = wintypes.BOOL

    fn_free = kernel32.LocalFree
    fn_free.argtypes = [ctypes.c_void_p]
    fn_free.restype = ctypes.c_void_p

    in_buf = (ctypes.c_ubyte * len(plaintext)).from_buffer_copy(plaintext)
    in_blob = _DATA_BLOB(len(plaintext), ctypes.cast(in_buf, ctypes.POINTER(ctypes.c_ubyte)))

    ent_buf = (ctypes.c_ubyte * len(entropy)).from_buffer_copy(entropy)
    ent_blob = _DATA_BLOB(len(entropy), ctypes.cast(ent_buf, ctypes.POINTER(ctypes.c_ubyte)))

    out_blob = _DATA_BLOB()
    ok = fn_protect(
        ctypes.byref(in_blob),
        "AutoCommodityTrader_MXV_AgentVault",
        ctypes.byref(ent_blob),
        None,
        None,
        CRYPTPROTECT_UI_FORBIDDEN,
        ctypes.byref(out_blob),
    )
    if not ok:
        err_code = ctypes.get_last_error()
        raise OSError(f"Windows DPAPI CryptProtectData failed with error code {err_code}")

    try:
        return ctypes.string_at(out_blob.pbData, out_blob.cbData)
    finally:
        if out_blob.pbData:
            fn_free(ctypes.cast(out_blob.pbData, ctypes.c_void_p))


def _dpapi_unprotect_windows(ciphertext: bytes, entropy: bytes = _DPAPI_ENTROPY) -> bytes:
    crypt32 = ctypes.WinDLL("crypt32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

    fn_unprotect = crypt32.CryptUnprotectData
    fn_unprotect.argtypes = [
        ctypes.POINTER(_DATA_BLOB),
        ctypes.POINTER(wintypes.LPWSTR),
        ctypes.POINTER(_DATA_BLOB),
        ctypes.c_void_p,
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.POINTER(_DATA_BLOB),
    ]
    fn_unprotect.restype = wintypes.BOOL

    fn_free = kernel32.LocalFree
    fn_free.argtypes = [ctypes.c_void_p]
    fn_free.restype = ctypes.c_void_p

    in_buf = (ctypes.c_ubyte * len(ciphertext)).from_buffer_copy(ciphertext)
    in_blob = _DATA_BLOB(len(ciphertext), ctypes.cast(in_buf, ctypes.POINTER(ctypes.c_ubyte)))

    ent_buf = (ctypes.c_ubyte * len(entropy)).from_buffer_copy(entropy)
    ent_blob = _DATA_BLOB(len(entropy), ctypes.cast(ent_buf, ctypes.POINTER(ctypes.c_ubyte)))

    out_blob = _DATA_BLOB()
    ok = fn_unprotect(
        ctypes.byref(in_blob),
        None,
        ctypes.byref(ent_blob),
        None,
        None,
        CRYPTPROTECT_UI_FORBIDDEN,
        ctypes.byref(out_blob),
    )
    if not ok:
        err_code = ctypes.get_last_error()
        raise OSError(f"Windows DPAPI CryptUnprotectData failed with error code {err_code}")

    try:
        return ctypes.string_at(out_blob.pbData, out_blob.cbData)
    finally:
        if out_blob.pbData:
            fn_free(ctypes.cast(out_blob.pbData, ctypes.c_void_p))


def _is_sensitive_key(key: str) -> bool:
    norm = str(key).strip().lower()
    snake = ""
    for idx, ch in enumerate(str(key).strip()):
        if ch.isupper() and idx > 0 and str(key)[idx - 1].islower():
            snake += "_" + ch.lower()
        else:
            snake += ch.lower()
    if norm in _SENSITIVE_KEYS or snake in _SENSITIVE_KEYS:
        return True
    return any(sub in norm or sub in snake for sub in _SENSITIVE_SUBSTRINGS)


def sanitize_for_cloud_or_log(payload: Any) -> Any:
    """
    Recursively strips broker credentials, tokens, passwords, and private keys before
    writing logs, SQLite event outbox records, or outbound SaaS Cloud HTTP payloads.
    """
    if isinstance(payload, dict):
        cleaned: Dict[str, Any] = {}
        for k, v in payload.items():
            if _is_sensitive_key(str(k)):
                continue
            cleaned[k] = sanitize_for_cloud_or_log(v)
        return cleaned
    if isinstance(payload, list):
        return [sanitize_for_cloud_or_log(item) for item in payload]
    if isinstance(payload, tuple):
        return tuple(sanitize_for_cloud_or_log(item) for item in payload)
    return payload


class CommodityDPAPIVault:
    """
    Domain-isolated Windows Current-User DPAPI Vault (`_DPAPI_ENTROPY = b"COMMODITY_MXV_AGENT_DPAPI_V1"`).

    Stores:
    1. Per-device Ed25519 private key (PKCS#8 PEM; SPKI SHA-256 DER fingerprint matches Node.js).
    2. Rotating `device_access_token` / `device_refresh_token`.
    3. Cached `signed_entitlement_lease` (`APEX-LEASE-V1`) and `signed_risk_policy` (`APEX-CMDTY-POLICY-V1`).
    4. Local-only encrypted broker credentials (`local_broker_credentials_by_account`) — NEVER exported
       in `load_device_session()` or any cloud payload.
    """

    def __init__(self, vault_file_path: str):
        if sys.platform != "win32":
            raise RuntimeError("CommodityDPAPIVault requires Windows OS (CryptProtectData).")
        self.vault_file_path = os.path.abspath(vault_file_path)
        os.makedirs(os.path.dirname(self.vault_file_path), exist_ok=True)

    def _read_raw_dict(self) -> Dict[str, Any]:
        if not os.path.exists(self.vault_file_path):
            return {}
        with open(self.vault_file_path, "rb") as rf:
            enc_bytes = rf.read()
        if not enc_bytes:
            return {}
        plain_bytes = _dpapi_unprotect_windows(enc_bytes)
        return json.loads(plain_bytes.decode("utf-8"))

    def _write_raw_dict(self, payload: Dict[str, Any]) -> None:
        raw_bytes = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        enc_bytes = _dpapi_protect_windows(raw_bytes)
        tmp_path = f"{self.vault_file_path}.tmp"
        with open(tmp_path, "wb") as wf:
            wf.write(enc_bytes)
        os.replace(tmp_path, self.vault_file_path)

    def get_or_create_device_ed25519_keypair(self) -> Tuple[Ed25519PrivateKey, str, str]:
        """
        Returns `(private_key, public_key_pem_spki, public_key_fingerprint_sha256)`.
        Matches Node.js `parseAndFingerprintEd25519PublicKeyPem()` SPKI DER SHA-256 hex byte-for-byte.
        """
        state = self._read_raw_dict()
        priv_pem = state.get("device_ed25519_private_pem")
        if priv_pem:
            priv_key = serialization.load_pem_private_key(priv_pem.encode("utf-8"), password=None)
            assert isinstance(priv_key, Ed25519PrivateKey)
        else:
            priv_key = Ed25519PrivateKey.generate()
            priv_pem_bytes = priv_key.private_bytes(
                encoding=serialization.Encoding.PEM,
                format=serialization.PrivateFormat.PKCS8,
                encryption_algorithm=serialization.NoEncryption(),
            )
            state["device_ed25519_private_pem"] = priv_pem_bytes.decode("utf-8")
            self._write_raw_dict(state)

        pub_key = priv_key.public_key()
        pub_pem = (
            pub_key.public_bytes(
                encoding=serialization.Encoding.PEM,
                format=serialization.PublicFormat.SubjectPublicKeyInfo,
            )
            .decode("utf-8")
            .strip()
        )
        pub_der = pub_key.public_bytes(
            encoding=serialization.Encoding.DER,
            format=serialization.PublicFormat.SubjectPublicKeyInfo,
        )
        fingerprint_sha256 = hashlib.sha256(pub_der).hexdigest()
        return priv_key, pub_pem, fingerprint_sha256

    def sign_canonical_message_base64(self, canonical_message: str) -> str:
        priv_key, _, _ = self.get_or_create_device_ed25519_keypair()
        sig_bytes = priv_key.sign(canonical_message.encode("utf-8"))
        return base64.b64encode(sig_bytes).decode("ascii")

    def save_device_session(
        self,
        *,
        device_id: str,
        commodity_agent_id: str,
        license_id: str,
        access_token: str,
        refresh_token: str,
        signed_lease: Optional[Dict[str, Any]] = None,
        signed_risk_policy: Optional[Dict[str, Any]] = None,
    ) -> None:
        state = self._read_raw_dict()
        state["device_id"] = device_id
        state["commodity_agent_id"] = commodity_agent_id
        state["license_id"] = license_id
        state["device_access_token"] = access_token
        state["device_refresh_token"] = refresh_token
        if signed_lease is not None:
            state["signed_entitlement_lease"] = signed_lease
        if signed_risk_policy is not None:
            state["signed_risk_policy"] = signed_risk_policy
        self._write_raw_dict(state)

    def save_cached_risk_policy(self, signed_risk_policy: Dict[str, Any]) -> None:
        state = self._read_raw_dict()
        state["signed_risk_policy"] = signed_risk_policy
        self._write_raw_dict(state)

    def load_device_session(self) -> Dict[str, Any]:
        """
        Loads cloud session state ONLY (strictly excludes `local_broker_credentials_by_account`).
        """
        state = self._read_raw_dict()
        return {
            "device_id": state.get("device_id"),
            "commodity_agent_id": state.get("commodity_agent_id"),
            "license_id": state.get("license_id"),
            "device_access_token": state.get("device_access_token"),
            "device_refresh_token": state.get("device_refresh_token"),
            "signed_entitlement_lease": state.get("signed_entitlement_lease"),
            "signed_risk_policy": state.get("signed_risk_policy"),
        }

    def store_local_broker_credentials(
        self,
        *,
        account_id: str,
        provider_code: str,
        credentials: Dict[str, Any],
    ) -> None:
        """
        Stores customer broker credentials exclusively inside the local Windows DPAPI vault.
        These secrets never leave the local machine.
        """
        if not account_id or not provider_code:
            raise ValueError("account_id and provider_code are required.")
        state = self._read_raw_dict()
        by_acct = dict(state.get("local_broker_credentials_by_account") or {})
        by_acct[str(account_id)] = {
            "account_id": str(account_id),
            "provider_code": str(provider_code).upper(),
            "credentials": dict(credentials),
        }
        state["local_broker_credentials_by_account"] = by_acct
        self._write_raw_dict(state)

    def load_local_broker_credentials(self, account_id: str) -> Optional[Dict[str, Any]]:
        state = self._read_raw_dict()
        by_acct = state.get("local_broker_credentials_by_account") or {}
        entry = by_acct.get(str(account_id))
        return dict(entry) if isinstance(entry, dict) else None

    def delete_local_broker_credentials(self, account_id: str) -> None:
        state = self._read_raw_dict()
        by_acct = dict(state.get("local_broker_credentials_by_account") or {})
        if str(account_id) in by_acct:
            by_acct.pop(str(account_id), None)
            state["local_broker_credentials_by_account"] = by_acct
            self._write_raw_dict(state)

    def export_cloud_safe_diagnostics(self) -> Dict[str, Any]:
        """
        Returns redacted metadata safe for SaaS diagnostics (`zero secret leakage`).
        """
        state = self._read_raw_dict()
        by_acct = state.get("local_broker_credentials_by_account") or {}
        return sanitize_for_cloud_or_log(
            {
                "device_id": state.get("device_id"),
                "commodity_agent_id": state.get("commodity_agent_id"),
                "license_id": state.get("license_id"),
                "has_cached_lease": state.get("signed_entitlement_lease") is not None,
                "has_cached_risk_policy": state.get("signed_risk_policy") is not None,
                "configured_local_broker_accounts": sorted(list(by_acct.keys())),
            }
        )

    def wipe_session_tokens(self) -> None:
        state = self._read_raw_dict()
        for k in (
            "device_access_token",
            "device_refresh_token",
            "signed_entitlement_lease",
            "signed_risk_policy",
        ):
            state.pop(k, None)
        self._write_raw_dict(state)
