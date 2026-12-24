from __future__ import annotations

from collections import deque
from dataclasses import dataclass
from datetime import datetime, timezone
import json
from typing import Any, Deque, Dict, List, Optional
import uuid

from ..security.dpapi_vault import sanitize_for_cloud_or_log


@dataclass(frozen=True)
class TelemetryLogEntry:
    timestamp_utc: str
    level: str
    event_name: str
    correlation_id: str
    account_id: Optional[str]
    client_order_id: Optional[str]
    data: Dict[str, Any]

    def to_json_line(self) -> str:
        return json.dumps(
            {
                "timestampUtc": self.timestamp_utc,
                "level": self.level,
                "event": self.event_name,
                "correlationId": self.correlation_id,
                "accountId": self.account_id,
                "clientOrderId": self.client_order_id,
                "data": self.data,
            },
            ensure_ascii=False,
            separators=(",", ":"),
        )


class TelemetryCollector:
    """
    Redacted structured JSON logger and latency/clock-drift metrics collector.
    Guarantees zero secret leakage via mandatory `sanitize_for_cloud_or_log()`.
    """

    def __init__(self, max_buffered_logs: int = 500):
        self._logs: Deque[TelemetryLogEntry] = deque(maxlen=max_buffered_logs)
        self._order_latencies_ms: Deque[float] = deque(maxlen=250)
        self._feed_lags_ms: Deque[float] = deque(maxlen=250)
        self._clock_drift_ms: int = 0

    def log_event(
        self,
        *,
        level: str,
        event_name: str,
        account_id: Optional[str] = None,
        client_order_id: Optional[str] = None,
        correlation_id: Optional[str] = None,
        data: Optional[Dict[str, Any]] = None,
    ) -> TelemetryLogEntry:
        entry = TelemetryLogEntry(
            timestamp_utc=datetime.now(timezone.utc).isoformat(),
            level=level.upper(),
            event_name=event_name,
            correlation_id=correlation_id or str(uuid.uuid4()),
            account_id=account_id,
            client_order_id=client_order_id,
            data=sanitize_for_cloud_or_log(data or {}),
        )
        self._logs.append(entry)
        return entry

    def record_order_latency_ms(self, latency_ms: float) -> None:
        self._order_latencies_ms.append(max(0.0, float(latency_ms)))

    def record_feed_lag_ms(self, lag_ms: float) -> None:
        self._feed_lags_ms.append(max(0.0, float(lag_ms)))

    def record_clock_drift_ms(self, drift_ms: int) -> None:
        self._clock_drift_ms = int(drift_ms)

    def get_recent_json_lines(self, limit: int = 50) -> List[str]:
        items = list(self._logs)[-limit:]
        return [item.to_json_line() for item in items]

    def snapshot_metrics(self) -> Dict[str, Any]:
        lat_list = list(self._order_latencies_ms)
        lag_list = list(self._feed_lags_ms)
        avg_lat = (sum(lat_list) / len(lat_list)) if lat_list else 0.0
        max_lat = max(lat_list) if lat_list else 0.0
        avg_lag = (sum(lag_list) / len(lag_list)) if lag_list else 0.0
        return {
            "orderLatencyAvgMs": round(avg_lat, 3),
            "orderLatencyMaxMs": round(max_lat, 3),
            "feedLagAvgMs": round(avg_lag, 3),
            "clockDriftMs": self._clock_drift_ms,
            "bufferedLogCount": len(self._logs),
        }
