from collections import namedtuple
import datetime
import threading
import time
from typing import Any, Callable, Dict, List, Optional

from .local_state import AgentLocalStateStore, OrderIntentRecord
from .risk_guard import IndependentRiskGuard

SyntheticOrderResult = namedtuple("SyntheticOrderResult", ["retcode", "order", "deal", "comment"])

# MT5 standard retcodes & constants (works identically with real MetaTrader5 or mocked MT5 in tests)
TRADE_ACTION_DEAL = 1
TRADE_ACTION_SLTP = 6
ORDER_TYPE_BUY = 0
ORDER_TYPE_SELL = 1
POSITION_TYPE_BUY = 0
POSITION_TYPE_SELL = 1
DEAL_ENTRY_IN = 0
ORDER_FILLING_FOK = 0
ORDER_FILLING_IOC = 1
ORDER_FILLING_RETURN = 2

TRADE_RETCODE_PLACED = 10008
TRADE_RETCODE_DONE = 10009
TRADE_RETCODE_TIMEOUT = 10012
TRADE_RETCODE_REJECT = 10006
TRADE_RETCODE_MARKET_CLOSED = 10018
TRADE_RETCODE_NO_MONEY = 10019
TRADE_RETCODE_INVALID_FILL = 10030
TRADE_RETCODE_CONNECTION = 10031

AMBIGUOUS_UNCERTAIN_RETCODES = {
    TRADE_RETCODE_PLACED,
    TRADE_RETCODE_TIMEOUT,
    TRADE_RETCODE_CONNECTION,
}

TERMINAL_NON_EXEC_ORDER_STATES = {
    2,  # ORDER_STATE_CANCELED
    6,  # ORDER_STATE_EXPIRED
    8,  # ORDER_STATE_REJECTED
}

NOT_EXECUTED_CONFIRMATION_DELAY_MS = 45_000

TF_PERIOD_SECONDS: Dict[str, int] = {
    "M1": 60,
    "M5": 300,
    "M15": 900,
    "M30": 1800,
    "H1": 3600,
    "H4": 14_400,
}


def normalize_canonical_symbol_for_lock(raw_symbol: str) -> str:
    """
    Matches `config.py:normalize_canonical_symbol` so `candle_lock_key = f"{canon_sym}_{tf}"`
    aligns 1:1 with `mt5_engine.py:4138` even when broker aliases (`XAUUSDm`, `EURUSDm`, `USTECm`) are passed.
    """
    try:
        from config import normalize_canonical_symbol

        return str(normalize_canonical_symbol(raw_symbol))
    except Exception:
        s = str(raw_symbol or "").strip().upper()
        if "XAU" in s or s.startswith("GOLD"):
            return "XAUUSD"
        if "USTEC" in s or "NAS100" in s or "US100" in s:
            return "NAS100"
        if "US500" in s or "SPX" in s or "SP500" in s:
            return "US500"
        if "US30" in s or "DJ30" in s or "WS30" in s:
            return "US30"
        if "OIL" in s or "XTI" in s or "WTI" in s:
            return "USOIL"
        if "BTC" in s:
            return "BTCUSD"
        return s.rstrip("MC.")


def normalize_to_tz_naive_bar_iso(raw_ts: Any) -> str:
    """
    Normalizes any `pd.Timestamp`, `datetime`, or ISO string into a canonical tz-naive UTC
    `YYYY-MM-DD HH:MM:SS` string matching `mt5_engine.py:752` (`pd.to_datetime(df["time"], unit="s")`).
    """
    try:
        import pandas as pd

        ts = pd.Timestamp(raw_ts)
        if ts.tzinfo is not None:
            ts = ts.tz_convert("UTC").tz_localize(None)
        return ts.strftime("%Y-%m-%d %H:%M:%S")
    except Exception:
        s = str(raw_ts).strip()
        if s.endswith("Z"):
            s = s[:-1] + "+00:00"
        try:
            dt = datetime.datetime.fromisoformat(s)
            if dt.tzinfo is not None:
                dt = dt.astimezone(datetime.timezone.utc).replace(tzinfo=None)
            return dt.strftime("%Y-%m-%d %H:%M:%S")
        except Exception:
            return s


def hydrate_tz_naive_pd_timestamp(bar_iso: str) -> Any:
    import pandas as pd

    ts = pd.Timestamp(bar_iso)
    if ts.tzinfo is not None:
        ts = ts.tz_convert("UTC").tz_localize(None)
    return ts


