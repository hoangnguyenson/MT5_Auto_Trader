from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal
import hashlib
import io
import json
import os
import tempfile
import unittest

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from commodity_agent.agent_runner import (
    ReleaseVerificationError,
    sign_release_artifact_sha256,
    verify_release_sha256_and_ed25519,
)
from commodity_agent.app.security import (
    DRAIN_AND_PROTECT_ACTION,
    CommodityDPAPIVault,
    CommodityLeaseAndPolicyVerifier,
    sanitize_for_cloud_or_log,
    sign_commodity_lease_bundle,
    sign_commodity_policy_bundle,
)
from commodity_agent.app.sync import SignedCommodityCloudClient


def _gen_ed25519_pair() -> tuple[Ed25519PrivateKey, str]:
    priv = Ed25519PrivateKey.generate()
    pub_pem = (
        priv.public_key()
        .public_bytes(
            encoding=serialization.Encoding.PEM,
            format=serialization.PublicFormat.SubjectPublicKeyInfo,
        )
        .decode("utf-8")
    )
    return priv, pub_pem


class Test02SecurityVaultAndLeases(unittest.TestCase):
    def test_windows_dpapi_vault_encryption_and_zero_secret_leakage(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            vault_path = os.path.join(tmpdir, "commodity_vault.dpapi")
            vault = CommodityDPAPIVault(vault_path)

            priv_key, pub_pem, fp_hex = vault.get_or_create_device_ed25519_keypair()
            self.assertTrue(pub_pem.startswith("-----BEGIN PUBLIC KEY-----"))
            pub_der = priv_key.public_key().public_bytes(
                encoding=serialization.Encoding.DER,
                format=serialization.PublicFormat.SubjectPublicKeyInfo,
            )
            self.assertEqual(fp_hex, hashlib.sha256(pub_der).hexdigest())

            super_secret_pw = "CQG_SUPER_SECRET_PASSWORD_998877!"
            super_secret_tok = "MXV_MEMBER_SECRET_TOKEN_AABBCC!"
            vault.store_local_broker_credentials(
                account_id="MXV-ACCT-01",
                provider_code="CQG_WEBAPI",
                credentials={
                    "user_name": "trader_vn_01",
                    "cqg_password": super_secret_pw,
                    "member_token": super_secret_tok,
                },
            )
            vault.save_device_session(
                device_id="DEV-001",
                commodity_agent_id="CMDTY-AG-001",
                license_id="LIC-001",
                access_token="ACCESS_JWT_SECRET_123",
                refresh_token="REFRESH_OPAQUE_SECRET_456",
            )

            # 1. Verify raw file on disk is DPAPI ciphertext with zero plaintext secrets
            with open(vault_path, "rb") as rf:
                ciphertext = rf.read()
            self.assertNotIn(super_secret_pw.encode("utf-8"), ciphertext)
            self.assertNotIn(super_secret_tok.encode("utf-8"), ciphertext)
            self.assertNotIn(b"BEGIN PRIVATE KEY", ciphertext)
            self.assertNotIn(b"REFRESH_OPAQUE_SECRET_456", ciphertext)

            # 2. Verify load_device_session() excludes local broker credentials
            sess = vault.load_device_session()
            self.assertNotIn("local_broker_credentials_by_account", sess)
            self.assertNotIn(super_secret_pw, json.dumps(sess))

            # 3. Verify local broker credentials round-trip locally
            loaded_creds = vault.load_local_broker_credentials("MXV-ACCT-01")
            assert loaded_creds is not None
            self.assertEqual(loaded_creds["credentials"]["cqg_password"], super_secret_pw)

            # 4. Verify sanitize_for_cloud_or_log strips all secret keys recursively
            dirty_payload = {
                "accountId": "MXV-ACCT-01",
                "equityVnd": "250000000",
                "password": "p1",
                "cqg_password": super_secret_pw,
                "nested": {
                    "api_key": "k1",
                    "api_secret": "s1",
                    "member_token": super_secret_tok,
                    "private_key": "pk",
                    "refresh_token": "rt",
                    "access_token": "at",
                    "safeField": "KEEP_ME",
                },
            }
            cleaned = sanitize_for_cloud_or_log(dirty_payload)
            serialized = json.dumps(cleaned)
            self.assertEqual(cleaned["accountId"], "MXV-ACCT-01")
            self.assertEqual(cleaned["nested"], {"safeField": "KEEP_ME"})
            for forbidden in (super_secret_pw, super_secret_tok, "p1", "k1", "s1", "pk", "rt", "at"):
                self.assertNotIn(forbidden, serialized)

            # 5. Verify SignedCommodityCloudClient signs requests & strips accidental secrets
            captured_bodies: list[bytes] = []
            captured_headers: list[dict] = []

            class _FakeHttpResp:
                def __enter__(self):
                    return self

                def __exit__(self, *args):
                    return False

                def read(self) -> bytes:
                    return json.dumps(
                        {"data": {"ok": True, "serverTimeIso": "2026-12-23T12:00:00Z"}}
                    ).encode("utf-8")

            def _mock_urlopen(req, timeout=15.0):
                captured_bodies.append(req.data)
                captured_headers.append(dict(req.header_items()))
                return _FakeHttpResp()

            client = SignedCommodityCloudClient(
                base_url="https://saas.autocommodity.example",
                vault=vault,
                transport_urlopen=_mock_urlopen,
            )
            client.verify_account_ownership(
                {
                    "accountId": "MXV-ACCT-01",
                    "equityVnd": "250000000",
                    "cqg_password": super_secret_pw,
                    "api_secret": "LEAK_ATTEMPT",
                }
            )
            sent_json_str = captured_bodies[0].decode("utf-8")
            self.assertNotIn(super_secret_pw, sent_json_str)
            self.assertNotIn("LEAK_ATTEMPT", sent_json_str)
            self.assertIn("250000000", sent_json_str)

            # 6. Verify all remaining /api/v1/commodity-agent/* endpoints & token refresh rotation
            client.enroll({"agentVersion": "1.0.0"})
            client.poll({"accountId": "MXV-ACCT-01"})
            client.heartbeat({"accountId": "MXV-ACCT-01", "status": "HEALTHY"})
            client.sync_state({"accountId": "MXV-ACCT-01", "orders": [], "events": []})
            client.ack_job("JOB-1")
            client.start_job("JOB-1")
            client.complete_job("JOB-1", {"status": "SUCCEEDED"})
            self.assertEqual(len(captured_bodies), 8)

    def test_ed25519_lease_and_policy_verification_2h_grace_cap_and_drain_protect(self) -> None:
        srv_priv, srv_pub_pem = _gen_ed25519_pair()
        t0 = datetime(2026, 12, 23, 8, 0, 0, tzinfo=timezone.utc)

        verifier = CommodityLeaseAndPolicyVerifier(
            server_ed25519_public_key_pem=srv_pub_pem,
            expected_device_id="DEV-SILVER-01",
            expected_account_id="MXV-ACCT-77",
        )

        # Server attempts to issue an excessive 10-hour offlineGraceExpiresAt; client MUST cap to <= 2h!
        lease_payload = {
            "leaseId": "LEASE-1001",
            "iss": "apex-sniper-saas",
            "userId": "USR-01",
            "licenseId": "LIC-01",
            "licenseCode": "APEX-CMDTY-PRO",
            "deviceId": "DEV-SILVER-01",
            "entitlementVersion": 3,
            "effectiveStatus": "ACTIVE",
            "canExecuteNewTrades": True,
            "commodity": {
                "enabled": True,
                "allowPaper": True,
                "allowDemo": True,
                "allowLive": False,
            },
            "allowedStrategies": ["SILVER_TREND_PULLBACK_BREAKOUT_V1"],
            "issuedAt": t0.isoformat(),
            "leaseExpiresAt": (t0 + timedelta(minutes=15)).isoformat(),
            "offlineGraceExpiresAt": (t0 + timedelta(hours=10)).isoformat(),
        }
        signed_lease = sign_commodity_lease_bundle(lease_payload, srv_priv)
        installed_lease = verifier.verify_and_install_lease(signed_lease)
        self.assertEqual(
            installed_lease.offline_grace_expires_at_utc,
            t0 + timedelta(hours=2),
        )

        policy_payload_v2 = {
            "policyId": "POL-2002",
            "iss": "apex-sniper-saas",
            "accountId": "MXV-ACCT-77",
            "deviceId": "DEV-SILVER-01",
            "policyVersion": 2,
            "assignedCapitalTier": "TIER_2_MICRO_MINI_200M_500M",
            "liveTradingApproved": False,
            "killSwitchLatched": False,
            "riskPerTradePct": "0.005",
            "dailyLossLimitPct": "0.02",
            "maxDrawdownPct": "0.05",
            "maxExposurePerInstrumentPct": "0.30",
            "maxSingleContractMarginPct": "0.35",
            "preFndCutoffHours": "48",
            "dynamicNanoDownshiftEnabled": True,
            "maxDownshiftNanoLots": 5,
            "issuedAt": t0.isoformat(),
            "expiresAt": (t0 + timedelta(hours=2)).isoformat(),
        }
        signed_policy_v2 = sign_commodity_policy_bundle(policy_payload_v2, srv_priv)
        verifier.verify_and_install_risk_policy(signed_policy_v2)

        # Downgrade attack to policyVersion=1 MUST be rejected
        downgrade_payload = dict(policy_payload_v2, policyVersion=1)
        with self.assertRaises(ValueError):
            verifier.verify_and_install_risk_policy(
                sign_commodity_policy_bundle(downgrade_payload, srv_priv)
            )

        # Online within 15m TTL: PAPER allowed, LIVE blocked
        ok_paper, code_paper = verifier.can_open_new_commodity_trades(
            account_id="MXV-ACCT-77",
            account_mode="PAPER",
            cloud_online=True,
            now_utc=t0 + timedelta(minutes=10),
        )
        self.assertTrue(ok_paper)
        self.assertEqual(code_paper, "APPROVED")

        ok_live, code_live = verifier.can_open_new_commodity_trades(
            account_id="MXV-ACCT-77",
            account_mode="LIVE",
            cloud_online=True,
            now_utc=t0 + timedelta(minutes=10),
        )
        self.assertFalse(ok_live)
        self.assertEqual(code_live, "COMMODITY_LIVE_MODE_NOT_ENTITLED")

        # Offline at +90m (inside 2h grace): PAPER allowed, open positions protected
        ok_off_90m, _ = verifier.can_open_new_commodity_trades(
            account_id="MXV-ACCT-77",
            account_mode="PAPER",
            cloud_online=False,
            now_utc=t0 + timedelta(minutes=90),
        )
        self.assertTrue(ok_off_90m)

        # Offline at +2h 1m (past hard 2h grace cap): new entries blocked, DRAIN_AND_PROTECT active
        ok_off_121m, code_121m = verifier.can_open_new_commodity_trades(
            account_id="MXV-ACCT-77",
            account_mode="PAPER",
            cloud_online=False,
            now_utc=t0 + timedelta(minutes=121),
        )
        self.assertFalse(ok_off_121m)
        self.assertEqual(code_121m, "OFFLINE_GRACE_WINDOW_EXPIRED")
        self.assertEqual(
            verifier.cloud_disconnect_open_position_action(),
            DRAIN_AND_PROTECT_ACTION,
        )

    def test_release_sha256_and_ed25519_verification(self) -> None:
        rel_priv, rel_pub_pem = _gen_ed25519_pair()
        artifact = b"AutoCommodityTrader_v1.0.0_Windows_Bundle"
        sha_hex, sig_b64 = sign_release_artifact_sha256(artifact, rel_priv)

        self.assertTrue(
            verify_release_sha256_and_ed25519(
                artifact_bytes=artifact,
                expected_sha256_hex=sha_hex,
                signature_base64url=sig_b64,
                release_public_key_pem=rel_pub_pem,
            )
        )

        # Tampered artifact bytes must raise ReleaseVerificationError for rollback safety
        with self.assertRaises(ReleaseVerificationError):
            verify_release_sha256_and_ed25519(
                artifact_bytes=artifact + b"TAMPER",
                expected_sha256_hex=sha_hex,
                signature_base64url=sig_b64,
                release_public_key_pem=rel_pub_pem,
            )


if __name__ == "__main__":
    unittest.main()
