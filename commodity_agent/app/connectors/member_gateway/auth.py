from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Dict, Optional

from ..base.errors import BLOCKED_GATE_DEFAULT_MESSAGE, BlockedApiGateError


@dataclass(frozen=True)
class MemberGatewayCredentials:
    member_code: str
    account_id: str
    api_key: str
    member_token: str


def build_member_auth_handshake(creds: Optional[MemberGatewayCredentials]) -> Dict[str, Any]:
    if (
        creds is None
        or not creds.member_code
        or not creds.account_id
        or not creds.api_key
        or not creds.member_token
    ):
        raise BlockedApiGateError(BLOCKED_GATE_DEFAULT_MESSAGE)
    return {
        "op": "AUTH",
        "member_code": creds.member_code,
        "account_id": creds.account_id,
        "api_key": creds.api_key,
        "member_token": creds.member_token,
    }
