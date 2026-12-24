from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Dict, Optional

from commodity_quant.market_data.models import NormalizedQuote, VersionedInstrumentSpec

from .mapper import CqgProtobufMapper


class CqgMarketDataHandler:
    """
    Manages CQG symbol resolution (`SymbolResolutionRequest`), contract metadata,
    and `RealTimeMarketData` stream normalization.
    """

    def __init__(
        self,
        *,
        account_scope: str,
        catalog: Dict[str, VersionedInstrumentSpec],
    ):
        self.account_scope = account_scope
        self.catalog = dict(catalog)
        self.contract_id_by_instrument: Dict[str, int] = {}
        self.instrument_by_contract_id: Dict[int, str] = {}
        self.quotes_by_instrument: Dict[str, NormalizedQuote] = {}

    def register_contract_mapping(self, instrument_id: str, contract_id: int) -> None:
        self.contract_id_by_instrument[instrument_id] = int(contract_id)
        self.instrument_by_contract_id[int(contract_id)] = instrument_id

    def handle_information_report(self, info_report: Dict[str, Any]) -> None:
        sym_rep = info_report.get("symbol_resolution_report")
        if sym_rep:
            meta = sym_rep.get("contract_metadata") or {}
            inst_id = str(meta.get("instrument_id") or sym_rep.get("symbol") or "")
            cid = meta.get("contract_id")
            if inst_id and cid is not None:
                self.register_contract_mapping(inst_id, int(cid))

    def handle_realtime_market_data(
        self,
        md_msg: Dict[str, Any],
        *,
        received_at_utc: Optional[datetime] = None,
    ) -> Optional[NormalizedQuote]:
        cid = int(md_msg["contract_id"])
        inst_id = self.instrument_by_contract_id.get(cid)
        if inst_id is None or inst_id not in self.catalog:
            return None
        spec = self.catalog[inst_id]
        recv_ts = received_at_utc or datetime.now(timezone.utc)
        quote = CqgProtobufMapper.parse_realtime_market_data(
            md_msg,
            account_scope=self.account_scope,
            instrument_id=inst_id,
            spec=spec,
            received_at_utc=recv_ts,
        )
        self.quotes_by_instrument[inst_id] = quote
        return quote
