from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime, time, timezone
from decimal import Decimal
from enum import Enum
from typing import Dict, FrozenSet, Optional, Sequence, Tuple
from zoneinfo import ZoneInfo

from .models import VersionedInstrumentSpec, ensure_utc


class SessionPhase(str, Enum):
    OPEN = "OPEN"
    MAINTENANCE_BREAK = "MAINTENANCE_BREAK"
    INTRADAY_PAUSE = "INTRADAY_PAUSE"
    CLOSED_DAILY = "CLOSED_DAILY"
    WEEKEND_CLOSED = "WEEKEND_CLOSED"
    HOLIDAY_CLOSED = "HOLIDAY_CLOSED"


@dataclass(frozen=True)
class SessionWindowLocal:
    """
    Represents an intraday local-exchange trading or break window on specific Python weekdays
    (Monday=0 .. Sunday=6). Start is inclusive; end is exclusive.
    """

    weekdays: FrozenSet[int]
    start_local: time
    end_local: time
    phase: SessionPhase = SessionPhase.OPEN


@dataclass(frozen=True)
class ExchangeSessionRule:
    exchange_code: str
    timezone_name: str
    windows: Tuple[SessionWindowLocal, ...]
    holidays: FrozenSet[date] = field(default_factory=frozenset)


@dataclass(frozen=True)
class SessionCalendarConfig:
    config_version: int
    rules_by_exchange: Dict[str, ExchangeSessionRule]


def build_mxv_session_calendar_v1(
    extra_holidays_by_exchange: Optional[Dict[str, Sequence[date]]] = None,
) -> SessionCalendar:
    """
    Canonical versioned session rules supporting US/DST shifts via IANA `America/Chicago`:
    - ACM (`SI5CO` Silver Nano): Electronic session Sunday 17:00 CT -> Friday 16:00 CT
      with daily maintenance break 16:00–17:00 CT Mon–Thu.
    - COMEX (`SIL` Silver Micro): CME Globex Sunday 17:00 CT -> Friday 16:00 CT
      with daily maintenance break 16:00–17:00 CT Mon–Thu.
    - CBOT (`XC`, `XB` Mini Grains): Overnight Sunday–Thursday 19:00–24:00 CT &
      Monday–Friday 00:00–07:45 CT, intraday pause 07:45–08:30 CT, day session 08:30–13:20 CT.
    """
    default_us_holidays = {
        date(2026, 1, 1),
        date(2026, 12, 25),
        date(2027, 1, 1),
        date(2027, 12, 24),
    }
    extra = extra_holidays_by_exchange or {}

    def _holidays(exch: str) -> FrozenSet[date]:
        merged = set(default_us_holidays)
        merged.update(extra.get(exch, ()))
        return frozenset(merged)

    # Globex / ACM continuous 23-hour cycle in America/Chicago (DST-aware):
    # - Sun (6): 17:00 -> 24:00 OPEN
    # - Mon..Thu (0..3): 00:00 -> 16:00 OPEN, 16:00 -> 17:00 MAINTENANCE_BREAK, 17:00 -> 24:00 OPEN
    # - Fri (4): 00:00 -> 16:00 OPEN (16:00+ WEEKEND_CLOSED)
    globex_windows = (
        SessionWindowLocal(frozenset({6}), time(17, 0), time(23, 59, 59, 999999), SessionPhase.OPEN),
        SessionWindowLocal(frozenset({0, 1, 2, 3, 4}), time(0, 0), time(16, 0), SessionPhase.OPEN),
        SessionWindowLocal(
            frozenset({0, 1, 2, 3}),
            time(16, 0),
            time(17, 0),
            SessionPhase.MAINTENANCE_BREAK,
        ),
        SessionWindowLocal(
            frozenset({0, 1, 2, 3}),
            time(17, 0),
            time(23, 59, 59, 999999),
            SessionPhase.OPEN,
        ),
    )

    # CBOT Mini Agriculture schedule in America/Chicago (DST-aware):
    # - Sun..Thu (6, 0, 1, 2, 3): 19:00 -> 24:00 OPEN
    # - Mon..Fri (0..4): 00:00 -> 07:45 OPEN, 07:45 -> 08:30 INTRADAY_PAUSE, 08:30 -> 13:20 OPEN
    cbot_windows = (
        SessionWindowLocal(
            frozenset({6, 0, 1, 2, 3}),
            time(19, 0),
            time(23, 59, 59, 999999),
            SessionPhase.OPEN,
        ),
        SessionWindowLocal(frozenset({0, 1, 2, 3, 4}), time(0, 0), time(7, 45), SessionPhase.OPEN),
        SessionWindowLocal(
            frozenset({0, 1, 2, 3, 4}),
            time(7, 45),
            time(8, 30),
            SessionPhase.INTRADAY_PAUSE,
        ),
        SessionWindowLocal(frozenset({0, 1, 2, 3, 4}), time(8, 30), time(13, 20), SessionPhase.OPEN),
    )

    cfg = SessionCalendarConfig(
        config_version=1,
        rules_by_exchange={
            "ACM": ExchangeSessionRule(
                exchange_code="ACM",
                timezone_name="America/Chicago",
                windows=globex_windows,
                holidays=_holidays("ACM"),
            ),
            "COMEX": ExchangeSessionRule(
                exchange_code="COMEX",
                timezone_name="America/Chicago",
                windows=globex_windows,
                holidays=_holidays("COMEX"),
            ),
            "CBOT": ExchangeSessionRule(
                exchange_code="CBOT",
                timezone_name="America/Chicago",
                windows=cbot_windows,
                holidays=_holidays("CBOT"),
            ),
        },
    )
    return SessionCalendar(cfg)


