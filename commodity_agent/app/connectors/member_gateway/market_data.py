from __future__ import annotations

from typing import Any, Dict

from commodity_quant.market_data.models import NormalizedQuote, VersionedInstrumentSpec

from .mapper import MemberGatewayMapper


class MemberMarketDataAdapter:
    def __init__(self, account_scope: str, catalog: Dict[str, VersionedInstrumentSpec]):
        self.account_scope = account_scope
        self.catalog = dict(catalog)
        self.quotes: Dict[str, NormalizedQuote] = {}

    def ingest_quotes_payload(self, items: list[Dict[str, Any]]) -> None:
        for raw in items:
            inst_id = str(raw["instrument_id"])
            if inst_id in self.catalog:
                self.quotes[inst_id] = MemberGatewayMapper.parse_quote(
                    raw,
                    account_scope=self.account_scope,
                    spec=self.catalog[inst_id],
                )
