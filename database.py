"""Local SQLite storage for Erba EM200 results and LIMS sync queue."""

from __future__ import annotations

import json
import sqlite3
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Dict, Iterator, List, Optional

from astm_parser import ParsedAstmMessage


class DatabaseManager:
    """SQLite persistence for received EM200 records, test events, and offline LIMS retry queue."""

    def __init__(self, db_name: str = "em200_records.db"):
        self.db_path = Path(db_name)
        self.init_db()

    @contextmanager
    def connect(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(self.db_path, timeout=3.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout = 3000")
        try:
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def init_db(self) -> None:
        with self.connect() as conn:
            try:
                conn.execute("PRAGMA journal_mode = WAL")
                conn.execute("PRAGMA synchronous = NORMAL")
                conn.execute("PRAGMA temp_store = MEMORY")
            except sqlite3.Error:
                pass
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS em200_records (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    sample_barcode TEXT DEFAULT '',
                    original_barcode TEXT DEFAULT '',
                    machine_patient_id TEXT DEFAULT '',
                    patient_name TEXT DEFAULT '',
                    gender TEXT DEFAULT '',
                    sample_type TEXT DEFAULT '',
                    header_timestamp TEXT DEFAULT '',
                    results_json TEXT NOT NULL,
                    raw_astm TEXT NOT NULL,
                    lims_patient_id TEXT DEFAULT '',
                    lims_order_no TEXT DEFAULT '',
                    sync_status TEXT DEFAULT 'PENDING',
                    retryable INTEGER DEFAULT 1,
                    sync_attempts INTEGER DEFAULT 0,
                    synced_at TEXT DEFAULT '',
                    sync_error TEXT DEFAULT '',
                    lims_response_json TEXT DEFAULT '',
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS em200_test_events (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    record_id INTEGER NOT NULL,
                    sample_barcode TEXT DEFAULT '',
                    patient_name TEXT DEFAULT '',
                    test_code TEXT NOT NULL,
                    test_name TEXT DEFAULT '',
                    value TEXT DEFAULT '',
                    unit TEXT DEFAULT '',
                    ref_range TEXT DEFAULT '',
                    flag TEXT DEFAULT '',
                    comment TEXT DEFAULT '',
                    result_timestamp TEXT DEFAULT '',
                    lims_status TEXT DEFAULT 'PENDING',
                    received_at TEXT NOT NULL
                )
                """
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_em200_sync_status ON em200_records(sync_status, retryable)"
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_em200_barcode ON em200_records(sample_barcode)"
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_em200_events_rec ON em200_test_events(record_id)"
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_em200_updated_id ON em200_records(updated_at DESC, id DESC)"
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_em200_events_dedup ON em200_test_events(record_id, test_code)"
            )

    @staticmethod
    def _is_valid_value(val: str) -> bool:
        cleaned = (val or "").strip().upper()
        return bool(cleaned) and cleaned not in ("NA", "N/A", "ERR", "ERROR")

    def _merge_results(self, existing_list: List[dict], incoming_list: List[dict]) -> List[dict]:
        merged: Dict[str, dict] = {}
        order: List[str] = []

        for item in existing_list:
            code = (item.get("test_code") or "").strip()
            if not code:
                continue
            if code not in merged:
                order.append(code)
            merged[code] = dict(item)

        for item in incoming_list:
            code = (item.get("test_code") or "").strip()
            if not code:
                continue
            if code not in merged:
                order.append(code)
                merged[code] = dict(item)
            else:
                old_val = str(merged[code].get("value") or "")
                new_val = str(item.get("value") or "")
                if self._is_valid_value(new_val) or not self._is_valid_value(old_val):
                    merged[code] = dict(item)

        return [merged[c] for c in order]

    def _record_test_events(self, conn: sqlite3.Connection, record_id: int, parsed: ParsedAstmMessage, now: str) -> None:
        barcode = (parsed.sample_barcode or "").strip()
        for r in parsed.results:
            existing = conn.execute(
                """
                SELECT id FROM em200_test_events
                WHERE record_id = ? AND test_code = ? AND value = ? AND result_timestamp = ?
                LIMIT 1
                """,
                (record_id, r.test_code, r.value, r.timestamp),
            ).fetchone()
            if existing is not None:
                continue
            conn.execute(
                """
                INSERT INTO em200_test_events (
                    record_id, sample_barcode, patient_name, test_code, test_name,
                    value, unit, ref_range, flag, comment, result_timestamp,
                    lims_status, received_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'PENDING', ?)
                """,
                (
                    record_id,
                    barcode,
                    parsed.patient_name,
                    r.test_code,
                    r.test_name,
                    r.value,
                    r.unit,
                    r.ref_range,
                    r.flag or r.abnormal,
                    r.comment,
                    r.timestamp,
                    now,
                ),
            )

    def upsert_sample_message(
        self,
        parsed: ParsedAstmMessage,
        lims_patient_id: str = "",
        lims_order_no: str = "",
        sync_status: str = "PENDING",
    ) -> int:
        """Insert a new sample record or merge incoming tests into an existing record with the same barcode."""
        now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        incoming_dicts = [r.to_dict() for r in parsed.results]
        barcode = (parsed.sample_barcode or "").strip()

        with self.connect() as conn:
            existing_row = None
            if barcode:
                existing_row = conn.execute(
                    "SELECT * FROM em200_records WHERE sample_barcode = ? ORDER BY id DESC LIMIT 1",
                    (barcode,),
                ).fetchone()

            if existing_row is not None:
                rec_id = int(existing_row["id"])
                existing_results = json.loads(existing_row["results_json"] or "[]")
                merged_results = self._merge_results(existing_results, incoming_dicts)

                prev_raw = existing_row["raw_astm"] or ""
                new_raw_chunk = (parsed.raw_message or "").strip()
                if new_raw_chunk and new_raw_chunk not in prev_raw:
                    combined_raw = f"{prev_raw.rstrip()}\r\n{new_raw_chunk}" if prev_raw.strip() else new_raw_chunk
                else:
                    combined_raw = prev_raw

                patient_name = (existing_row["patient_name"] or "").strip() or parsed.patient_name
                gender = (existing_row["gender"] or "").strip() or parsed.gender
                sample_type = (existing_row["sample_type"] or "").strip() or parsed.sample_type
                header_ts = parsed.header_timestamp or existing_row["header_timestamp"]

                conn.execute(
                    """
                    UPDATE em200_records
                    SET patient_name = ?,
                        gender = ?,
                        sample_type = ?,
                        header_timestamp = ?,
                        results_json = ?,
                        raw_astm = ?,
                        sync_status = 'PENDING',
                        retryable = 1,
                        sync_error = '',
                        updated_at = ?
                    WHERE id = ?
                    """,
                    (
                        patient_name,
                        gender,
                        sample_type,
                        header_ts,
                        json.dumps(merged_results),
                        combined_raw,
                        now,
                        rec_id,
                    ),
                )
                self._record_test_events(conn, rec_id, parsed, now)
                return rec_id

            cur = conn.execute(
                """
                INSERT INTO em200_records (
                    sample_barcode,
                    original_barcode,
                    machine_patient_id,
                    patient_name,
                    gender,
                    sample_type,
                    header_timestamp,
                    results_json,
                    raw_astm,
                    lims_patient_id,
                    lims_order_no,
                    sync_status,
                    retryable,
                    created_at,
                    updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, ?, ?)
                """,
                (
                    barcode,
                    barcode,
                    parsed.patient_id,
                    parsed.patient_name,
                    parsed.gender,
                    parsed.sample_type,
                    parsed.header_timestamp,
                    json.dumps(incoming_dicts),
                    parsed.raw_message,
                    (lims_patient_id or "").strip(),
                    (lims_order_no or "").strip(),
                    sync_status,
                    now,
                    now,
                ),
            )
            rec_id = int(cur.lastrowid)
            self._record_test_events(conn, rec_id, parsed, now)
            return rec_id

    def add_record(
        self,
        parsed: ParsedAstmMessage,
        lims_patient_id: str = "",
        lims_order_no: str = "",
        sync_status: str = "PENDING",
    ) -> int:
        return self.upsert_sample_message(
            parsed,
            lims_patient_id=lims_patient_id,
            lims_order_no=lims_order_no,
            sync_status=sync_status,
        )

    def get_recent_records(
        self,
        limit: int = 200,
        search: str = "",
        status_filter: str = "ALL",
    ) -> List[sqlite3.Row]:
        clauses: List[str] = []
        params: List[object] = []

        if status_filter and status_filter != "ALL":
            clauses.append("sync_status = ?")
            params.append(status_filter)

        q = (search or "").strip()
        if q:
            like = f"%{q}%"
            clauses.append(
                "(sample_barcode LIKE ? OR patient_name LIKE ? OR lims_patient_id LIKE ? OR lims_order_no LIKE ?)"
            )
            params.extend([like, like, like, like])

        where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        sql = (
            "SELECT id, sample_barcode, patient_name, lims_patient_id, lims_order_no, "
            "sync_status, header_timestamp, created_at, updated_at, results_json "
            f"FROM em200_records {where_sql} ORDER BY updated_at DESC, id DESC LIMIT ?"
        )
        params.append(int(limit))

        with self.connect() as conn:
            return conn.execute(sql, params).fetchall()

    def get_recent_test_events(self, limit: int = 500, search: str = "") -> List[sqlite3.Row]:
        q = (search or "").strip()
        if q:
            like = f"%{q}%"
            sql = """
                SELECT * FROM em200_test_events
                WHERE sample_barcode LIKE ? OR patient_name LIKE ? OR test_code LIKE ?
                ORDER BY id DESC LIMIT ?
            """
            params = (like, like, like, int(limit))
        else:
            sql = "SELECT * FROM em200_test_events ORDER BY id DESC LIMIT ?"
            params = (int(limit),)

        with self.connect() as conn:
            return conn.execute(sql, params).fetchall()

    def get_record(self, record_id: int) -> Optional[sqlite3.Row]:
        with self.connect() as conn:
            return conn.execute(
                "SELECT * FROM em200_records WHERE id = ?",
                (int(record_id),),
            ).fetchone()

    def update_lims_binding(
        self,
        record_id: int,
        sample_barcode: str,
        lims_patient_id: str = "",
        lims_order_no: str = "",
    ) -> None:
        now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        with self.connect() as conn:
            conn.execute(
                """
                UPDATE em200_records
                SET sample_barcode = ?,
                    lims_patient_id = ?,
                    lims_order_no = ?,
                    updated_at = ?
                WHERE id = ?
                """,
                (
                    (sample_barcode or "").strip(),
                    (lims_patient_id or "").strip(),
                    (lims_order_no or "").strip(),
                    now,
                    int(record_id),
                ),
            )
            conn.execute(
                "UPDATE em200_test_events SET sample_barcode = ? WHERE record_id = ?",
                ((sample_barcode or "").strip(), int(record_id)),
            )

    def bind_and_requeue_record(
        self,
        record_id: int,
        sample_barcode: str,
        lims_patient_id: str = "",
        lims_order_no: str = "",
    ) -> None:
        """Bind LIMS patient/order + barcode and queue for sync in a single atomic transaction."""
        now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        bc = (sample_barcode or "").strip()
        with self.connect() as conn:
            conn.execute(
                """
                UPDATE em200_records
                SET sample_barcode = ?,
                    lims_patient_id = ?,
                    lims_order_no = ?,
                    sync_status = 'PENDING',
                    retryable = 1,
                    sync_error = '',
                    updated_at = ?
                WHERE id = ?
                """,
                (
                    bc,
                    (lims_patient_id or "").strip(),
                    (lims_order_no or "").strip(),
                    now,
                    int(record_id),
                ),
            )
            conn.execute(
                "UPDATE em200_test_events SET sample_barcode = ? WHERE record_id = ?",
                (bc, int(record_id)),
            )

    def mark_for_retry(self, record_id: int) -> None:
        now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        with self.connect() as conn:
            conn.execute(
                """
                UPDATE em200_records
                SET sync_status = 'PENDING',
                    retryable = 1,
                    sync_error = '',
                    updated_at = ?
                WHERE id = ?
                """,
                (now, int(record_id)),
            )

    def get_pending_sync_records(self, limit: int = 20) -> List[sqlite3.Row]:
        with self.connect() as conn:
            return conn.execute(
                """
                SELECT * FROM em200_records
                WHERE sync_status IN ('PENDING', 'FAILED')
                  AND retryable = 1
                  AND TRIM(sample_barcode) != ''
                ORDER BY id ASC
                LIMIT ?
                """,
                (int(limit),),
            ).fetchall()

    def update_sync_result(
        self,
        record_id: int,
        status: str,
        lims_patient_id: str = "",
        lims_order_no: str = "",
        sync_error: str = "",
        lims_response: Optional[dict] = None,
        retryable: bool = True,
        increment_attempt: bool = True,
    ) -> None:
        now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        synced_at = now if status == "SYNCED" else ""
        resp_json = json.dumps(lims_response) if isinstance(lims_response, dict) else ""

        with self.connect() as conn:
            conn.execute(
                """
                UPDATE em200_records
                SET sync_status = ?,
                    retryable = ?,
                    sync_attempts = sync_attempts + ?,
                    lims_patient_id = CASE WHEN ? != '' THEN ? ELSE lims_patient_id END,
                    lims_order_no = CASE WHEN ? != '' THEN ? ELSE lims_order_no END,
                    synced_at = CASE WHEN ? != '' THEN ? ELSE synced_at END,
                    sync_error = ?,
                    lims_response_json = CASE WHEN ? != '' THEN ? ELSE lims_response_json END,
                    updated_at = ?
                WHERE id = ?
                """,
                (
                    status,
                    1 if retryable else 0,
                    1 if increment_attempt else 0,
                    lims_patient_id,
                    lims_patient_id,
                    lims_order_no,
                    lims_order_no,
                    synced_at,
                    synced_at,
                    (sync_error or "")[:1000],
                    resp_json,
                    resp_json,
                    now,
                    int(record_id),
                ),
            )

            # Update per-test sync status based on LIMS response
            if status == "SYNCED" and isinstance(lims_response, dict):
                res_obj = lims_response.get("result") or {}
                updated_keys = {
                    str(u.get("erba_key") or "").upper()
                    for u in (res_obj.get("updated_subtests") or [])
                }
                unmapped_keys = {str(k).upper() for k in (res_obj.get("unmapped_keys") or [])}
                skipped_keys = {
                    str(s.get("erba_key") or "").upper()
                    for s in (res_obj.get("skipped_verified") or [])
                }

                events = conn.execute(
                    "SELECT id, test_code FROM em200_test_events WHERE record_id = ?",
                    (int(record_id),),
                ).fetchall()
                for ev in events:
                    code_up = (ev["test_code"] or "").upper()
                    if code_up in updated_keys:
                        ev_status = "UPDATED"
                    elif code_up in skipped_keys:
                        ev_status = "VERIFIED_SKIPPED"
                    elif code_up in unmapped_keys:
                        ev_status = "UNMAPPED"
                    else:
                        ev_status = "SYNCED"
                    conn.execute(
                        "UPDATE em200_test_events SET lims_status = ? WHERE id = ?",
                        (ev_status, int(ev["id"])),
                    )
            elif status == "FAILED":
                conn.execute(
                    "UPDATE em200_test_events SET lims_status = 'FAILED' WHERE record_id = ?",
                    (int(record_id),),
                )

    def delete_record(self, record_id: int) -> None:
        with self.connect() as conn:
            conn.execute("DELETE FROM em200_test_events WHERE record_id = ?", (int(record_id),))
            conn.execute("DELETE FROM em200_records WHERE id = ?", (int(record_id),))

    def get_counts(self) -> Dict[str, int]:
        with self.connect() as conn:
            rows = conn.execute(
                "SELECT sync_status, COUNT(*) AS cnt FROM em200_records GROUP BY sync_status"
            ).fetchall()
        counts = {"TOTAL": 0, "PENDING": 0, "SYNCED": 0, "FAILED": 0}
        for row in rows:
            st = (row["sync_status"] or "PENDING").upper()
            cnt = int(row["cnt"])
            counts["TOTAL"] += cnt
            if st in counts:
                counts[st] += cnt
        return counts
