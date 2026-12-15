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
_DPAPI_ENTROPY = b"APEX_SNIPER_VIP_MT5_AGENT_DPAPI_V1"

_SENSITIVE_CONFIG_KEYS = {
    "mt5_password",
    "password",
    "passwd",
    "pwd",
    "investor_password",
    "master_password",
    "device_private_key_pem",
    "device_access_token",
    "device_refresh_token",
    "secret",
}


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
        "ApexSniperVIP_AgentVault",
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


def sanitize_config_for_disk_or_cloud(raw_dict: Dict[str, Any]) -> Dict[str, Any]:
    """
    Recursively strips `mt5_password` and any secret/token keys before saving
    plaintext `bot_config.json` or transmitting configuration metadata to the SaaS Cloud.
    """
    cleaned: Dict[str, Any] = {}
    for k, v in (raw_dict or {}).items():
        k_low = str(k).strip().lower()
        if k_low in _SENSITIVE_CONFIG_KEYS or "password" in k_low or "private_key" in k_low:
            continue
        if isinstance(v, dict):
            cleaned[k] = sanitize_config_for_disk_or_cloud(v)
        else:
            cleaned[k] = v
    return cleaned


class DPAPICredentialVault:
    """
    Windows Current-User DPAPI encrypted vault storing:
    - Per-device Ed25519 private key (never leaves the local machine; never stored in plaintext).
    - Short-lived rotating `device_sessions` tokens (`deviceAccessToken`, `deviceRefreshToken`).
    - Optional cached signed Entitlement Lease for bounded offline grace operation.
    """

    def __init__(self, vault_file_path: str):
        if sys.platform != "win32":
            raise RuntimeError("DPAPICredentialVault requires Windows OS (CryptProtectData).")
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
        Matches Node.js `parseAndFingerprintEd25519PublicKeyPem()` SPKI DER SHA-256 fingerprint byte-for-byte.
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
        agent_id: str,
        license_id: str,
        access_token: str,
        refresh_token: str,
        signed_lease: Optional[Dict[str, Any]] = None,
    ) -> None:
        state = self._read_raw_dict()
        state["device_id"] = device_id
        state["agent_id"] = agent_id
        state["license_id"] = license_id
        state["device_access_token"] = access_token
        state["device_refresh_token"] = refresh_token
        if signed_lease is not None:
            state["signed_entitlement_lease"] = signed_lease
        self._write_raw_dict(state)

    def load_device_session(self) -> Dict[str, Any]:
        state = self._read_raw_dict()
        return {
            "device_id": state.get("device_id"),
            "agent_id": state.get("agent_id"),
            "license_id": state.get("license_id"),
            "device_access_token": state.get("device_access_token"),
            "device_refresh_token": state.get("device_refresh_token"),
            "signed_entitlement_lease": state.get("signed_entitlement_lease"),
        }

    def wipe_session_tokens(self) -> None:
        """
        Wipes cloud session tokens & cached lease upon revocation or user logout
        while preserving the device Ed25519 identity keypair unless explicitly deleted.
        """
        state = self._read_raw_dict()
        for k in (
            "device_access_token",
            "device_refresh_token",
            "signed_entitlement_lease",
        ):
            state.pop(k, None)
        self._write_raw_dict(state)