class SessionCalendar:
    def __init__(self, config: SessionCalendarConfig):
        self.config = config
        self._tz_cache: Dict[str, ZoneInfo] = {
            exch: ZoneInfo(rule.timezone_name)
            for exch, rule in config.rules_by_exchange.items()
        }

    def get_session_phase(
        self,
        exchange_or_spec: str | VersionedInstrumentSpec,
        ts_utc: datetime,
    ) -> SessionPhase:
        utc_dt = ensure_utc(ts_utc, "ts_utc")
        exchange_code = (
            exchange_or_spec.exchange_code
            if isinstance(exchange_or_spec, VersionedInstrumentSpec)
            else str(exchange_or_spec).upper()
        )
        rule = self.config.rules_by_exchange.get(exchange_code)
        if rule is None:
            raise KeyError(f"Unknown exchange_code in SessionCalendar: {exchange_code}")

        tz = self._tz_cache[exchange_code]
        local_dt = utc_dt.astimezone(tz)
        local_date = local_dt.date()
        if local_date in rule.holidays:
            return SessionPhase.HOLIDAY_CLOSED

        wd = local_dt.weekday()
        t_local = local_dt.timetz().replace(tzinfo=None)

        for win in rule.windows:
            if wd in win.weekdays and win.start_local <= t_local < win.end_local:
                return win.phase

        if wd == 5 or (wd == 4 and t_local >= time(16, 0)) or (wd == 6 and t_local < time(17, 0)):
            return SessionPhase.WEEKEND_CLOSED
        return SessionPhase.CLOSED_DAILY

    def is_session_open(
        self,
        exchange_or_spec: str | VersionedInstrumentSpec,
        ts_utc: datetime,
    ) -> bool:
        return self.get_session_phase(exchange_or_spec, ts_utc) == SessionPhase.OPEN


_DEFAULT_CALENDAR: Optional[SessionCalendar] = None


def _get_default_calendar() -> SessionCalendar:
    global _DEFAULT_CALENDAR
    if _DEFAULT_CALENDAR is None:
        _DEFAULT_CALENDAR = build_mxv_session_calendar_v1()
    return _DEFAULT_CALENDAR


def is_session_open(
    ts_utc: datetime,
    exchange_or_spec: str | VersionedInstrumentSpec = "COMEX",
    calendar: Optional[SessionCalendar] = None,
) -> bool:
    cal = calendar or _get_default_calendar()
    return cal.is_session_open(exchange_or_spec, ts_utc)


def hours_until_mandatory_close(
    spec: VersionedInstrumentSpec,
    ts_utc: datetime,
) -> Optional[Decimal]:
    """
    Returns exact Decimal hours remaining until `spec.mandatory_close_at_utc` (Pre-FND / expiry cutoff).
    Returns None if the contract has no mandatory_close_at_utc configured.
    """
    utc_dt = ensure_utc(ts_utc, "ts_utc")
    if spec.mandatory_close_at_utc is None:
        return None
    delta_seconds = Decimal(str((spec.mandatory_close_at_utc - utc_dt).total_seconds()))
    return delta_seconds / Decimal("3600")


def select_active_front_month(
    contracts: Sequence[VersionedInstrumentSpec],
    as_of_utc: datetime,
    rollover_buffer_hours: int | Decimal = 48,
) -> Optional[VersionedInstrumentSpec]:
    """
    Selects the earliest non-expired contract whose mandatory close / Pre-FND cutoff
    is strictly greater than `rollover_buffer_hours` from `as_of_utc`.
    """
    utc_dt = ensure_utc(as_of_utc, "as_of_utc")
    buffer_hrs = Decimal(str(rollover_buffer_hours))
    eligible: list[Tuple[datetime, VersionedInstrumentSpec]] = []

    for spec in contracts:
        if spec.last_trading_date is not None and utc_dt.date() > spec.last_trading_date:
            continue
        rem_hours = hours_until_mandatory_close(spec, utc_dt)
        if rem_hours is not None and rem_hours <= buffer_hrs:
            continue
        if spec.mandatory_close_at_utc is not None:
            sort_dt = spec.mandatory_close_at_utc
        elif spec.last_trading_date is not None:
            sort_dt = datetime.combine(spec.last_trading_date, time(23, 59, 59), tzinfo=timezone.utc)
        else:
            sort_dt = datetime(9999, 12, 31, 23, 59, 59, tzinfo=timezone.utc)
        eligible.append((sort_dt, spec))

    if not eligible:
        return None

    eligible.sort(key=lambda item: (item[0], item[1].contract_month_code))
    return eligible[0][1]
