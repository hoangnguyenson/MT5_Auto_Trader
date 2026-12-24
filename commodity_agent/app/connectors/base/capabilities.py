from __future__ import annotations

from dataclasses import asdict, dataclass
from typing import Any, Dict


@dataclass(frozen=True)
class ConnectorCapabilities:
    provider_code: str
    paper_mode_only: bool = True
    supports_streaming_quotes: bool = True
    supports_order_modify: bool = True
    supports_partial_fills: bool = True
    supports_client_order_id: bool = True
    max_cl_order_id_bytes: int = 64
    max_orders_per_second_account: int = 10
    max_orders_per_10s_session: int = 300
    gate_a_verified: bool = False
    gate_d_approved: bool = False
    live_routing_enabled: bool = False

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)
