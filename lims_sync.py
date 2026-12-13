"""Labora+ LIMS HTTP client and background offline retry queue worker for Erba EM200."""

from __future__ import annotations

import json
import threading
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Dict, Tuple
from PySide6.QtCore import QThread, Signal

import database


def build_em200_sync_payload(record_row) -> Dict[str, Any]:
    """Build payload for POST /api/lis/em200-results from a consolidated SQLite sample row."""
    sample_barcode = (record_row["sample_barcode"] or "").strip()
    raw_astm = record_row["raw_astm"] or ""

    results_list = json.loads(record_row["results_json"] or "[]")
    results_map: Dict[str, Dict[str, str]] = {}
    for item in results_list:
        code = (item.get("test_code") or "").strip()
        val = str(item.get("value") or "").strip()
        if not code or not val or val.upper() in ("NA", "N/A", "ERR", "ERROR"):
            continue
        results_map[code] = {
            "value": val,
            "unit": str(item.get("unit") or ""),
            "flag": str(item.get("flag") or item.get("abnormal") or "N"),
            "ref_range": str(item.get("ref_range") or ""),
        }

    if results_map:
        payload: Dict[str, Any] = {
            "analyzer_model": "Erba EM200",
            "sample_barcode": sample_barcode,
            "results": results_map,
        }
        if raw_astm.strip():
            payload["astm_message"] = raw_astm
        return payload

    return {
        "analyzer_model": "Erba EM200",
        "astm_message": raw_astm,
    }


class LimsClient:
    """Lightweight HTTP/HTTPS client for Labora+ LIMS LIS endpoints using Python stdlib."""

    def __init__(self, base_url: str, api_key: str = "", timeout: float = 12.0):
        self.base_url = (base_url or "").strip().rstrip("/")
        self.api_key = (api_key or "").strip()
        self.timeout = float(timeout)

    def _request(self, method: str, path: str, payload: dict | None = None) -> Tuple[bool, Any, int]:
        if not self.base_url:
            return False, "LIMS Server URL is not configured.", 0

        url = f"{self.base_url}{path}"
        headers = {"Accept": "application/json"}
        if self.api_key:
            headers["X-LIS-API-Key"] = self.api_key

        body = None
        if payload is not None:
            body = json.dumps(payload).encode("utf-8")
            headers["Content-Type"] = "application/json"

        req = urllib.request.Request(url, data=body, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                raw = resp.read().decode("utf-8", errors="replace")
                data = json.loads(raw) if raw.strip() else {}
                return True, data, int(resp.status)
        except urllib.error.HTTPError as exc:
            raw_err = exc.read().decode("utf-8", errors="replace")
            try:
                err_json = json.loads(raw_err)
                msg = err_json.get("error") or err_json.get("message") or f"HTTP {exc.code}"
            except Exception:
                if "<html" in raw_err.lower() or "<!doctype" in raw_err.lower():
                    if exc.code == 404:
                        msg = "HTTP 404: EM200 endpoint not found on LIMS server (redeploy/update LIMS backend)."
                    else:
                        msg = f"HTTP {exc.code} error from LIMS server."
                else:
                    msg = raw_err.strip() or f"HTTP {exc.code}"
            return False, msg, int(exc.code)
        except urllib.error.URLError as exc:
            return False, f"Connection failed: {exc.reason}", 0
        except Exception as exc:
            return False, str(exc), 0

    def ping(self) -> Tuple[bool, Any, int]:
        return self._request("GET", "/api/lis/ping")

    def lookup_em200(self, query: str) -> Tuple[bool, Any, int]:
        encoded = urllib.parse.quote(str(query or "").strip())
        return self._request("GET", f"/api/lis/em200-lookup?query={encoded}")

    def push_em200_results(self, payload: dict) -> Tuple[bool, Any, int]:
        return self._request("POST", "/api/lis/em200-results", payload=payload)


class LimsSyncWorker(QThread):
    """Background outbox worker that pushes queued EM200 records to LIMS with automatic retries."""

    sync_result_signal = Signal(int, bool, str, str, str)  # rec_id, ok, msg, patient_id, order_no
    connectivity_signal = Signal(bool, str)

    def __init__(self, config_mgr, db_path: str = "em200_records.db", poll_interval: float = 15.0):
        super().__init__()
        self.config_mgr = config_mgr
        self.db_path = db_path
        self.poll_interval = poll_interval
        self._running = True
        self._wake_event = threading.Event()

    def trigger_sync(self) -> None:
        self._wake_event.set()

    def stop(self) -> None:
        self._running = False
        self._wake_event.set()

    def run(self) -> None:
        db = database.DatabaseManager(self.db_path)
        while self._running:
            try:
                cfg = self.config_mgr.load_config()
                lims_url = (cfg.get("lims_url") or "").strip()
                if cfg.get("lims_enabled", True) and lims_url:
                    client = LimsClient(
                        lims_url,
                        cfg.get("lims_api_key", ""),
                        timeout=15.0,
                    )
                    pending_rows = db.get_pending_sync_records(limit=20)
                    if pending_rows:
                        ping_ok, ping_data, _ = client.ping()
                        self.connectivity_signal.emit(
                            ping_ok,
                            "Online" if ping_ok else str(ping_data),
                        )
                        if ping_ok:
                            for row in pending_rows:
                                if not self._running:
                                    break
                                rec_id = int(row["id"])
                                try:
                                    payload = build_em200_sync_payload(row)
                                except Exception as exc:
                                    db.update_sync_result(
                                        rec_id,
                                        "FAILED",
                                        sync_error=f"Invalid record data: {exc}",
                                        retryable=False,
                                    )
                                    self.sync_result_signal.emit(rec_id, False, str(exc), "", "")
                                    continue

                                ok, resp, status_code = client.push_em200_results(payload)
                                if ok and isinstance(resp, dict):
                                    res_obj = resp.get("result", {})
                                    pid = str(res_obj.get("patient_id") or "")
                                    order_no = str(res_obj.get("order_no") or "")
                                    msg = str(resp.get("message") or "Synced to LIMS.")
                                    db.update_sync_result(
                                        rec_id,
                                        "SYNCED",
                                        lims_patient_id=pid,
                                        lims_order_no=order_no,
                                        sync_error="",
                                        lims_response=resp,
                                        retryable=False,
                                    )
                                    self.sync_result_signal.emit(rec_id, True, msg, pid, order_no)
                                else:
                                    err_msg = str(resp)
                                    # Retry on network error (0) or 5xx server error; stop auto-retry on 4xx validation error.
                                    is_retryable = status_code == 0 or status_code >= 500
                                    db.update_sync_result(
                                        rec_id,
                                        "FAILED",
                                        sync_error=err_msg,
                                        retryable=is_retryable,
                                    )
                                    self.sync_result_signal.emit(rec_id, False, err_msg, "", "")
                                    if status_code == 0:
                                        break
            except Exception as exc:
                self.connectivity_signal.emit(False, str(exc))

            self._wake_event.wait(timeout=self.poll_interval)
            self._wake_event.clear()
