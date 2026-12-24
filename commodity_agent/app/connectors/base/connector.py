from __future__ import annotations

from abc import ABC, abstractmethod
from typing import Any, Dict, List, Optional, Sequence

from commodity_quant.market_data.models import NormalizedQuote, VersionedInstrumentSpec

from .normalized_models import (
    BrokerAccountSnapshot,
    BrokerFillRecord,
    BrokerOrderSnapshot,
    BrokerPositionSnapshot,
    OrderModifyChanges,
    OrderRequest,
)


class TradingConnector(ABC):
    """
    Async TradingConnector abstraction insulating strategy, risk, and reconciliation
    from provider-specific wire protocols (PaperSim, CQG WebAPI, MXV Member Gateway).
    """

    @property
    @abstractmethod
    def capabilities(self) -> Dict[str, Any]:
        """Returns capability and compliance-gate flags dictionary."""

    @abstractmethod
    async def connect(self) -> None:
        """Establishes authenticated broker or paper simulation session."""

    @abstractmethod
    async def disconnect(self) -> None:
        """Gracefully disconnects active session without modifying open positions."""

    @abstractmethod
    async def get_account_info(self) -> BrokerAccountSnapshot:
        """Fetches authoritative Decimal-exact account equity and MXV margin state."""

    @abstractmethod
    async def get_instruments(self) -> Dict[str, VersionedInstrumentSpec]:
        """Returns versioned tradable instrument contract specifications."""

    @abstractmethod
    async def get_market_data(
        self, instrument_ids: Optional[Sequence[str]] = None
    ) -> Dict[str, NormalizedQuote]:
        """Fetches latest NormalizedQuote snapshot per requested instrument_id."""

    @abstractmethod
    async def get_positions(self) -> List[BrokerPositionSnapshot]:
        """Fetches authoritative open net positions."""

    @abstractmethod
    async def get_orders(self, include_working_only: bool = False) -> List[BrokerOrderSnapshot]:
        """Fetches working and/or historical orders from the session/venue."""

    @abstractmethod
    async def place_order(self, order: OrderRequest) -> BrokerOrderSnapshot:
        """Submits a normalized order intent using deterministic `cl_order_id`."""

    @abstractmethod
    async def modify_order(
        self, cl_order_id_or_ext_id: str, changes: OrderModifyChanges
    ) -> BrokerOrderSnapshot:
        """Modifies an existing working order."""

    @abstractmethod
    async def cancel_order(self, cl_order_id_or_ext_id: str) -> BrokerOrderSnapshot:
        """Cancels an existing working order."""

    async def get_fills(self, cl_order_id: Optional[str] = None) -> List[BrokerFillRecord]:
        """Optional hook returning fill execution records for reconciliation."""
        return []
