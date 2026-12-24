from __future__ import annotations

from collections import deque
from decimal import Decimal
import time
from typing import Any, Callable, Deque, Dict, Optional

from commodity_quant.market_data.models import VersionedInstrumentSpec

from ..base.errors import ClientRateLimitExceededError
from ..base.normalized_models import (
    BrokerAccountSnapshot,
    BrokerOrderSnapshot,
    BrokerPositionSnapshot,
)
from .mapper import CqgProtobufMapper, validate_cqg_cl_order_id


class CqgOrderRateLimiter:
    """
    Sliding-window local client rate limiter matching CQG WebAPI operational limits:
    - Max 10 order requests / 1.0 second / account
    - Max 300 order requests / 10.0 seconds / WebSocket session
    """

    def __init__(
        self,
        *,
        max_per_sec_account: int = 10,
        max_per_10s_session: int = 300,
        monotonic_fn: Optional[Callable[[], float]] = None,
    ):
        self.max_per_sec_account = int(max_per_sec_account)
        self.max_per_10s_session = int(max_per_10s_session)
        self._now_fn = monotonic_fn or time.monotonic
        self._account_windows: Dict[str, Deque[float]] = {}
        self._session_window: Deque[float] = deque()

    def check_and_record(self, account_id: str) -> None:
        now = float(self._now_fn())
        acct_q = self._account_windows.setdefault(account_id, deque())

        while acct_q and (now - acct_q[0]) >= 1.0:
            acct_q.popleft()
        while self._session_window and (now - self._session_window[0]) >= 10.0:
            self._session_window.popleft()

        if len(acct_q) >= self.max_per_sec_account:
            raise ClientRateLimitExceededError(
                "CQG_ACCOUNT_1S_LIMIT",
                f"Exceeded CQG client limit of {self.max_per_sec_account} orders/sec for account {account_id}.",
            )
        if len(self._session_window) >= self.max_per_10s_session:
            raise ClientRateLimitExceededError(
                "CQG_SESSION_10S_LIMIT",
                f"Exceeded CQG session limit of {self.max_per_10s_session} orders/10s.",
            )

        acct_q.append(now)
        self._session_window.append(now)


class CqgTradingHandler:
    """
    Maintains authoritative CQG order, position, and account summary snapshots from `ServerMsg`
    while enforcing `cl_order_id <= 64B` and local rate limits before outbound transmission.
    """

    def __init__(
        self,
        *,
        account_id: str,
        account_mode: str,
        catalog: Dict[str, VersionedInstrumentSpec],
        fx_rate_usd_vnd: Decimal,
        rate_limiter: Optional[CqgOrderRateLimiter] = None,
    ):
        self.account_id = account_id
        self.account_mode = account_mode
        self.catalog = dict(catalog)
        self.fx_rate_usd_vnd = fx_rate_usd_vnd
        self.rate_limiter = rate_limiter or CqgOrderRateLimiter()

        self.orders_by_cl_id: Dict[str, BrokerOrderSnapshot] = {}
        self.positions_by_instrument: Dict[str, BrokerPositionSnapshot] = {}
        self.latest_account_snapshot: Optional[BrokerAccountSnapshot] = None

    def preflight_order_check(self, cl_order_id: str) -> None:
        validate_cqg_cl_order_id(cl_order_id)
        self.rate_limiter.check_and_record(self.account_id)

    def handle_server_trade_messages(
        self,
        server_msg: Dict[str, Any],
        instrument_by_contract_id: Dict[int, str],
    ) -> None:
        for ord_status in server_msg.get("order_statuses") or []:
            cid = int(ord_status["contract_id"])
            inst_id = instrument_by_contract_id.get(cid)
            if inst_id and inst_id in self.catalog:
                snap = CqgProtobufMapper.parse_order_status(
                    ord_status,
                    account_id=self.account_id,
                    instrument_id=inst_id,
                    spec=self.catalog[inst_id],
                )
                self.orders_by_cl_id[snap.cl_order_id] = snap

        for pos_status in server_msg.get("position_statuses") or []:
            cid = int(pos_status["contract_id"])
            inst_id = instrument_by_contract_id.get(cid)
            if inst_id and inst_id in self.catalog:
                psnap = CqgProtobufMapper.parse_position_status(
                    pos_status,
                    account_id=self.account_id,
                    instrument_id=inst_id,
                    spec=self.catalog[inst_id],
                    fx_rate_usd_vnd=self.fx_rate_usd_vnd,
                )
                if psnap.net_qty_lots == 0:
                    self.positions_by_instrument.pop(inst_id, None)
                else:
                    self.positions_by_instrument[inst_id] = psnap

        for acct_status in server_msg.get("account_summary_statuses") or []:
            self.latest_account_snapshot = CqgProtobufMapper.parse_account_summary(
                acct_status,
                account_id=self.account_id,
                account_mode=self.account_mode,
                fx_rate_usd_vnd=self.fx_rate_usd_vnd,
            )
