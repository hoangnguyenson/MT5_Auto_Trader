from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal
import hashlib
import json
import os
import sqlite3
import threading
from typing import Any, Dict, List, Optional
import uuid

from commodity_quant.market_data.models import ensure_decimal, ensure_utc, parse_iso_utc

from ..connectors.base.normalized_models import (
    BrokerFillRecord,
    BrokerPositionSnapshot,
    OrderLifecycleState,
)
from ..security.dpapi_vault import sanitize_for_cloud_or_log

ALL_ORDER_STATES = tuple(s.value for s in OrderLifecycleState)


def make_commodity_cl_order_id(account_id: str, idempotency_key: str) -> str:
    """
    Produces a deterministic <= 64-byte CQG/MXV-safe client order identifier (`CMDTY_<24 hex>` = 30 bytes).
    """
    digest = hashlib.sha256(f"{account_id}:{idempotency_key}".encode("utf-8")).hexdigest()[:24]
    return f"CMDTY_{digest}"


@dataclass(frozen=True)
class LocalOrderJournalRecord:
    order_local_id: str
    account_id: str
    instrument_id: str
    cl_order_id: str
    external_order_id: Optional[str]
    idempotency_key: str
    side: str
    order_type: str
    qty_lots: int
    filled_qty_lots: int
    remaining_qty_lots: int
    limit_price: Optional[Decimal]
    stop_price: Optional[Decimal]
    avg_fill_price: Optional[Decimal]
    status: str
    reconciliation_required: bool
    reject_reason: Optional[str]
    downshifted_from_instrument: Optional[str]
    state_history: Tuple[str, ...]
    created_at_utc: datetime
    updated_at_utc: datetime


from typing import Tuple  # noqa: E402