def compute_floored_broker_bar_iso(broker_epoch_msc: int, tf: str) -> str:
    period_sec = TF_PERIOD_SECONDS.get(tf.upper(), 900)
    epoch_sec = max(0, int(broker_epoch_msc // 1000))
    floored_sec = (epoch_sec // period_sec) * period_sec
    dt_naive = datetime.datetime.fromtimestamp(
        floored_sec, tz=datetime.timezone.utc
    ).replace(tzinfo=None)
    return dt_naive.strftime("%Y-%m-%d %H:%M:%S")


def classify_symbol_category(raw_symbol: str) -> str:
    """
    Mirrors `config.py:INSTRUMENT_CATALOG` and `backend/src/modules/mt5/mt5.service.ts:classifyTradingSymbol`
    into the 5 canonical asset categories (`FOREX`, `GOLD`, `INDEX`, `ENERGY`, `CRYPTO`).
    """
    s = str(raw_symbol or "").strip().upper()
    if any(k in s for k in ("XAU", "XAG")) or s.startswith(("GOLD", "SILVER")):
        return "GOLD"
    if any(
        k in s
        for k in (
            "USTEC",
            "NAS100",
            "US100",
            "NDX",
            "US500",
            "SPX",
            "SP500",
            "US30",
            "DJ30",
            "WS30",
            "GER40",
            "DE40",
            "DAX",
            "UK100",
            "JP225",
        )
    ):
        return "INDEX"
    if any(k in s for k in ("OIL", "XTI", "WTI", "XBR", "BRENT", "NGAS")):
        return "ENERGY"
    if any(k in s for k in ("BTC", "ETH", "SOL", "XRP", "BNB")):
        return "CRYPTO"
    return "FOREX"


class SafeMT5OrderGateway:
    """
    Non-Invasive `mt5.order_send` Safety Interceptor & 4-Surface Broker Reconciler (`HIGH-05`, `HIGH-T10-01`).
    """

    def __init__(
        self,
        *,
        mt5_module: Any,
        state_store: AgentLocalStateStore,
        risk_guard: IndependentRiskGuard,
        ipc_lock: Optional[threading.RLock] = None,
    ):
        self.mt5 = mt5_module
        self.state_store = state_store
        self.risk_guard = risk_guard
        self.ipc_lock = ipc_lock or threading.RLock()
        self._raw_order_send: Callable[[Dict[str, Any]], Any] = mt5_module.order_send
        self._installed = False
        self._active_call_ctx: Optional[Dict[str, Any]] = None
        self._next_idempotency_key: Optional[str] = None
        self._daily_dd_pct_provider: Callable[[], float] = lambda: 0.0
        self._overall_dd_pct_provider: Callable[[], float] = lambda: 0.0

    def install_order_send_hook(self) -> None:
        if not self._installed:
            self._raw_order_send = self.mt5.order_send
            self.mt5.order_send = self.intercepted_order_send
            self._installed = True

    def uninstall_order_send_hook(self) -> None:
        if self._installed:
            self.mt5.order_send = self._raw_order_send
            self._installed = False

    def set_drawdown_providers(
        self,
        *,
        daily_dd_pct_fn: Callable[[], float],
        overall_dd_pct_fn: Callable[[], float],
    ) -> None:
        self._daily_dd_pct_provider = daily_dd_pct_fn
        self._overall_dd_pct_provider = overall_dd_pct_fn

    def arm_next_entry_idempotency_key(self, idempotency_key: str) -> None:
        self._next_idempotency_key = idempotency_key

    def begin_execute_signal_scope(
        self,
        idempotency_key: Optional[str] = None,
        *,
        strategy_code: Optional[str] = None,
        asset_category: Optional[str] = None,
    ) -> None:
        self._active_call_ctx = {
            "idempotency_key": idempotency_key or self._next_idempotency_key,
            "strategy_code": strategy_code,
            "asset_category": asset_category,
            "intent": None,
            "halted_uncertain": False,
        }
        self._next_idempotency_key = None

    def end_execute_signal_scope(self) -> None:
        self._active_call_ctx = None

    def _current_broker_time_msc(self, broker_symbol: str) -> int:
        try:
            tick = self.mt5.symbol_info_tick(broker_symbol)
            t_msc = int(getattr(tick, "time_msc", 0) or 0)
            if t_msc > 0:
                return t_msc
            t_sec = int(getattr(tick, "time", 0) or 0)
            if t_sec > 0:
                return t_sec * 1000
        except Exception:
            pass
        return int(time.time() * 1000)

    def _is_real_mt5_account(self) -> bool:
        try:
            acc = self.mt5.account_info()
            if acc is None:
                return False
            srv_up = str(getattr(acc, "server", "") or "").upper()
            trade_mode = int(getattr(acc, "trade_mode", 0))
            is_demo = (trade_mode == 0) or any(
                k in srv_up for k in ("DEMO", "TRIAL", "PRACTICE")
            )
            return not is_demo
        except Exception:
            return True

    def _snapshot_symbol_tickets_and_bot_exposure(
        self, broker_symbol: str, magic_number: int
    ) -> tuple[List[int], int, float]:
        prior_tickets: List[int] = []
        bot_count = 0
        bot_lots = 0.0
        for pos in (self.mt5.positions_get() or []):
            t = int(getattr(pos, "ticket", 0) or 0)
            if str(getattr(pos, "symbol", "")) == broker_symbol and t > 0:
                prior_tickets.append(t)
            if int(getattr(pos, "magic", -1)) == int(magic_number):
                bot_count += 1
                bot_lots += float(getattr(pos, "volume", 0.0) or 0.0)
        for ord_obj in (self.mt5.orders_get(symbol=broker_symbol) or []):
            ot = int(getattr(ord_obj, "ticket", 0) or 0)
            if ot > 0:
                prior_tickets.append(ot)
        return prior_tickets, bot_count, bot_lots

    def intercepted_order_send(self, request: Dict[str, Any]) -> Any:
        with self.ipc_lock:
            action = int(request.get("action", TRADE_ACTION_DEAL))
            pos_ticket = int(request.get("position", 0) or 0)

            # Protective close orders (position > 0) and SL/TP ratchets ALWAYS pass directly through!
            if action != TRADE_ACTION_DEAL or pos_ticket > 0:
                return self._raw_order_send(request)

            broker_sym = str(request.get("symbol", "")).strip()
            volume = float(request.get("volume", 0.0))
            order_type = int(request.get("type", ORDER_TYPE_BUY))
            direction = "BUY" if order_type == ORDER_TYPE_BUY else "SELL"
            magic = int(request.get("magic", 0))

            ctx = self._active_call_ctx
            if ctx is not None and ctx.get("halted_uncertain"):
                return SyntheticOrderResult(
                    TRADE_RETCODE_TIMEOUT,
                    0,
                    0,
                    "UNCERTAIN_HALTED_PENDING_RECONCILIATION",
                )

            intent: Optional[OrderIntentRecord] = ctx.get("intent") if ctx else None

            if intent is None:
                srv_ts_msc = self._current_broker_time_msc(broker_sym)
                prior_tickets, bot_count, bot_lots = (
                    self._snapshot_symbol_tickets_and_bot_exposure(broker_sym, magic)
                )
                idem_key = (
                    (ctx.get("idempotency_key") if ctx else None)
                    or self._next_idempotency_key
                    or f"entry:{broker_sym}:{direction}:{magic}:{srv_ts_msc // 1000}:{request.get('comment', '')}"
                )
                self._next_idempotency_key = None

                strategy_code = ctx.get("strategy_code") if ctx else None
                asset_category = (
                    (ctx.get("asset_category") if ctx else None)
                    or classify_symbol_category(broker_sym)
                )

                decision = self.risk_guard.evaluate_pre_trade(
                    idempotency_key=idem_key,
                    broker_symbol=broker_sym,
                    volume=volume,
                    is_real_account=self._is_real_mt5_account(),
                    open_bot_positions_count=bot_count,
                    open_bot_exposure_lots=bot_lots,
                    daily_dd_pct=self._daily_dd_pct_provider(),
                    overall_dd_pct=self._overall_dd_pct_provider(),
                    strategy_code=strategy_code,
                    asset_category=asset_category,
                )
                if not decision.allowed:
                    self.state_store.enqueue_event(
                        event_type="RISK_GUARD_BLOCKED_ENTRY",
                        severity="WARN",
                        summary=f"[{decision.reason_code}] {decision.message}",
                        payload={"symbol": broker_sym, "volume": volume},
                    )
                    return SyntheticOrderResult(
                        TRADE_RETCODE_REJECT,
                        0,
                        0,
                        f"RISK_GUARD:{decision.reason_code}",
                    )

                intent = self.state_store.create_pre_send_intent(
                    idempotency_key=idem_key,
                    broker_symbol=broker_sym,
                    direction=direction,
                    volume=volume,
                    magic_number=magic,
                    srv_ts_msc=srv_ts_msc,
                    known_prior_tickets=prior_tickets,
                )
                if ctx is not None:
                    ctx["intent"] = intent
            else:
                # HIGH-T10-01 Fix: Before attempting subsequent fill_candidates (e.g. IOC after 10030 FOK)
                # or margin-shrunk min_lot retry (after 10019), synchronously flip SQLite back to DISPATCHING
                # so an OS/process crash mid-send NEVER leaves a stale REJECTED state!
                self.state_store.update_intent_outcome(
                    intent.intent_id,
                    status="DISPATCHING",
                    mt5_ticket=None,
                    mt5_retcode=None,
                    error_note=None,
                    volume=volume,
                )
                intent.volume = float(volume)
                intent.status = "DISPATCHING"

            send_req = dict(request)
            send_req["comment"] = intent.client_order_id

            try:
                res = self._raw_order_send(send_req)
            except Exception as exc:
                self.state_store.update_intent_outcome(
                    intent.intent_id,
                    status="UNCERTAIN",
                    error_note=f"IPC_EXCEPTION:{type(exc).__name__}",
                    volume=volume,
                )
                self.state_store.enqueue_event(
                    event_type="ORDER_SEND_UNCERTAIN",
                    severity="CRITICAL",
                    client_order_id=intent.client_order_id,
                    summary=f"MT5 IPC exception on {broker_sym}; latched UNCERTAIN pending 4-surface reconciliation",
                )
                if ctx is not None:
                    ctx["halted_uncertain"] = True
                return SyntheticOrderResult(
                    TRADE_RETCODE_CONNECTION,
                    0,
                    0,
                    "UNCERTAIN_IPC_EXCEPTION",
                )

            if res is None or int(getattr(res, "retcode", -1)) in AMBIGUOUS_UNCERTAIN_RETCODES:
                rc = int(getattr(res, "retcode", TRADE_RETCODE_TIMEOUT)) if res is not None else None
                self.state_store.update_intent_outcome(
                    intent.intent_id,
                    status="UNCERTAIN",
                    mt5_retcode=rc,
                    error_note="AMBIGUOUS_OR_TIMEOUT_RESPONSE",
                    volume=volume,
                )
                self.state_store.enqueue_event(
                    event_type="ORDER_SEND_UNCERTAIN",
                    severity="CRITICAL",
                    client_order_id=intent.client_order_id,
                    mt5_retcode=rc,
                    summary=f"Ambiguous MT5 order_send ({rc}) on {broker_sym}; halted retries pending reconciliation",
                )
                if ctx is not None:
                    ctx["halted_uncertain"] = True
                return res

            retcode = int(getattr(res, "retcode", -1))
            if retcode == TRADE_RETCODE_DONE:
                ticket_id = int(getattr(res, "order", 0) or getattr(res, "deal", 0) or 0)
                self.state_store.update_intent_outcome(
                    intent.intent_id,
                    status="FILLED",
                    mt5_ticket=ticket_id,
                    mt5_retcode=retcode,
                    volume=volume,
                )
                self.state_store.enqueue_event(
                    event_type="ORDER_FILLED",
                    severity="INFO",
                    client_order_id=intent.client_order_id,
                    mt5_ticket=ticket_id,
                    mt5_retcode=retcode,
                    summary=f"Filled {direction} {volume:.2f} lot {broker_sym} (#{ticket_id})",
                )
                return res

            self.state_store.update_intent_outcome(
                intent.intent_id,
                status="REJECTED",
                mt5_retcode=retcode,
                error_note=str(getattr(res, "comment", "") or f"RETCODE_{retcode}")[:120],
                volume=volume,
            )
            return res

    def _matches_intent(
        self,
        intent: OrderIntentRecord,
        *,
        ticket: int,
        magic: int,
        symbol: str,
        direction: str,
        volume: float,
        time_msc: int,
        comment: str,
    ) -> bool:
        if int(magic) != int(intent.magic_number):
            return False
        if intent.client_order_id and intent.client_order_id in str(comment or ""):
            return True
        if ticket in intent.known_prior_tickets:
            return False
        if str(symbol) != intent.broker_symbol:
            return False
        if direction.upper() != intent.direction.upper():
            return False
        if abs(float(volume) - float(intent.volume)) > 1e-6:
            return False
        if not ((intent.srv_ts_msc - 5_000) <= int(time_msc) <= (intent.srv_ts_msc + 90_000)):
            return False
        return True

    def reconcile_uncertain_orders(self) -> List[Dict[str, Any]]:
        outcomes: List[Dict[str, Any]] = []
        with self.ipc_lock:
            acc = self.mt5.account_info()
            if acc is None:
                return outcomes

            uncertain_list = self.state_store.list_uncertain_intents()
            for intent in uncertain_list:
                now_srv_msc = self._current_broker_time_msc(intent.broker_symbol)
                dt_from = datetime.datetime.fromtimestamp(
                    max(0.0, (intent.srv_ts_msc / 1000.0) - 60.0),
                    tz=datetime.timezone.utc,
                )
                dt_to = datetime.datetime.fromtimestamp(
                    (now_srv_msc / 1000.0) + 60.0,
                    tz=datetime.timezone.utc,
                )

                working_matched = False
                for wo in (self.mt5.orders_get(symbol=intent.broker_symbol) or []):
                    wo_dir = "BUY" if int(getattr(wo, "type", 0)) in (0, 2, 4) else "SELL"
                    wo_tm = int(
                        getattr(wo, "time_setup_msc", 0)
                        or (int(getattr(wo, "time_setup", 0)) * 1000)
                    )
                    if self._matches_intent(
                        intent,
                        ticket=int(getattr(wo, "ticket", 0)),
                        magic=int(getattr(wo, "magic", -1)),
                        symbol=str(getattr(wo, "symbol", "")),
                        direction=wo_dir,
                        volume=float(getattr(wo, "volume_initial", getattr(wo, "volume_current", 0.0))),
                        time_msc=wo_tm,
                        comment=str(getattr(wo, "comment", "")),
                    ):
                        working_matched = True
                        outcomes.append(
                            {
                                "intentId": intent.intent_id,
                                "clientOrderId": intent.client_order_id,
                                "resolution": "STILL_IN_FLIGHT_WORKING_ORDER",
                                "mt5Ticket": int(getattr(wo, "ticket", 0)),
                            }
                        )
                        break

                if working_matched:
                    continue

                matched_ticket: Optional[int] = None
                for pos in (self.mt5.positions_get(symbol=intent.broker_symbol) or []):
                    pos_dir = (
                        "BUY"
                        if int(getattr(pos, "type", POSITION_TYPE_BUY)) == POSITION_TYPE_BUY
                        else "SELL"
                    )
                    pos_tm = int(
                        getattr(pos, "time_msc", 0) or (int(getattr(pos, "time", 0)) * 1000)
                    )
                    if self._matches_intent(
                        intent,
                        ticket=int(getattr(pos, "ticket", 0)),
                        magic=int(getattr(pos, "magic", -1)),
                        symbol=str(getattr(pos, "symbol", "")),
                        direction=pos_dir,
                        volume=float(getattr(pos, "volume", 0.0)),
                        time_msc=pos_tm,
                        comment=str(getattr(pos, "comment", "")),
                    ):
                        matched_ticket = int(getattr(pos, "ticket", 0))
                        break

                if matched_ticket is None:
                    for deal in (self.mt5.history_deals_get(dt_from, dt_to) or []):
                        if int(getattr(deal, "entry", DEAL_ENTRY_IN)) != DEAL_ENTRY_IN:
                            continue
                        deal_dir = "BUY" if int(getattr(deal, "type", 0)) == 0 else "SELL"
                        deal_tm = int(
                            getattr(deal, "time_msc", 0)
                            or (int(getattr(deal, "time", 0)) * 1000)
                        )
                        cand_ticket = int(
                            getattr(deal, "position_id", 0)
                            or getattr(deal, "order", 0)
                            or getattr(deal, "ticket", 0)
                        )
                        if self._matches_intent(
                            intent,
                            ticket=cand_ticket,
                            magic=int(getattr(deal, "magic", -1)),
                            symbol=str(getattr(deal, "symbol", "")),
                            direction=deal_dir,
                            volume=float(getattr(deal, "volume", 0.0)),
                            time_msc=deal_tm,
                            comment=str(getattr(deal, "comment", "")),
                        ):
                            matched_ticket = cand_ticket
                            break

                if matched_ticket is not None:
                    self.state_store.update_intent_outcome(
                        intent.intent_id,
                        status="FILLED",
                        mt5_ticket=matched_ticket,
                        mt5_retcode=TRADE_RETCODE_DONE,
                        error_note="RECONCILED_EXECUTED_AT_BROKER",
                    )
                    self.state_store.enqueue_event(
                        event_type="UNCERTAIN_ORDER_RECONCILED_FILLED",
                        severity="INFO",
                        client_order_id=intent.client_order_id,
                        mt5_ticket=matched_ticket,
                        summary=f"Reconciled UNCERTAIN order on {intent.broker_symbol} -> FILLED (#{matched_ticket})",
                    )
                    outcomes.append(
                        {
                            "intentId": intent.intent_id,
                            "clientOrderId": intent.client_order_id,
                            "resolution": "FILLED",
                            "mt5Ticket": matched_ticket,
                        }
                    )
                    continue

                rejected_hist_ticket: Optional[int] = None
                for ho in (self.mt5.history_orders_get(dt_from, dt_to) or []):
                    ho_state = int(getattr(ho, "state", -1))
                    if ho_state not in TERMINAL_NON_EXEC_ORDER_STATES:
                        continue
                    ho_dir = "BUY" if int(getattr(ho, "type", 0)) in (0, 2, 4) else "SELL"
                    ho_tm = int(
                        getattr(ho, "time_setup_msc", 0)
                        or (int(getattr(ho, "time_setup", 0)) * 1000)
                    )
                    if self._matches_intent(
                        intent,
                        ticket=int(getattr(ho, "ticket", 0)),
                        magic=int(getattr(ho, "magic", -1)),
                        symbol=str(getattr(ho, "symbol", "")),
                        direction=ho_dir,
                        volume=float(getattr(ho, "volume_initial", 0.0)),
                        time_msc=ho_tm,
                        comment=str(getattr(ho, "comment", "")),
                    ):
                        rejected_hist_ticket = int(getattr(ho, "ticket", 0))
                        break

                if (
                    rejected_hist_ticket is not None
                    or (now_srv_msc - intent.srv_ts_msc) >= NOT_EXECUTED_CONFIRMATION_DELAY_MS
                ):
                    note = (
                        f"RECONCILED_HIST_ORDER_REJECTED:{rejected_hist_ticket}"
                        if rejected_hist_ticket is not None
                        else "CONFIRMED_NOT_EXECUTED_AFTER_45S_4_SURFACE_SCAN"
                    )
                    self.state_store.update_intent_outcome(
                        intent.intent_id,
                        status="REJECTED",
                        mt5_ticket=rejected_hist_ticket,
                        error_note=note,
                    )
                    self.state_store.enqueue_event(
                        event_type="UNCERTAIN_ORDER_RECONCILED_NOT_EXECUTED",
                        severity="WARN",
                        client_order_id=intent.client_order_id,
                        mt5_ticket=rejected_hist_ticket,
                        summary=f"Reconciled UNCERTAIN order on {intent.broker_symbol} -> NOT EXECUTED ({note})",
                    )
                    outcomes.append(
                        {
                            "intentId": intent.intent_id,
                            "clientOrderId": intent.client_order_id,
                            "resolution": "CONFIRMED_NOT_EXECUTED",
                            "mt5Ticket": rejected_hist_ticket,
                        }
                    )
                else:
                    outcomes.append(
                        {
                            "intentId": intent.intent_id,
                            "clientOrderId": intent.client_order_id,
                            "resolution": "AWAITING_45S_SETTLEMENT_WINDOW",
                            "mt5Ticket": None,
                        }
                    )

        return outcomes


def install_engine_safety_hooks(
    *,
    engine: Any,
    gateway: SafeMT5OrderGateway,
    state_store: AgentLocalStateStore,
) -> Dict[str, Callable[..., Any]]:
    """
    Attaches non-invasive runtime safety wrappers onto an existing `MT5TradingEngine` instance
    without modifying `mt5_engine.py` (`HIGH-T10-01` Remediated).
    """
    gateway.install_order_send_hook()

    # Wire live engine drawdown providers into SafeMT5OrderGateway -> IndependentRiskGuard (HIGH-T10-01)
    def _read_engine_dd_field(field_name: str) -> float:
        fn_summary = getattr(engine, "get_account_summary", None)
        if callable(fn_summary):
            try:
                summary = fn_summary() or {}
                return float(summary.get(field_name, 0.0) or 0.0)
            except Exception:
                return 0.0
        return float(getattr(engine, field_name, 0.0) or 0.0)

    gateway.set_drawdown_providers(
        daily_dd_pct_fn=lambda: _read_engine_dd_field("daily_dd_pct"),
        overall_dd_pct_fn=lambda: _read_engine_dd_field("overall_dd_pct"),
    )

    # Hydrate saved candle & cooldown locks across restarts (strictly tz-naive pd.Timestamp matching mt5_engine.py:752)
    saved_locks = state_store.load_all_candle_locks()
    hydrated_bar_strings: Dict[str, str] = {}
    for lock_key, meta in saved_locks.items():
        if meta["last_trade_epoch"] > 0:
            sym_part = lock_key.split("_")[0]
            engine.last_trade_time[sym_part] = max(
                float(engine.last_trade_time.get(sym_part, 0.0)),
                float(meta["last_trade_epoch"]),
            )
        if meta["bar_iso"]:
            norm_iso = normalize_to_tz_naive_bar_iso(meta["bar_iso"])
            hydrated_bar_strings[lock_key] = norm_iso
            try:
                engine.last_entry_candle_time[lock_key] = hydrate_tz_naive_pd_timestamp(norm_iso)
            except Exception:
                engine.last_entry_candle_time[lock_key] = norm_iso

    orig_execute_signal = engine.execute_signal

    def wrapped_execute_signal(sig: Any, lot_override: Optional[float] = None) -> bool:
        raw_sym = str(getattr(sig, "symbol", "")).strip().upper()
        canon_sym = normalize_canonical_symbol_for_lock(raw_sym)
        tf = str(getattr(sig, "entry_tf", "M15")).strip().upper()
        direction = str(getattr(sig, "direction", "BUY")).strip().upper()
        magic = int(getattr(engine.config, "magic_number", 0))
        lock_key = f"{canon_sym}_{tf}"

        sym_map = getattr(engine, "symbol_map", {}) or {}
        broker_sym = str(sym_map.get(raw_sym) or sym_map.get(canon_sym) or raw_sym)

        # Extract explicit bar timestamp if present, else deterministically floor broker server clock to TF bar open (HIGH-T10-03)
        sig_bar = (
            getattr(sig, "bar_time", None)
            or getattr(sig, "candle_time", None)
            or getattr(sig, "latest_bar_time", None)
        )
        if sig_bar is not None:
            bar_iso_str = normalize_to_tz_naive_bar_iso(sig_bar)
        else:
            broker_msc = gateway._current_broker_time_msc(broker_sym)
            bar_iso_str = compute_floored_broker_bar_iso(broker_msc, tf)

        # Prevent duplicate entry on an already-locked candle bar even across Agent restarts
        persisted_locks = state_store.load_all_candle_locks()
        raw_prior_bar = (
            persisted_locks.get(lock_key, {}).get("bar_iso")
            or hydrated_bar_strings.get(lock_key)
        )
        prior_bar_iso = (
            normalize_to_tz_naive_bar_iso(raw_prior_bar) if raw_prior_bar else None
        )
        if prior_bar_iso and prior_bar_iso == bar_iso_str:
            state_store.enqueue_event(
                event_type="CANDLE_LOCK_DUPLICATE_BLOCKED",
                severity="WARN",
                summary=f"Blocked duplicate entry on {lock_key} for already-traded bar {bar_iso_str}",
            )
            return False

        strategy_code = str(
            getattr(sig, "sub_method", None)
            or getattr(engine.config, "strategy_method", "TREND_PULLBACK_EMA")
        )
        asset_cat = classify_symbol_category(canon_sym)
        idem_key = f"sig:{canon_sym}:{tf}:{direction}:{magic}:{bar_iso_str}"

        gateway.begin_execute_signal_scope(
            idem_key,
            strategy_code=strategy_code,
            asset_category=asset_cat,
        )
        try:
            ok = bool(orig_execute_signal(sig, lot_override=lot_override))
            if ok:
                hydrated_bar_strings[lock_key] = bar_iso_str
                try:
                    engine.last_entry_candle_time[lock_key] = hydrate_tz_naive_pd_timestamp(
                        bar_iso_str
                    )
                except Exception:
                    engine.last_entry_candle_time[lock_key] = bar_iso_str
                state_store.save_candle_lock(
                    lock_key,
                    bar_iso=bar_iso_str,
                    last_trade_epoch=time.time(),
                )
            return ok
        finally:
            gateway.end_execute_signal_scope()

    engine.execute_signal = wrapped_execute_signal

    # Also wrap `engine.scan_and_trade` so post-`execute_signal` updates at mt5_engine.py:4308 sync to SQLite immediately (HIGH-T10-03)
    orig_scan_and_trade = getattr(engine, "scan_and_trade", None)
    if callable(orig_scan_and_trade):

        def wrapped_scan_and_trade(*args: Any, **kwargs: Any) -> Any:
            res = orig_scan_and_trade(*args, **kwargs)
            now_ep = time.time()
            for lk, bar_val in list((getattr(engine, "last_entry_candle_time", {}) or {}).items()):
                if bar_val is None:
                    continue
                norm_iso = normalize_to_tz_naive_bar_iso(bar_val)
                if hydrated_bar_strings.get(lk) != norm_iso:
                    hydrated_bar_strings[lk] = norm_iso
                    sym_p = lk.split("_")[0]
                    last_ep = float((getattr(engine, "last_trade_time", {}) or {}).get(sym_p, now_ep) or now_ep)
                    state_store.save_candle_lock(lk, bar_iso=norm_iso, last_trade_epoch=last_ep)
            return res

        engine.scan_and_trade = wrapped_scan_and_trade

    def safe_close_positions(
        reason: str = "",
        *,
        scope: str = "BOT_POSITIONS_ONLY",
        explicit_flatten_all_confirmed: bool = False,
        only_ticket: Optional[int] = None,
    ) -> Dict[str, Any]:
        if scope == "ALL_ACCOUNT_POSITIONS" and not explicit_flatten_all_confirmed:
            raise PermissionError(
                "ALL_ACCOUNT_POSITIONS requires explicit_flatten_all_confirmed=True."
            )

        bot_magic = int(getattr(engine.config, "magic_number", 0))
        closed_tickets: List[int] = []
        skipped_manual_tickets: List[int] = []
        failed_tickets: List[Dict[str, Any]] = []

        with gateway.ipc_lock:
            positions = list(gateway.mt5.positions_get() or [])
            for pos in positions:
                p_ticket = int(getattr(pos, "ticket", 0))
                p_magic = int(getattr(pos, "magic", -1))
                p_sym = str(getattr(pos, "symbol", ""))
                p_vol = float(getattr(pos, "volume", 0.0))
                p_type = int(getattr(pos, "type", POSITION_TYPE_BUY))

                if only_ticket is not None and p_ticket != int(only_ticket):
                    continue

                if scope != "ALL_ACCOUNT_POSITIONS" and p_magic != bot_magic:
                    skipped_manual_tickets.append(p_ticket)
                    continue

                tick = gateway.mt5.symbol_info_tick(p_sym)
                if tick is None:
                    failed_tickets.append({"ticket": p_ticket, "retcode": -1, "reason": "NO_TICK"})
                    continue

                close_type = ORDER_TYPE_SELL if p_type == POSITION_TYPE_BUY else ORDER_TYPE_BUY
                close_price = float(tick.bid if p_type == POSITION_TYPE_BUY else tick.ask)

                close_ok = False
                last_rc = -1
                for fm in (ORDER_FILLING_FOK, ORDER_FILLING_IOC, ORDER_FILLING_RETURN):
                    req = {
                        "action": TRADE_ACTION_DEAL,
                        "position": p_ticket,
                        "symbol": p_sym,
                        "volume": p_vol,
                        "type": close_type,
                        "price": close_price,
                        "deviation": 35,
                        "magic": p_magic,
                        "comment": f"AURA_CLOSE_{scope[:7]}",
                        "type_filling": fm,
                    }
                    res = gateway.intercepted_order_send(req)
                    last_rc = int(getattr(res, "retcode", -1)) if res is not None else -1
                    if last_rc == TRADE_RETCODE_DONE:
                        close_ok = True
                        closed_tickets.append(p_ticket)
                        break
                    if last_rc != TRADE_RETCODE_INVALID_FILL:
                        break

                if not close_ok:
                    failed_tickets.append({"ticket": p_ticket, "retcode": last_rc})
                    state_store.enqueue_event(
                        event_type="POSITION_CLOSE_FAILED",
                        severity="CRITICAL",
                        mt5_ticket=p_ticket,
                        mt5_retcode=last_rc,
                        summary=f"Failed to close position #{p_ticket} on {p_sym} (retcode={last_rc}, reason={reason})",
                    )

        return {
            "scope": scope,
            "reason": reason,
            "closedTickets": closed_tickets,
            "skippedManualTickets": skipped_manual_tickets,
            "failedTickets": failed_tickets,
        }

    engine.close_all_positions = safe_close_positions
    return {
        "safe_close_positions": safe_close_positions,
        "wrapped_execute_signal": wrapped_execute_signal,
    }
