from dataclasses import dataclass
import hashlib
import json
import os
import sqlite3
import threading
import time
import uuid
from typing import Any, Dict, List, Optional


@dataclass
class OrderIntentRecord:
    intent_id: str
    client_order_id: str
    idempotency_key: str
    broker_symbol: str
    direction: str
    volume: float
    magic_number: int
    srv_ts_msc: int
    known_prior_tickets: List[int]
    status: str  # PENDING_SEND | DISPATCHING | FILLED | REJECTED | UNCERTAIN
    mt5_ticket: Optional[int]
    mt5_retcode: Optional[int]
    error_note: Optional[str]


def make_client_order_id(idempotency_key: str) -> str:
    """
    Produces a deterministic <= 23-char MT5-comment-safe tag (`AURA_<18 hex chars>`).
    MT5 order comments allow up to 31 characters; 23 chars survives standard broker bridges.
    """
    digest = hashlib.sha256(idempotency_key.encode("utf-8")).hexdigest()[:18]
    return f"AURA_{digest}"


class AgentLocalStateStore:
    """
    Durable SQLite WAL state journal (`agent_state.db`) ensuring:
    1. Pre-trade `OrderIntentRecord` is persisted to disk BEFORE `mt5.order_send()` executes.
    2. Ambiguous/timed-out orders remain `UNCERTAIN` across crashes/restarts until 4-surface MT5 reconciliation completes.
    3. `candle_locks` (`last_entry_candle_time`, `last_trade_time`) survive Agent/Windows restarts.
    4. `event_outbox` buffers execution & safety alerts with UUID deduplication when cloud is temporarily unreachable.
    """

    def __init__(self, db_path: str):
        self.db_path = os.path.abspath(db_path)
        os.makedirs(os.path.dirname(self.db_path), exist_ok=True)
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(self.db_path, check_same_thread=False, timeout=15.0)
        self._conn.row_factory = sqlite3.Row
        self._init_schema()

    def _init_schema(self) -> None:
        with self._lock:
            cur = self._conn.cursor()
            cur.execute("PRAGMA journal_mode=WAL;")
            cur.execute("PRAGMA synchronous=FULL;")
            cur.execute("PRAGMA foreign_keys=ON;")
            cur.executescript(
                """
                CREATE TABLE IF NOT EXISTS order_intents (
                    intent_id TEXT PRIMARY KEY,
                    client_order_id TEXT NOT NULL UNIQUE,
                    idempotency_key TEXT NOT NULL UNIQUE,
                    broker_symbol TEXT NOT NULL,
                    direction TEXT NOT NULL,
                    volume REAL NOT NULL,
                    magic_number INTEGER NOT NULL,
                    srv_ts_msc INTEGER NOT NULL,
                    known_prior_tickets_json TEXT NOT NULL DEFAULT '[]',
                    status TEXT NOT NULL CHECK (status IN ('PENDING_SEND','DISPATCHING','FILLED','REJECTED','UNCERTAIN')),
                    mt5_ticket INTEGER,
                    mt5_retcode INTEGER,
                    error_note TEXT,
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL
                );

                CREATE INDEX IF NOT EXISTS idx_order_intents_status_sym
                    ON order_intents(status, broker_symbol);

                CREATE TABLE IF NOT EXISTS local_jobs (
                    job_id TEXT PRIMARY KEY,
                    job_type TEXT NOT NULL,
                    mt5_account_id TEXT NOT NULL,
                    status TEXT NOT NULL,
                    payload_json TEXT NOT NULL DEFAULT '{}',
                    result_json TEXT,
                    updated_at REAL NOT NULL
                );

                CREATE TABLE IF NOT EXISTS candle_locks (
                    lock_key TEXT PRIMARY KEY,
                    bar_iso TEXT,
                    last_trade_epoch REAL NOT NULL DEFAULT 0,
                    updated_at REAL NOT NULL
                );

                CREATE TABLE IF NOT EXISTS event_outbox (
                    event_uuid TEXT PRIMARY KEY,
                    event_type TEXT NOT NULL,
                    severity TEXT NOT NULL,
                    client_order_id TEXT,
                    mt5_ticket INTEGER,
                    mt5_retcode INTEGER,
                    summary TEXT NOT NULL,
                    payload_json TEXT NOT NULL DEFAULT '{}',
                    occurred_at_iso TEXT NOT NULL,
                    flushed_at REAL
                );
                """
            )
            self._conn.commit()

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    def get_intent_by_idempotency_key(self, idempotency_key: str) -> Optional[OrderIntentRecord]:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM order_intents WHERE idempotency_key = ?",
                (idempotency_key,),
            ).fetchone()
            return self._row_to_intent(row) if row else None

    def has_uncertain_or_dispatching_intent(self, broker_symbol: Optional[str] = None) -> bool:
        with self._lock:
            if broker_symbol:
                row = self._conn.execute(
                    "SELECT 1 FROM order_intents WHERE broker_symbol = ? AND status IN ('UNCERTAIN', 'DISPATCHING') LIMIT 1",
                    (broker_symbol,),
                ).fetchone()
            else:
                row = self._conn.execute(
                    "SELECT 1 FROM order_intents WHERE status IN ('UNCERTAIN', 'DISPATCHING') LIMIT 1"
                ).fetchone()
            return row is not None

    def create_pre_send_intent(
        self,
        *,
        idempotency_key: str,
        broker_symbol: str,
        direction: str,
        volume: float,
        magic_number: int,
        srv_ts_msc: int,
        known_prior_tickets: List[int],
    ) -> OrderIntentRecord:
        now = time.time()
        intent_id = str(uuid.uuid4())
        client_order_id = make_client_order_id(idempotency_key)
        tickets_json = json.dumps([int(t) for t in known_prior_tickets])

        with self._lock:
            self._conn.execute(
                """
                INSERT INTO order_intents (
                    intent_id, client_order_id, idempotency_key, broker_symbol,
                    direction, volume, magic_number, srv_ts_msc,
                    known_prior_tickets_json, status, created_at, updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'DISPATCHING', ?, ?)
                """,
                (
                    intent_id,
                    client_order_id,
                    idempotency_key,
                    broker_symbol,
                    direction.upper(),
                    float(volume),
                    int(magic_number),
                    int(srv_ts_msc),
                    tickets_json,
                    now,
                    now,
                ),
            )
            self._conn.commit()

        return OrderIntentRecord(
            intent_id=intent_id,
            client_order_id=client_order_id,
            idempotency_key=idempotency_key,
            broker_symbol=broker_symbol,
            direction=direction.upper(),
            volume=float(volume),
            magic_number=int(magic_number),
            srv_ts_msc=int(srv_ts_msc),
            known_prior_tickets=[int(t) for t in known_prior_tickets],
            status="DISPATCHING",
            mt5_ticket=None,
            mt5_retcode=None,
            error_note=None,
        )

    def update_intent_outcome(
        self,
        intent_id: str,
        *,
        status: str,
        mt5_ticket: Optional[int] = None,
        mt5_retcode: Optional[int] = None,
        error_note: Optional[str] = None,
        volume: Optional[float] = None,
    ) -> None:
        now = time.time()
        with self._lock:
            if volume is not None:
                self._conn.execute(
                    """
                    UPDATE order_intents
                       SET status = ?, mt5_ticket = ?, mt5_retcode = ?, error_note = ?, volume = ?, updated_at = ?
                     WHERE intent_id = ?
                    """,
                    (status, mt5_ticket, mt5_retcode, error_note, float(volume), now, intent_id),
                )
            else:
                self._conn.execute(
                    """
                    UPDATE order_intents
                       SET status = ?, mt5_ticket = ?, mt5_retcode = ?, error_note = ?, updated_at = ?
                     WHERE intent_id = ?
                    """,
                    (status, mt5_ticket, mt5_retcode, error_note, now, intent_id),
                )
            self._conn.commit()

    def list_uncertain_intents(self) -> List[OrderIntentRecord]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM order_intents WHERE status IN ('UNCERTAIN', 'DISPATCHING') ORDER BY created_at ASC"
            ).fetchall()
            return [self._row_to_intent(r) for r in rows]

    def save_candle_lock(
        self,
        lock_key: str,
        bar_iso: Optional[str],
        last_trade_epoch: float,
    ) -> None:
        now = time.time()
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO candle_locks (lock_key, bar_iso, last_trade_epoch, updated_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(lock_key) DO UPDATE SET
                    bar_iso = COALESCE(excluded.bar_iso, candle_locks.bar_iso),
                    last_trade_epoch = MAX(candle_locks.last_trade_epoch, excluded.last_trade_epoch),
                    updated_at = excluded.updated_at
                """,
                (lock_key, bar_iso, float(last_trade_epoch), now),
            )
            self._conn.commit()

    def load_all_candle_locks(self) -> Dict[str, Dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute("SELECT * FROM candle_locks").fetchall()
            return {
                str(r["lock_key"]): {
                    "bar_iso": r["bar_iso"],
                    "last_trade_epoch": float(r["last_trade_epoch"]),
                }
                for r in rows
            }

    def persist_local_job(
        self,
        job_id: str,
        job_type: str,
        mt5_account_id: str,
        status: str,
        payload: Dict[str, Any],
        result: Optional[Dict[str, Any]] = None,
    ) -> None:
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO local_jobs (job_id, job_type, mt5_account_id, status, payload_json, result_json, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(job_id) DO UPDATE SET
                    status = excluded.status,
                    result_json = COALESCE(excluded.result_json, local_jobs.result_json),
                    updated_at = excluded.updated_at
                """,
                (
                    job_id,
                    job_type,
                    mt5_account_id,
                    status,
                    json.dumps(payload),
                    json.dumps(result) if result is not None else None,
                    time.time(),
                ),
            )
            self._conn.commit()

    def enqueue_event(
        self,
        *,
        event_type: str,
        severity: str,
        summary: str,
        client_order_id: Optional[str] = None,
        mt5_ticket: Optional[int] = None,
        mt5_retcode: Optional[int] = None,
        payload: Optional[Dict[str, Any]] = None,
    ) -> str:
        ev_uuid = str(uuid.uuid4())
        iso_now = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO event_outbox (
                    event_uuid, event_type, severity, client_order_id,
                    mt5_ticket, mt5_retcode, summary, payload_json, occurred_at_iso
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    ev_uuid,
                    event_type,
                    severity,
                    client_order_id,
                    mt5_ticket,
                    mt5_retcode,
                    summary[:255],
                    json.dumps(payload or {}),
                    iso_now,
                ),
            )
            self._conn.commit()
        return ev_uuid

    def list_unflushed_events(self, limit: int = 50) -> List[Dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM event_outbox WHERE flushed_at IS NULL ORDER BY rowid ASC LIMIT ?",
                (limit,),
            ).fetchall()
            out: List[Dict[str, Any]] = []
            for r in rows:
                item: Dict[str, Any] = {
                    "eventUuid": r["event_uuid"],
                    "eventType": r["event_type"],
                    "severity": r["severity"],
                    "summary": r["summary"],
                    "payload": json.loads(r["payload_json"] or "{}"),
                    "occurredAt": r["occurred_at_iso"],
                }
                if r["client_order_id"]:
                    item["clientOrderId"] = r["client_order_id"]
                if r["mt5_ticket"] is not None:
                    item["mt5Ticket"] = int(r["mt5_ticket"])
                if r["mt5_retcode"] is not None:
                    item["mt5Retcode"] = int(r["mt5_retcode"])
                out.append(item)
            return out

    def mark_events_flushed(self, event_uuids: List[str]) -> None:
        if not event_uuids:
            return
        now = time.time()
        with self._lock:
            placeholders = ",".join("?" for _ in event_uuids)
            self._conn.execute(
                f"UPDATE event_outbox SET flushed_at = ? WHERE event_uuid IN ({placeholders})",
                [now, *event_uuids],
            )
            self._conn.commit()

    @staticmethod
    def _row_to_intent(row: sqlite3.Row) -> OrderIntentRecord:
        return OrderIntentRecord(
            intent_id=str(row["intent_id"]),
            client_order_id=str(row["client_order_id"]),
            idempotency_key=str(row["idempotency_key"]),
            broker_symbol=str(row["broker_symbol"]),
            direction=str(row["direction"]),
            volume=float(row["volume"]),
            magic_number=int(row["magic_number"]),
            srv_ts_msc=int(row["srv_ts_msc"]),
            known_prior_tickets=[int(x) for x in json.loads(row["known_prior_tickets_json"] or "[]")],
            status=str(row["status"]),
            mt5_ticket=int(row["mt5_ticket"]) if row["mt5_ticket"] is not None else None,
            mt5_retcode=int(row["mt5_retcode"]) if row["mt5_retcode"] is not None else None,
            error_note=str(row["error_note"]) if row["error_note"] is not None else None,
        )
