"""
APEX SNIPER VIP — Customer-Side MT5 Execution Agent & Trading Safety Package (TASK 10).

Wraps the existing `MT5TradingEngine` (`mt5_engine.py`) non-invasively without modifying
any existing trading strategy, indicator, or 18D AI logic.
"""

from .dpapi_store import DPAPICredentialVault, sanitize_config_for_disk_or_cloud
from .local_state import AgentLocalStateStore, OrderIntentRecord
from .lease_verifier import EntitlementLeaseVerifier, VerifiedLease
from .risk_guard import IndependentRiskGuard, PreTradeDecision
from .engine_adapter import SafeMT5OrderGateway, install_engine_safety_hooks
from .cloud_client import SignedAgentCloudClient, AgentJobDispatcher

__all__ = [
    "DPAPICredentialVault",
    "sanitize_config_for_disk_or_cloud",
    "AgentLocalStateStore",
    "OrderIntentRecord",
    "EntitlementLeaseVerifier",
    "VerifiedLease",
    "IndependentRiskGuard",
    "PreTradeDecision",
    "SafeMT5OrderGateway",
    "install_engine_safety_hooks",
    "SignedAgentCloudClient",
    "AgentJobDispatcher",
]
