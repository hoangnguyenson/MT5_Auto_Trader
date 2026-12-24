from __future__ import annotations

from decimal import Decimal
from typing import Any, Dict, Optional

from ..base.normalized_models import (
    BrokerAccountSnapshot,
    BrokerOrderSnapshot,
    BrokerPositionSnapshot,
)
from .mapper import MemberGatewayMapper


class MemberTradingAdapter:
    def __init__(self, account_id: str, account_mode: str, fx_rate_usd_vnd: Decimal):
        self.account_id = account_id
        self.account_mode = account_mode
        self.fx_rate_usd_vnd = fx_rate_usd_vnd
        self.orders_by_cl_id: Dict[str, BrokerOrderSnapshot] = {}
        self.positions_by_inst: Dict[str, BrokerPositionSnapshot] = {}
        self.account_snapshot: Optional[BrokerAccountSnapshot] = None

    def ingest_frame(self, frame: Dict[str, Any]) -> None:
        if "order" in frame and isinstance(frame["order"], dict):
            snap = MemberGatewayMapper.parse_order_snapshot(frame["order"], self.account_id)
            self.orders_by_cl_id[snap.cl_order_id] = snap
        for raw_ord in frame.get("orders") or []:
            snap = MemberGatewayMapper.parse_order_snapshot(raw_ord, self.account_id)
            self.orders_by_cl_id[snap.cl_order_id] = snap
        for raw_pos in frame.get("positions") or []:
            psnap = MemberGatewayMapper.parse_position_snapshot(raw_pos, self.account_id)
            if psnap.net_qty_lots == 0:
                self.positions_by_inst.pop(psnap.instrument_id, None)
            else:
                self.positions_by_inst[psnap.instrument_id] = psnap
        if "account" in frame and isinstance(frame["account"], dict):
            self.account_snapshot = MemberGatewayMapper.parse_account_snapshot(
                frame["account"],
                self.account_id,
                self.account_mode,
                self.fx_rate_usd_vnd,
            )