class CommodityLocalJournal:
    """
    Durable SQLite WAL State Journal (`PRAGMA journal_mode=WAL; PRAGMA synchronous=FULL;`)
    guaranteeing crash-safe pre-trade order persistence, idempotency deduplication,
    `UNKNOWN` timeout latching, and redacted offline `event_outbox` buffering.
    """

    def __init__(self, db_path: str):
        self.db_path = os.path.abspath(db_path)
        os.makedirs(os.path.dirname(self.db_path), exist_ok=True)
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(self.db_path, check_same_thread=False, timeout=15.0)
        self._conn.row_factory = sqlite3.Row
        self._init_schema()

    def _init_schema(self) -> None:
        states_sql = ",".join(f"'{s}'" for s in ALL_ORDER_STATES)
        with self._lock:
            cur = self._conn.cursor()
            cur.execute("PRAGMA journal_mode=WAL;")
            cur.execute("PRAGMA synchronous=FULL;")
            cur.execute("PRAGMA foreign_keys=ON;")
            cur.executescript(
                f"""
                CREATE TABLE IF NOT EXISTS commodity_orders_local (
                    order_local_id TEXT PRIMARY KEY,
                    account_id TEXT NOT NULL,
                    instrument_id TEXT NOT NULL,
                    cl_order_id TEXT NOT NULL UNIQUE,
                    external_order_id TEXT,
                    idempotency_key TEXT NOT NULL,
                    side TEXT NOT NULL,
                    order_type TEXT NOT NULL,
                    qty_lots INTEGER NOT NULL,
                    filled_qty_lots INTEGER NOT NULL DEFAULT 0,
                    remaining_qty_lots INTEGER NOT NULL,
                    limit_price_dec TEXT,
                    stop_price_dec TEXT,
                    avg_fill_price_dec TEXT,
                    status TEXT NOT NULL CHECK (status IN ({states_sql})),
                    reconciliation_required INTEGER NOT NULL DEFAULT 0,
                    reject_reason TEXT,
                    downshifted_from_instrument TEXT,
                    state_history_json TEXT NOT NULL DEFAULT '[]',
                    created_at_utc TEXT NOT NULL,
                    updated_at_utc TEXT NOT NULL
                );

                CREATE INDEX IF NOT EXISTS idx_cmdty_orders_acct_inst_status
                    ON commodity_orders_local(account_id, instrument_id, status);

                CREATE TABLE IF NOT EXISTS idempotency_keys_local (
                    account_id TEXT NOT NULL,
                    idempotency_key TEXT NOT NULL,
                    cl_order_id TEXT NOT NULL,
                    order_local_id TEXT NOT NULL,
                    created_at_utc TEXT NOT NULL,
                    PRIMARY KEY (account_id, idempotency_key),
                    UNIQUE (account_id, idempotency_key),
                    FOREIGN KEY (order_local_id) REFERENCES commodity_orders_local(order_local_id)
                );

                CREATE TABLE IF NOT EXISTS commodity_fills_local (
                    fill_id TEXT PRIMARY KEY,
                    cl_order_id TEXT NOT NULL,
                    external_order_id TEXT NOT NULL,
                    account_id TEXT NOT NULL,
                    instrument_id TEXT NOT NULL,
                    side TEXT NOT NULL,
                    fill_qty_lots INTEGER NOT NULL,
                    fill_price_dec TEXT NOT NULL,
                    fee_vnd_dec TEXT NOT NULL,
                    is_busted INTEGER NOT NULL DEFAULT 0,
                    filled_at_utc TEXT NOT NULL
                );

                CREATE INDEX IF NOT EXISTS idx_cmdty_fills_cl_ord
                    ON commodity_fills_local(cl_order_id);

                CREATE TABLE IF NOT EXISTS commodity_positions_local (
                    position_key TEXT PRIMARY KEY,
                    account_id TEXT NOT NULL,
                    instrument_id TEXT NOT NULL,
                    net_qty_lots INTEGER NOT NULL,
                    side TEXT NOT NULL,
                    avg_entry_price_dec TEXT NOT NULL,
                    mark_price_dec TEXT NOT NULL,
                    unrealized_pnl_vnd_dec TEXT NOT NULL,
                    initial_margin_used_vnd_dec TEXT NOT NULL,
                    maintenance_margin_used_vnd_dec TEXT NOT NULL,
                    updated_at_utc TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS event_outbox (
                    event_uuid TEXT PRIMARY KEY,
                    account_id TEXT,
                    event_type TEXT NOT NULL,
                    severity TEXT NOT NULL,
                    cl_order_id TEXT,
                    correlation_id TEXT,
                    summary TEXT NOT NULL,
                    payload_json TEXT NOT NULL DEFAULT '{{}}',
                    occurred_at_utc TEXT NOT NULL,
                    flushed_at_utc TEXT
                );

                CREATE TABLE IF NOT EXISTS local_control_jobs (
                    job_id TEXT PRIMARY KEY,
                    account_id TEXT NOT NULL,
                    job_type TEXT NOT NULL,
                    status TEXT NOT NULL,
                    payload_json TEXT NOT NULL DEFAULT '{{}}',
                    result_json TEXT,
                    updated_at_utc TEXT NOT NULL
                );
                """
            )
            self._conn.commit()

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    def get_wal_mode(self) -> str:
        with self._lock:
            row = self._conn.execute("PRAGMA journal_mode;").fetchone()
            return str(row[0]).lower() if row else ""

    def get_order_by_idempotency_key(
        self, account_id: str, idempotency_key: str
    ) -> Optional[LocalOrderJournalRecord]:
        with self._lock:
            row = self._conn.execute(
                """
                SELECT o.*
                  FROM idempotency_keys_local ik
                  JOIN commodity_orders_local o ON o.order_local_id = ik.order_local_id
                 WHERE ik.account_id = ? AND ik.idempotency_key = ?
                """,
                (account_id, idempotency_key),
            ).fetchone()
            return self._row_to_order(row) if row else None

    def get_order_by_cl_order_id(self, cl_order_id: str) -> Optional[LocalOrderJournalRecord]:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM commodity_orders_local WHERE cl_order_id = ?",
                (cl_order_id,),
            ).fetchone()
            return self._row_to_order(row) if row else None

    def has_unknown_or_inflight_order(
        self, account_id: str, instrument_id: Optional[str] = None
    ) -> bool:
        with self._lock:
            if instrument_id:
                row = self._conn.execute(
                    """
                    SELECT 1 FROM commodity_orders_local
                     WHERE account_id = ?
                       AND instrument_id = ?
                       AND (status IN ('UNKNOWN', 'SUBMITTING') OR reconciliation_required = 1)
                     LIMIT 1
                    """,
                    (account_id, instrument_id),
                ).fetchone()
            else:
                row = self._conn.execute(
                    """
                    SELECT 1 FROM commodity_orders_local
                     WHERE account_id = ?
                       AND (status IN ('UNKNOWN', 'SUBMITTING') OR reconciliation_required = 1)
                     LIMIT 1
                    """,
                    (account_id,),
                ).fetchone()
            return row is not None

    def list_orders_requiring_reconciliation(
        self, account_id: Optional[str] = None
    ) -> List[LocalOrderJournalRecord]:
        with self._lock:
            if account_id:
                rows = self._conn.execute(
                    """
                    SELECT * FROM commodity_orders_local
                     WHERE account_id = ?
                       AND (status IN ('UNKNOWN', 'SUBMITTING', 'CANCEL_PENDING') OR reconciliation_required = 1)
                     ORDER BY created_at_utc ASC
                    """,
                    (account_id,),
                ).fetchall()
            else:
                rows = self._conn.execute(
                    """
                    SELECT * FROM commodity_orders_local
                     WHERE status IN ('UNKNOWN', 'SUBMITTING', 'CANCEL_PENDING') OR reconciliation_required = 1
                     ORDER BY created_at_utc ASC
                    """
                ).fetchall()
            return [self._row_to_order(r) for r in rows]

    def list_working_orders(self, account_id: str) -> List[LocalOrderJournalRecord]:
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT * FROM commodity_orders_local
                 WHERE account_id = ?
                   AND status IN ('ACKNOWLEDGED', 'PARTIALLY_FILLED', 'CANCEL_PENDING', 'SUBMITTING')
                 ORDER BY created_at_utc ASC
                """,
                (account_id,),
            ).fetchall()
            return [self._row_to_order(r) for r in rows]

    def create_order_record(
        self,
        *,
        account_id: str,
        instrument_id: str,
        cl_order_id: str,
        idempotency_key: str,
        side: str,
        order_type: str,
        qty_lots: int,
        limit_price: Optional[Decimal] = None,
        stop_price: Optional[Decimal] = None,
        initial_status: str = OrderLifecycleState.CREATED.value,
        downshifted_from_instrument: Optional[str] = None,
        now_utc: Optional[datetime] = None,
    ) -> LocalOrderJournalRecord:
        if len(cl_order_id.encode("utf-8")) > 64:
            raise ValueError("cl_order_id exceeds 64 UTF-8 bytes.")
        ts = ensure_utc(now_utc, "now_utc") if now_utc else datetime.now(timezone.utc)
        ts_iso = ts.isoformat()
        order_local_id = str(uuid.uuid4())
        history = [initial_status]

        lmt_str = str(ensure_decimal(limit_price, "limit_price")) if limit_price is not None else None
        stp_str = str(ensure_decimal(stop_price, "stop_price")) if stop_price is not None else None

        with self._lock:
            self._conn.execute(
                """
                INSERT INTO commodity_orders_local (
                    order_local_id, account_id, instrument_id, cl_order_id, external_order_id,
                    idempotency_key, side, order_type, qty_lots, filled_qty_lots, remaining_qty_lots,
                    limit_price_dec, stop_price_dec, avg_fill_price_dec, status,
                    reconciliation_required, reject_reason, downshifted_from_instrument,
                    state_history_json, created_at_utc, updated_at_utc
                )
                VALUES (?, ?, ?, ?, NULL, ?, ?, ?, ?, 0, ?, ?, ?, NULL, ?, 0, NULL, ?, ?, ?, ?)
                """,
                (
                    order_local_id,
                    account_id,
                    instrument_id,
                    cl_order_id,
                    idempotency_key,
                    side.upper(),
                    order_type.upper(),
                    int(qty_lots),
                    int(qty_lots),
                    lmt_str,
                    stp_str,
                    initial_status,
                    downshifted_from_instrument,
                    json.dumps(history),
                    ts_iso,
                    ts_iso,
                ),
            )
            self._conn.execute(
                """
                INSERT INTO idempotency_keys_local (
                    account_id, idempotency_key, cl_order_id, order_local_id, created_at_utc
                )
                VALUES (?, ?, ?, ?, ?)
                """,
                (account_id, idempotency_key, cl_order_id, order_local_id, ts_iso),
            )
            self._conn.commit()

        rec = self.get_order_by_cl_order_id(cl_order_id)
        assert rec is not None
        return rec

    def transition_order_state(
        self,
        cl_order_id: str,
        *,
        new_status: str,
        external_order_id: Optional[str] = None,
        filled_qty_lots: Optional[int] = None,
        remaining_qty_lots: Optional[int] = None,
        avg_fill_price: Optional[Decimal] = None,
        reconciliation_required: Optional[bool] = None,
        reject_reason: Optional[str] = None,
        limit_price: Optional[Decimal] = None,
        stop_price: Optional[Decimal] = None,
        qty_lots: Optional[int] = None,
        now_utc: Optional[datetime] = None,
    ) -> LocalOrderJournalRecord:
        if new_status not in ALL_ORDER_STATES:
            raise ValueError(f"Unsupported OrderLifecycleState: {new_status}")
        ts = ensure_utc(now_utc, "now_utc") if now_utc else datetime.now(timezone.utc)
        ts_iso = ts.isoformat()

        with self._lock:
            existing = self.get_order_by_cl_order_id(cl_order_id)
            if existing is None:
                raise KeyError(f"Order cl_order_id={cl_order_id} not found in local WAL journal.")

            history = list(existing.state_history)
            if not history or history[-1] != new_status:
                history.append(new_status)

            eff_qty = int(qty_lots) if qty_lots is not None else existing.qty_lots
            eff_filled = (
                int(filled_qty_lots) if filled_qty_lots is not None else existing.filled_qty_lots
            )
            if remaining_qty_lots is not None:
                eff_rem = int(remaining_qty_lots)
            elif new_status in (
                OrderLifecycleState.REJECTED.value,
                OrderLifecycleState.CANCELLED.value,
                OrderLifecycleState.EXPIRED.value,
                OrderLifecycleState.FILLED.value,
            ):
                eff_rem = 0
            else:
                eff_rem = max(0, eff_qty - eff_filled)

            eff_ext = external_order_id if external_order_id is not None else existing.external_order_id
            eff_avg = (
                str(ensure_decimal(avg_fill_price, "avg_fill_price"))
                if avg_fill_price is not None
                else (str(existing.avg_fill_price) if existing.avg_fill_price is not None else None)
            )
            eff_lmt = (
                str(ensure_decimal(limit_price, "limit_price"))
                if limit_price is not None
                else (str(existing.limit_price) if existing.limit_price is not None else None)
            )
            eff_stp = (
                str(ensure_decimal(stop_price, "stop_price"))
                if stop_price is not None
                else (str(existing.stop_price) if existing.stop_price is not None else None)
            )
            if reconciliation_required is not None:
                eff_rec = 1 if reconciliation_required else 0
            else:
                eff_rec = 1 if new_status == OrderLifecycleState.UNKNOWN.value else 0

            eff_rej = reject_reason if reject_reason is not None else existing.reject_reason

            self._conn.execute(
                """
                UPDATE commodity_orders_local
                   SET external_order_id = ?,
                       qty_lots = ?,
                       filled_qty_lots = ?,
                       remaining_qty_lots = ?,
                       limit_price_dec = ?,
                       stop_price_dec = ?,
                       avg_fill_price_dec = ?,
                       status = ?,
                       reconciliation_required = ?,
                       reject_reason = ?,
                       state_history_json = ?,
                       updated_at_utc = ?
                 WHERE cl_order_id = ?
                """,
                (
                    eff_ext,
                    eff_qty,
                    eff_filled,
                    eff_rem,
                    eff_lmt,
                    eff_stp,
                    eff_avg,
                    new_status,
                    eff_rec,
                    eff_rej,
                    json.dumps(history),
                    ts_iso,
                    cl_order_id,
                ),
            )
            self._conn.commit()

        updated = self.get_order_by_cl_order_id(cl_order_id)
        assert updated is not None
        return updated

    def upsert_fill(self, fill: BrokerFillRecord) -> None:
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO commodity_fills_local (
                    fill_id, cl_order_id, external_order_id, account_id, instrument_id,
                    side, fill_qty_lots, fill_price_dec, fee_vnd_dec, is_busted, filled_at_utc
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(fill_id) DO UPDATE SET
                    is_busted = excluded.is_busted
                """,
                (
                    fill.fill_id,
                    fill.cl_order_id,
                    fill.external_order_id,
                    fill.account_id,
                    fill.instrument_id,
                    fill.side,
                    int(fill.fill_qty_lots),
                    str(fill.fill_price),
                    str(fill.fee_vnd),
                    1 if fill.is_busted else 0,
                    fill.filled_at_utc.isoformat(),
                ),
            )
            self._conn.commit()

    def list_fills(self, account_id: str, cl_order_id: Optional[str] = None) -> List[BrokerFillRecord]:
        with self._lock:
            if cl_order_id:
                rows = self._conn.execute(
                    "SELECT * FROM commodity_fills_local WHERE account_id = ? AND cl_order_id = ? ORDER BY filled_at_utc ASC",
                    (account_id, cl_order_id),
                ).fetchall()
            else:
                rows = self._conn.execute(
                    "SELECT * FROM commodity_fills_local WHERE account_id = ? ORDER BY filled_at_utc ASC",
                    (account_id,),
                ).fetchall()
            return [
                BrokerFillRecord(
                    fill_id=str(r["fill_id"]),
                    external_order_id=str(r["external_order_id"]),
                    cl_order_id=str(r["cl_order_id"]),
                    account_id=str(r["account_id"]),
                    instrument_id=str(r["instrument_id"]),
                    side=str(r["side"]),
                    fill_qty_lots=int(r["fill_qty_lots"]),
                    fill_price=Decimal(str(r["fill_price_dec"])),
                    fee_vnd=Decimal(str(r["fee_vnd_dec"])),
                    filled_at_utc=parse_iso_utc(str(r["filled_at_utc"])),
                    is_busted=bool(r["is_busted"]),
                )
                for r in rows
            ]

    def replace_positions_snapshot(
        self, account_id: str, positions: List[BrokerPositionSnapshot]
    ) -> None:
        with self._lock:
            self._conn.execute(
                "DELETE FROM commodity_positions_local WHERE account_id = ?",
                (account_id,),
            )
            for pos in positions:
                if pos.net_qty_lots == 0:
                    continue
                pkey = f"{account_id}:{pos.instrument_id}"
                self._conn.execute(
                    """
                    INSERT INTO commodity_positions_local (
                        position_key, account_id, instrument_id, net_qty_lots, side,
                        avg_entry_price_dec, mark_price_dec, unrealized_pnl_vnd_dec,
                        initial_margin_used_vnd_dec, maintenance_margin_used_vnd_dec, updated_at_utc
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        pkey,
                        account_id,
                        pos.instrument_id,
                        int(pos.net_qty_lots),
                        pos.side,
                        str(pos.avg_entry_price),
                        str(pos.mark_price),
                        str(pos.unrealized_pnl_vnd),
                        str(pos.initial_margin_used_vnd),
                        str(pos.maintenance_margin_used_vnd),
                        pos.updated_at_utc.isoformat(),
                    ),
                )
            self._conn.commit()

    def list_local_positions(self, account_id: str) -> List[BrokerPositionSnapshot]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM commodity_positions_local WHERE account_id = ? ORDER BY instrument_id ASC",
                (account_id,),
            ).fetchall()
            return [
                BrokerPositionSnapshot(
                    position_id=str(r["position_key"]),
                    account_id=str(r["account_id"]),
                    instrument_id=str(r["instrument_id"]),
                    net_qty_lots=int(r["net_qty_lots"]),
                    side=str(r["side"]),
                    avg_entry_price=Decimal(str(r["avg_entry_price_dec"])),
                    mark_price=Decimal(str(r["mark_price_dec"])),
                    unrealized_pnl_vnd=Decimal(str(r["unrealized_pnl_vnd_dec"])),
                    initial_margin_used_vnd=Decimal(str(r["initial_margin_used_vnd_dec"])),
                    maintenance_margin_used_vnd=Decimal(str(r["maintenance_margin_used_vnd_dec"])),
                    updated_at_utc=parse_iso_utc(str(r["updated_at_utc"])),
                )
                for r in rows
            ]

    def enqueue_event(
        self,
        *,
        event_type: str,
        severity: str,
        summary: str,
        account_id: Optional[str] = None,
        cl_order_id: Optional[str] = None,
        correlation_id: Optional[str] = None,
        payload: Optional[Dict[str, Any]] = None,
        now_utc: Optional[datetime] = None,
    ) -> str:
        ev_uuid = str(uuid.uuid4())
        ts = ensure_utc(now_utc, "now_utc") if now_utc else datetime.now(timezone.utc)
        redacted_payload = sanitize_for_cloud_or_log(payload or {})

        with self._lock:
            self._conn.execute(
                """
                INSERT INTO event_outbox (
                    event_uuid, account_id, event_type, severity, cl_order_id,
                    correlation_id, summary, payload_json, occurred_at_utc, flushed_at_utc
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, NULL)
                """,
                (
                    ev_uuid,
                    account_id,
                    event_type,
                    severity.upper(),
                    cl_order_id,
                    correlation_id,
                    summary[:255],
                    json.dumps(redacted_payload, ensure_ascii=False, separators=(",", ":")),
                    ts.isoformat(),
                ),
            )
            self._conn.commit()
        return ev_uuid

    def list_unflushed_events(self, limit: int = 50) -> List[Dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM event_outbox WHERE flushed_at_utc IS NULL ORDER BY rowid ASC LIMIT ?",
                (int(limit),),
            ).fetchall()
            out: List[Dict[str, Any]] = []
            for r in rows:
                out.append(
                    {
                        "eventUuid": str(r["event_uuid"]),
                        "accountId": r["account_id"],
                        "eventType": str(r["event_type"]),
                        "severity": str(r["severity"]),
                        "clientOrderId": r["cl_order_id"],
                        "correlationId": r["correlation_id"],
                        "summary": str(r["summary"]),
                        "payload": json.loads(r["payload_json"] or "{}"),
                        "occurredAt": str(r["occurred_at_utc"]),
                    }
                )
            return out

    def mark_events_flushed(
        self, event_uuids: List[str], flushed_at_utc: Optional[datetime] = None
    ) -> None:
        if not event_uuids:
            return
        ts = ensure_utc(flushed_at_utc, "flushed_at_utc") if flushed_at_utc else datetime.now(timezone.utc)
        with self._lock:
            placeholders = ",".join("?" for _ in event_uuids)
            self._conn.execute(
                f"UPDATE event_outbox SET flushed_at_utc = ? WHERE event_uuid IN ({placeholders})",
                [ts.isoformat(), *event_uuids],
            )
            self._conn.commit()

    def persist_control_job(
        self,
        *,
        job_id: str,
        account_id: str,
        job_type: str,
        status: str,
        payload: Dict[str, Any],
        result: Optional[Dict[str, Any]] = None,
    ) -> None:
        now_iso = datetime.now(timezone.utc).isoformat()
        safe_payload = sanitize_for_cloud_or_log(payload)
        safe_result = sanitize_for_cloud_or_log(result) if result is not None else None
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO local_control_jobs (
                    job_id, account_id, job_type, status, payload_json, result_json, updated_at_utc
                )
                VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(job_id) DO UPDATE SET
                    status = excluded.status,
                    result_json = COALESCE(excluded.result_json, local_control_jobs.result_json),
                    updated_at_utc = excluded.updated_at_utc
                """,
                (
                    job_id,
                    account_id,
                    job_type,
                    status,
                    json.dumps(safe_payload),
                    json.dumps(safe_result) if safe_result is not None else None,
                    now_iso,
                ),
            )
            self._conn.commit()

    @staticmethod
    def _row_to_order(row: sqlite3.Row) -> LocalOrderJournalRecord:
        return LocalOrderJournalRecord(
            order_local_id=str(row["order_local_id"]),
            account_id=str(row["account_id"]),
            instrument_id=str(row["instrument_id"]),
            cl_order_id=str(row["cl_order_id"]),
            external_order_id=(
                str(row["external_order_id"]) if row["external_order_id"] is not None else None
            ),
            idempotency_key=str(row["idempotency_key"]),
            side=str(row["side"]),
            order_type=str(row["order_type"]),
            qty_lots=int(row["qty_lots"]),
            filled_qty_lots=int(row["filled_qty_lots"]),
            remaining_qty_lots=int(row["remaining_qty_lots"]),
            limit_price=(
                Decimal(str(row["limit_price_dec"]))
                if row["limit_price_dec"] is not None
                else None
            ),
            stop_price=(
                Decimal(str(row["stop_price_dec"]))
                if row["stop_price_dec"] is not None
                else None
            ),
            avg_fill_price=(
                Decimal(str(row["avg_fill_price_dec"]))
                if row["avg_fill_price_dec"] is not None
                else None
            ),
            status=str(row["status"]),
            reconciliation_required=bool(row["reconciliation_required"]),
            reject_reason=str(row["reject_reason"]) if row["reject_reason"] is not None else None,
            downshifted_from_instrument=(
                str(row["downshifted_from_instrument"])
                if row["downshifted_from_instrument"] is not None
                else None
            ),
            state_history=tuple(str(s) for s in json.loads(row["state_history_json"] or "[]")),
            created_at_utc=parse_iso_utc(str(row["created_at_utc"])),
            updated_at_utc=parse_iso_utc(str(row["updated_at_utc"])),
        )
