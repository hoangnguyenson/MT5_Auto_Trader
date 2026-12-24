from __future__ import annotations

BLOCKED_GATE_DEFAULT_MESSAGE = (
    "BLOCKED: Verified CQG/Member API credentials and Compliance Gates A & D approval required"
)


class CommodityConnectorError(Exception):
    """Base exception for Commodity TradingConnector failures."""


class BlockedApiGateError(CommodityConnectorError):
    """
    Raised whenever live or unprovisioned external broker connection is attempted
    without verified credentials, official endpoint, and Compliance Gates A & D approval.
    """

    def __init__(self, message: str = BLOCKED_GATE_DEFAULT_MESSAGE):
        super().__init__(message)


class OrderTimeoutAmbiguousError(CommodityConnectorError):
    """
    Raised when an order submission, modification, or cancellation times out ambiguously.
    Callers MUST mark the order `UNKNOWN` and reconcile against broker state without blind retry.
    """


class BrokerRejectedError(CommodityConnectorError):
    """Deterministic rejection returned by broker or paper matching engine."""

    def __init__(self, reason_code: str, message: str):
        super().__init__(f"[{reason_code}] {message}")
        self.reason_code = reason_code
        self.detail_message = message


class BrokerDisconnectedError(CommodityConnectorError):
    """Raised when connector transport is disconnected or unavailable."""


class ClientRateLimitExceededError(CommodityConnectorError):
    """Raised when local client-side order rate limiter blocks excessive submission burst."""

    def __init__(self, scope: str, message: str):
        super().__init__(f"[{scope}] {message}")
        self.scope = scope
