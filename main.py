"""Erba EM200 Biochemistry Analyzer — Labora+ LIMS Desktop Bridge (PySide6)."""

from __future__ import annotations

import ctypes
import json
import os
import sys
from datetime import datetime
from pathlib import Path

from PySide6.QtCore import Qt, QThread, QTimer, Signal
from PySide6.QtGui import QColor, QFont, QIcon, QPixmap
from PySide6.QtWidgets import (
    QApplication,
    QCheckBox,
    QComboBox,
    QDialog,
    QFileDialog,
    QFormLayout,
    QGroupBox,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QMainWindow,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QSpinBox,
    QSplitter,
    QTableWidget,
    QTableWidgetItem,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

from astm_parser import extract_astm_messages_from_log, parse_astm_message
from astm_server import AstmTcpServerThread
from secrets_manager import decrypt_secret, encrypt_secret, load_dotenv_file
from database import DatabaseManager
from lims_sync import LimsClient, LimsSyncWorker, build_em200_sync_payload


APP_ID = "LaboraPlus.ErbaEM200.Bridge.1.0"
if sys.platform == "win32":
    try:
        ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID(APP_ID)
    except Exception:
        pass


GLOBAL_STYLE = """
QMainWindow, QDialog { background-color: #f1f5f9; }
QLabel { font-weight: 600; color: #334155; font-size: 9.5pt; }
QGroupBox {
    font-size: 10pt;
    font-weight: bold;
    color: #0e5a8a;
    border: 1px solid #cbd5e1;
    border-radius: 8px;
    margin-top: 16px;
    background-color: #ffffff;
    padding-top: 8px;
}
QGroupBox::title {
    subcontrol-origin: margin;
    subcontrol-position: top left;
    left: 14px;
    top: 0px;
    padding: 0 6px;
    background-color: transparent;
}
QLineEdit, QComboBox, QSpinBox, QPlainTextEdit {
    border: 1px solid #cbd5e1;
    border-radius: 6px;
    padding: 6px 9px;
    background-color: #ffffff;
    color: #0f172a;
    selection-background-color: #0e5a8a;
    font-size: 9.5pt;
}
QLineEdit:focus, QComboBox:focus, QSpinBox:focus, QPlainTextEdit:focus {
    border: 1px solid #147aa8;
    background-color: #f8fafc;
}
QPushButton {
    background-color: #ffffff;
    color: #1e293b;
    border: 1px solid #cbd5e1;
    border-bottom: 2px solid #94a3b8;
    border-radius: 6px;
    padding: 6px 13px;
    font-weight: bold;
    font-size: 9pt;
}
QPushButton:hover { background-color: #f1f5f9; }
QPushButton:disabled { background-color: #f1f5f9; color: #94a3b8; }
QPushButton#primary_btn {
    background-color: #0e5a8a;
    color: #ffffff;
    border: 1px solid #0e5a8a;
    border-bottom: 2px solid #083d5e;
}
QPushButton#primary_btn:hover { background-color: #147aa8; }
QPushButton#success_btn {
    background-color: #16a34a;
    color: #ffffff;
    border: 1px solid #16a34a;
    border-bottom: 2px solid #15803d;
}
QPushButton#success_btn:hover { background-color: #22c55e; }
QPushButton#danger_btn { color: #dc2626; }
QPushButton#danger_btn:hover { background-color: #fef2f2; }
QTableWidget {
    background-color: #ffffff;
    alternate-background-color: #f8fafc;
    border: 1px solid #cbd5e1;
    border-radius: 6px;
    gridline-color: #e2e8f0;
    font-size: 9pt;
    color: #0f172a;
    selection-background-color: #dbeafe;
    selection-color: #0f172a;
}
QTableWidget::item:selected {
    background-color: #dbeafe;
    color: #0f172a;
}
QHeaderView::section {
    background-color: #f1f5f9;
    color: #334155;
    font-weight: bold;
    border: none;
    border-bottom: 1px solid #cbd5e1;
    padding: 6px 8px;
}
QTabWidget::pane { border: 1px solid #cbd5e1; border-radius: 6px; background: #ffffff; }
QTabBar::tab {
    background: #e2e8f0;
    border: 1px solid #cbd5e1;
    padding: 7px 14px;
    margin-right: 3px;
    border-top-left-radius: 6px;
    border-top-right-radius: 6px;
    color: #334155;
    font-weight: bold;
}
QTabBar::tab:selected { background: #ffffff; border-bottom-color: #ffffff; color: #0e5a8a; }
"""


def resource_path(relative_path: str) -> str:
    if hasattr(sys, "_MEIPASS"):
        return os.path.join(sys._MEIPASS, relative_path)
    return os.path.join(os.path.dirname(os.path.abspath(__file__)), relative_path)


def app_base_dir() -> Path:
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent


class ConfigManager:
    """Reads and writes JSON configuration beside the executable/script with encrypted secrets."""

    def __init__(self, filename: str = "config.json"):
        self.base_dir = app_base_dir()
        load_dotenv_file(self.base_dir / ".env")
        self.filepath = self.base_dir / filename
        self.default_config = {
            "tcp_ip": "0.0.0.0",
            "tcp_port": 12377,
            "lims_enabled": True,
            "lims_url": "",
            "lims_api_key": "",
            "lims_auto_sync": True,
            "retry_interval_sec": 15,
        }

    def load_config(self) -> dict:
        merged = dict(self.default_config)
        if not self.filepath.exists():
            self.save_config(merged)
        else:
            try:
                data = json.loads(self.filepath.read_text(encoding="utf-8"))
                if isinstance(data, dict):
                    merged.update(data)
                    # Auto-migrate legacy plaintext lims_api_key into encrypted lims_api_key_enc
                    legacy_plain = str(data.get("lims_api_key", "") or "").strip()
                    enc_val = str(data.get("lims_api_key_enc", "") or "").strip()
                    if enc_val:
                        merged["lims_api_key"] = decrypt_secret(enc_val, self.base_dir)
                    elif legacy_plain:
                        merged["lims_api_key"] = legacy_plain
                        self.save_config(merged)
            except Exception:
                pass

        # .env / OS environment variables override file values when provided
        env_url = os.environ.get("LIMS_URL", "").strip()
        env_key = os.environ.get("LIS_API_KEY", "").strip()
        if env_url:
            merged["lims_url"] = env_url
        if env_key:
            merged["lims_api_key"] = env_key
        merged.pop("lims_api_key_enc", None)
        return merged

    def save_config(self, cfg: dict) -> None:
        to_disk = dict(cfg)
        plain_key = str(to_disk.pop("lims_api_key", "") or "").strip()
        if plain_key:
            to_disk["lims_api_key_enc"] = encrypt_secret(plain_key, self.base_dir)
        else:
            to_disk.pop("lims_api_key_enc", None)
        self.filepath.write_text(json.dumps(to_disk, indent=4), encoding="utf-8")


class AsyncTaskThread(QThread):
    """Runs a short blocking HTTP call off the Qt main thread."""

    finished_signal = Signal(object)

    def __init__(self, fn):
        super().__init__()
        self._fn = fn

    def run(self) -> None:
        try:
            res = self._fn()
        except Exception as exc:
            res = (False, str(exc), 0)
        self.finished_signal.emit(res)


class SettingsDialog(QDialog):
    """Configuration dialog for LIMS URL, API Key, TCP Port, and Auto-Sync."""

    def __init__(self, config_mgr: ConfigManager, parent=None):
        super().__init__(parent)
        self.config_mgr = config_mgr
        self.cfg = self.config_mgr.load_config()
        self._active_task: AsyncTaskThread | None = None

        self.setWindowTitle("EM200 Bridge Settings")
        self.setMinimumWidth(500)
        self._build_ui()

    def _build_ui(self) -> None:
        layout = QVBoxLayout(self)

        # ASTM Server Group
        tcp_group = QGroupBox("ASTM E1394-97 TCP Server")
        tcp_form = QFormLayout(tcp_group)

        self.ip_edit = QLineEdit(str(self.cfg.get("tcp_ip", "0.0.0.0")))
        self.port_spin = QSpinBox()
        self.port_spin.setRange(1, 65535)
        self.port_spin.setValue(int(self.cfg.get("tcp_port", 12377)))

        tcp_form.addRow("Bind IP Address:", self.ip_edit)
        tcp_form.addRow("Listen Port (default 12377):", self.port_spin)
        layout.addWidget(tcp_group)

        # LIMS Group
        lims_group = QGroupBox("Labora+ LIMS Connection")
        lims_form = QFormLayout(lims_group)

        self.lims_enabled_chk = QCheckBox("Enable LIMS Integration")
        self.lims_enabled_chk.setChecked(bool(self.cfg.get("lims_enabled", True)))
        lims_form.addRow(self.lims_enabled_chk)

        self.lims_url_edit = QLineEdit(str(self.cfg.get("lims_url", "")))
        self.lims_url_edit.setPlaceholderText("https://your-lims-server.example.com or http://127.0.0.1:5000")
        lims_form.addRow("LIMS Server URL:", self.lims_url_edit)

        key_row = QHBoxLayout()
        self.api_key_edit = QLineEdit(str(self.cfg.get("lims_api_key", "")))
        self.api_key_edit.setEchoMode(QLineEdit.Password)
        self.show_key_btn = QPushButton("Show")
        self.show_key_btn.setCheckable(True)
        self.show_key_btn.toggled.connect(self._toggle_key_visibility)
        key_row.addWidget(self.api_key_edit)
        key_row.addWidget(self.show_key_btn)
        lims_form.addRow("LIS API Key:", key_row)

        self.auto_sync_chk = QCheckBox("Auto-Sync results to LIMS when received from EM200")
        self.auto_sync_chk.setChecked(bool(self.cfg.get("lims_auto_sync", True)))
        lims_form.addRow(self.auto_sync_chk)

        self.retry_spin = QSpinBox()
        self.retry_spin.setRange(5, 300)
        self.retry_spin.setSuffix(" sec")
        self.retry_spin.setValue(int(self.cfg.get("retry_interval_sec", 15)))
        lims_form.addRow("Offline Retry Interval:", self.retry_spin)

        ping_row = QHBoxLayout()
        self.test_ping_btn = QPushButton("Test LIMS Connection")
        self.test_ping_btn.clicked.connect(self._test_ping)
        self.ping_status_lbl = QLabel("")
        ping_row.addWidget(self.test_ping_btn)
        ping_row.addWidget(self.ping_status_lbl, 1)
        lims_form.addRow("", ping_row)

        layout.addWidget(lims_group)

        # Dialog Buttons
        btn_row = QHBoxLayout()
        btn_row.addStretch()
        cancel_btn = QPushButton("Cancel")
        cancel_btn.clicked.connect(self.reject)
        save_btn = QPushButton("Save Settings")
        save_btn.setObjectName("primary_btn")
        save_btn.clicked.connect(self._save)
        btn_row.addWidget(cancel_btn)
        btn_row.addWidget(save_btn)
        layout.addLayout(btn_row)

    def _toggle_key_visibility(self, checked: bool) -> None:
        self.api_key_edit.setEchoMode(QLineEdit.Normal if checked else QLineEdit.Password)
        self.show_key_btn.setText("Hide" if checked else "Show")

    def _test_ping(self) -> None:
        url = self.lims_url_edit.text().strip()
        key = self.api_key_edit.text().strip()
        if not url:
            self.ping_status_lbl.setText("Enter LIMS URL first.")
            return
        self.test_ping_btn.setEnabled(False)
        self.ping_status_lbl.setText("Pinging...")

        def _do():
            return LimsClient(url, key, timeout=10.0).ping()

        self._active_task = AsyncTaskThread(_do)
        self._active_task.finished_signal.connect(self._on_ping_done)
        self._active_task.start()

    def _on_ping_done(self, result) -> None:
        ok, data, _ = result
        self.test_ping_btn.setEnabled(True)
        if ok:
            service = data.get("service", "LIMS OK") if isinstance(data, dict) else "Connected"
            self.ping_status_lbl.setStyleSheet("color: #27ae60; font-weight: bold;")
            self.ping_status_lbl.setText(f"OK: {service}")
        else:
            self.ping_status_lbl.setStyleSheet("color: #c0392b; font-weight: bold;")
            self.ping_status_lbl.setText(f"Failed: {data}")

    def _save(self) -> None:
        new_cfg = {
            "tcp_ip": self.ip_edit.text().strip() or "0.0.0.0",
            "tcp_port": int(self.port_spin.value()),
            "lims_enabled": bool(self.lims_enabled_chk.isChecked()),
            "lims_url": self.lims_url_edit.text().strip().rstrip("/"),
            "lims_api_key": self.api_key_edit.text().strip(),
            "lims_auto_sync": bool(self.auto_sync_chk.isChecked()),
            "retry_interval_sec": int(self.retry_spin.value()),
        }
        self.config_mgr.save_config(new_cfg)
        self.accept()

    def closeEvent(self, event) -> None:
        if self._active_task and self._active_task.isRunning():
            self._active_task.wait(2000)
        super().closeEvent(event)


class MainWindow(QMainWindow):
    """Main desktop window for Erba EM200 ASTM Server & Labora+ LIMS Sync."""

    def __init__(self):
        super().__init__()
        self.config_mgr = ConfigManager()
        self.cfg = self.config_mgr.load_config()
        self.db = DatabaseManager(str(app_base_dir() / "em200_records.db"))

        self.tcp_server: AstmTcpServerThread | None = None
        self.sync_worker: LimsSyncWorker | None = None
        self._bg_tasks: list[AsyncTaskThread] = []
        self._selected_record_id: int | None = None
        self._last_lookup_data: dict | None = None

        self.setWindowTitle("Erba EM200 Biochemistry — Labora+ LIMS Bridge")
        icon_file = resource_path("assets/icons/em200_logo.ico")
        if os.path.exists(icon_file):
            self.setWindowIcon(QIcon(icon_file))
        self.resize(1340, 840)

        self._search_timer = QTimer(self)
        self._search_timer.setSingleShot(True)
        self._search_timer.setInterval(200)
        self._search_timer.timeout.connect(self._refresh_records_table)

        self._sync_refresh_timer = QTimer(self)
        self._sync_refresh_timer.setSingleShot(True)
        self._sync_refresh_timer.setInterval(250)
        self._sync_refresh_timer.timeout.connect(self._on_coalesced_sync_refresh)

        self._build_ui()
        QTimer.singleShot(0, self._post_show_init)

    def _post_show_init(self) -> None:
        self._start_services()
        self._refresh_records_table()
        self._ping_lims_async()

    def _build_ui(self) -> None:
        central = QWidget()
        self.setCentralWidget(central)
        root = QVBoxLayout(central)
        root.setContentsMargins(14, 12, 14, 12)
        root.setSpacing(10)

        # ---- Top Brand & Status Banner ----
        brand_row = QHBoxLayout()
        brand_row.setSpacing(10)
        logo_lbl = QLabel()
        png_file = resource_path("assets/icons/em200_logo.png")
        if os.path.exists(png_file):
            logo_lbl.setPixmap(QPixmap(png_file).scaled(34, 34, Qt.KeepAspectRatio, Qt.SmoothTransformation))
        brand_row.addWidget(logo_lbl)

        title_col = QVBoxLayout()
        title_col.setSpacing(1)
        app_title = QLabel("Erba EM200 Biochemistry — Labora+ LIMS Bridge")
        app_title.setStyleSheet("font-size: 12.5pt; font-weight: 800; color: #0e5a8a;")
        app_sub = QLabel("ASTM E1394-97 TCP Listener • Automated Sample Consolidation & LIMS Outbox")
        app_sub.setStyleSheet("font-size: 8.5pt; font-weight: 500; color: #64748b;")
        title_col.addWidget(app_title)
        title_col.addWidget(app_sub)
        brand_row.addLayout(title_col)
        brand_row.addStretch()
        root.addLayout(brand_row)

        # ---- Top Status & Toolbar ----
        header = QGroupBox("Analyzer & LIMS Status")
        header_layout = QHBoxLayout(header)

        self.tcp_status_lbl = QLabel("TCP: Starting...")
        self.client_status_lbl = QLabel("EM200: Waiting")
        self.lims_status_lbl = QLabel("LIMS: Checking...")
        self.queue_counts_lbl = QLabel("Queue: 0 Pending | 0 Synced | 0 Failed")

        for lbl in (self.tcp_status_lbl, self.client_status_lbl, self.lims_status_lbl, self.queue_counts_lbl):
            lbl.setStyleSheet(
                "background: #f4f6f9; border: 1px solid #dcdde1; border-radius: 4px; padding: 4px 10px;"
            )
            header_layout.addWidget(lbl)

        header_layout.addStretch()

        self.ping_btn = QPushButton("Ping LIMS")
        self.ping_btn.clicked.connect(self._ping_lims_async)
        self.sync_all_btn = QPushButton("Sync Pending Now")
        self.sync_all_btn.setObjectName("success_btn")
        self.sync_all_btn.clicked.connect(self._trigger_sync_now)
        self.restart_srv_btn = QPushButton("Restart TCP Server")
        self.restart_srv_btn.clicked.connect(self._restart_tcp_server)
        self.settings_btn = QPushButton("Settings")
        self.settings_btn.setObjectName("primary_btn")
        self.settings_btn.clicked.connect(self._open_settings)

        for btn in (self.ping_btn, self.sync_all_btn, self.restart_srv_btn, self.settings_btn):
            header_layout.addWidget(btn)

        root.addWidget(header)

        # ---- Main Horizontal Splitter ----
        splitter = QSplitter(Qt.Horizontal)
        root.addWidget(splitter, 1)

        # Left Panel: Local SQLite Records
        left_widget = QWidget()
        left_layout = QVBoxLayout(left_widget)
        left_layout.setContentsMargins(0, 0, 0, 0)

        records_group = QGroupBox("Received EM200 Samples (Local SQLite)")
        rec_v = QVBoxLayout(records_group)

        filter_row = QHBoxLayout()
        self.search_edit = QLineEdit()
        self.search_edit.setPlaceholderText("Search barcode, patient, or order no...")
        self.search_edit.textChanged.connect(lambda: self._search_timer.start())
        self.status_filter_cmb = QComboBox()
        self.status_filter_cmb.addItems(["ALL", "PENDING", "SYNCED", "FAILED"])
        self.status_filter_cmb.currentTextChanged.connect(self._refresh_records_table)
        self.refresh_btn = QPushButton("Refresh")
        self.refresh_btn.clicked.connect(self._refresh_records_table)

        filter_row.addWidget(self.search_edit, 1)
        filter_row.addWidget(self.status_filter_cmb)
        filter_row.addWidget(self.refresh_btn)
        rec_v.addLayout(filter_row)

        self.records_table = QTableWidget(0, 7)
        self.records_table.setHorizontalHeaderLabels(
            ["ID", "Processed (Machine)", "Barcode", "Patient", "Tests", "LIMS Order", "Status"]
        )
        self.records_table.setSelectionBehavior(QTableWidget.SelectRows)
        self.records_table.setSelectionMode(QTableWidget.SingleSelection)
        self.records_table.setEditTriggers(QTableWidget.NoEditTriggers)
        self.records_table.setAlternatingRowColors(True)
        self.records_table.verticalHeader().setVisible(False)
        self.records_table.verticalHeader().setDefaultSectionSize(28)
        self.records_table.horizontalHeader().setSectionResizeMode(QHeaderView.Interactive)
        self.records_table.horizontalHeader().setStretchLastSection(True)
        self.records_table.setColumnWidth(0, 48)
        self.records_table.setColumnWidth(1, 145)
        self.records_table.setColumnWidth(2, 118)
        self.records_table.setColumnWidth(3, 130)
        self.records_table.setColumnWidth(4, 52)
        self.records_table.setColumnWidth(5, 84)
        self.records_table.itemSelectionChanged.connect(self._on_record_selected)
        rec_v.addWidget(self.records_table, 1)

        rec_actions = QHBoxLayout()
        self.simulate_btn = QPushButton("Simulate Sample")
        self.simulate_btn.setToolTip("Insert a sample EM200 ASTM panel locally to test parsing & sync")
        self.simulate_btn.clicked.connect(self._simulate_sample)
        self.import_log_btn = QPushButton("Import Log File")
        self.import_log_btn.setToolTip("Load a real EM200/EM360 communication log file to replay all tests")
        self.import_log_btn.clicked.connect(self._import_log_file)
        self.delete_btn = QPushButton("Delete Selected")
        self.delete_btn.setObjectName("danger_btn")
        self.delete_btn.clicked.connect(self._delete_selected_record)
        rec_actions.addWidget(self.simulate_btn)
        rec_actions.addWidget(self.import_log_btn)
        rec_actions.addStretch()
        rec_actions.addWidget(self.delete_btn)
        rec_v.addLayout(rec_actions)

        left_layout.addWidget(records_group)
        splitter.addWidget(left_widget)

        # Right Panel: LIMS Lookup + Tabs (Results / Live Log / Raw ASTM)
        right_widget = QWidget()
        right_layout = QVBoxLayout(right_widget)
        right_layout.setContentsMargins(0, 0, 0, 0)

        # LIMS Lookup Card
        lookup_group = QGroupBox("LIMS Patient / Sample Lookup (/api/lis/em200-lookup)")
        lookup_v = QVBoxLayout(lookup_group)

        lookup_row = QHBoxLayout()
        self.lookup_edit = QLineEdit()
        self.lookup_edit.setPlaceholderText("Enter Tube Barcode, Order No, or Patient ID...")
        self.lookup_edit.returnPressed.connect(self._lookup_in_lims)
        self.lookup_btn = QPushButton("Lookup in LIMS")
        self.lookup_btn.setObjectName("primary_btn")
        self.lookup_btn.clicked.connect(self._lookup_in_lims)
        self.bind_btn = QPushButton("Bind to Selected Record")
        self.bind_btn.setEnabled(False)
        self.bind_btn.clicked.connect(self._bind_lookup_to_record)
        lookup_row.addWidget(self.lookup_edit, 1)
        lookup_row.addWidget(self.lookup_btn)
        lookup_row.addWidget(self.bind_btn)
        lookup_v.addLayout(lookup_row)

        self.lookup_info_lbl = QLabel("Select a record or search LIMS by barcode / order no / patient ID.")
        self.lookup_info_lbl.setWordWrap(True)
        self.lookup_info_lbl.setStyleSheet("color: #576574; font-weight: normal;")
        lookup_v.addWidget(self.lookup_info_lbl)
        right_layout.addWidget(lookup_group)

        # Tabs
        self.tabs = QTabWidget()

        # Tab 1: Parsed Results
        results_tab = QWidget()
        res_v = QVBoxLayout(results_tab)

        self.record_meta_lbl = QLabel("No record selected.")
        self.record_meta_lbl.setWordWrap(True)
        res_v.addWidget(self.record_meta_lbl)

        self.results_table = QTableWidget(0, 9)
        self.results_table.setHorizontalHeaderLabels(
            ["Code", "Test Name", "Value", "Unit", "Ref Range", "Flag", "LIMS Mapping", "Processed At", "Comment"]
        )
        self.results_table.setEditTriggers(QTableWidget.NoEditTriggers)
        self.results_table.setAlternatingRowColors(True)
        self.results_table.verticalHeader().setVisible(False)
        self.results_table.verticalHeader().setDefaultSectionSize(28)
        self.results_table.horizontalHeader().setSectionResizeMode(QHeaderView.Stretch)
        self.results_table.horizontalHeader().setSectionResizeMode(0, QHeaderView.ResizeToContents)
        self.results_table.horizontalHeader().setSectionResizeMode(2, QHeaderView.ResizeToContents)
        self.results_table.horizontalHeader().setSectionResizeMode(3, QHeaderView.ResizeToContents)
        self.results_table.horizontalHeader().setSectionResizeMode(5, QHeaderView.ResizeToContents)
        self.results_table.horizontalHeader().setSectionResizeMode(6, QHeaderView.ResizeToContents)
        self.results_table.horizontalHeader().setSectionResizeMode(7, QHeaderView.ResizeToContents)
        res_v.addWidget(self.results_table, 1)

        push_row = QHBoxLayout()
        self.sync_detail_lbl = QLabel("")
        self.sync_detail_lbl.setWordWrap(True)
        self.push_now_btn = QPushButton("Push to LIMS Now")
        self.push_now_btn.setObjectName("success_btn")
        self.push_now_btn.setEnabled(False)
        self.push_now_btn.clicked.connect(self._push_selected_now)
        self.requeue_btn = QPushButton("Queue for Auto-Retry")
        self.requeue_btn.setEnabled(False)
        self.requeue_btn.clicked.connect(self._requeue_selected)
        push_row.addWidget(self.sync_detail_lbl, 1)
        push_row.addWidget(self.requeue_btn)
        push_row.addWidget(self.push_now_btn)
        res_v.addLayout(push_row)

        self.tabs.addTab(results_tab, "Test Results (Sample)")

        # Tab 2: All Incoming Tests Feed (across all patients/barcodes)
        all_tests_tab = QWidget()
        all_v = QVBoxLayout(all_tests_tab)
        self.all_tests_table = QTableWidget(0, 8)
        self.all_tests_table.setHorizontalHeaderLabels(
            ["Processed (Machine)", "Barcode", "Patient", "Code", "Value", "Unit", "Flag", "LIMS Status"]
        )
        self.all_tests_table.setEditTriggers(QTableWidget.NoEditTriggers)
        self.all_tests_table.setAlternatingRowColors(True)
        self.all_tests_table.verticalHeader().setVisible(False)
        self.all_tests_table.verticalHeader().setDefaultSectionSize(28)
        self.all_tests_table.horizontalHeader().setSectionResizeMode(QHeaderView.Interactive)
        self.all_tests_table.horizontalHeader().setStretchLastSection(True)
        self.all_tests_table.setColumnWidth(0, 145)
        self.all_tests_table.setColumnWidth(1, 115)
        self.all_tests_table.setColumnWidth(2, 130)
        self.all_tests_table.setColumnWidth(3, 72)
        self.all_tests_table.setColumnWidth(4, 72)
        self.all_tests_table.setColumnWidth(5, 65)
        self.all_tests_table.setColumnWidth(6, 48)
        all_v.addWidget(self.all_tests_table, 1)
        self.tabs.addTab(all_tests_tab, "All Incoming Tests")
        self.tabs.currentChanged.connect(self._on_tab_changed)

        # Tab 3: Live Raw Log Viewer
        log_tab = QWidget()
        log_v = QVBoxLayout(log_tab)
        log_controls = QHBoxLayout()
        self.autoscroll_chk = QCheckBox("Auto-scroll")
        self.autoscroll_chk.setChecked(True)
        clear_log_btn = QPushButton("Clear Log")
        clear_log_btn.clicked.connect(lambda: self.live_log_edit.clear())
        log_controls.addWidget(self.autoscroll_chk)
        log_controls.addStretch()
        log_controls.addWidget(clear_log_btn)
        log_v.addLayout(log_controls)

        self.live_log_edit = QPlainTextEdit()
        self.live_log_edit.setReadOnly(True)
        self.live_log_edit.setMaximumBlockCount(1000)
        self.live_log_edit.setFont(QFont("Consolas", 9))
        log_v.addWidget(self.live_log_edit, 1)
        self.tabs.addTab(log_tab, "Live ASTM Log")

        # Tab 3: Raw ASTM Message
        raw_tab = QWidget()
        raw_v = QVBoxLayout(raw_tab)
        self.raw_astm_edit = QPlainTextEdit()
        self.raw_astm_edit.setReadOnly(True)
        self.raw_astm_edit.setFont(QFont("Consolas", 9))
        raw_v.addWidget(self.raw_astm_edit, 1)
        self.tabs.addTab(raw_tab, "Raw ASTM Frame")

        right_layout.addWidget(self.tabs, 1)
        splitter.addWidget(right_widget)
        splitter.setSizes([540, 740])

    # ---- Services Lifecycle ----

    def _start_services(self) -> None:
        self._start_tcp_server()
        self._start_sync_worker()

    def _start_tcp_server(self) -> None:
        if self.tcp_server and self.tcp_server.isRunning():
            self.tcp_server.stop()
            self.tcp_server.wait(2000)

        ip = str(self.cfg.get("tcp_ip", "0.0.0.0"))
        port = int(self.cfg.get("tcp_port", 12377))
        self.tcp_server = AstmTcpServerThread(host=ip, port=port)
        self.tcp_server.status_changed.connect(self._on_tcp_status)
        self.tcp_server.client_connected.connect(self._on_client_connected)
        self.tcp_server.log_message.connect(self._append_log)
        self.tcp_server.message_received.connect(self._on_astm_message_received)
        self.tcp_server.start()

    def _restart_tcp_server(self) -> None:
        self.cfg = self.config_mgr.load_config()
        self._start_tcp_server()

    def _start_sync_worker(self) -> None:
        if self.sync_worker and self.sync_worker.isRunning():
            self.sync_worker.stop()
            self.sync_worker.wait(2000)

        interval = float(self.cfg.get("retry_interval_sec", 15))
        self.sync_worker = LimsSyncWorker(
            self.config_mgr,
            db_path=str(self.db.db_path),
            poll_interval=interval,
        )
        self.sync_worker.sync_result_signal.connect(self._on_sync_result)
        self.sync_worker.connectivity_signal.connect(self._on_connectivity_update)
        self.sync_worker.start()

    # ---- Slots & Events ----

    def _append_log(self, level: str, msg: str) -> None:
        ts = datetime.now().strftime("%H:%M:%S")
        self.live_log_edit.appendPlainText(f"[{ts}] [{level}] {msg}")
        if self.autoscroll_chk.isChecked():
            sb = self.live_log_edit.verticalScrollBar()
            sb.setValue(sb.maximum())

    def _on_tcp_status(self, text: str) -> None:
        self.tcp_status_lbl.setText(f"TCP: {text}")

    def _on_client_connected(self, connected: bool, peer: str) -> None:
        if connected:
            self.client_status_lbl.setText(f"EM200: Connected ({peer})")
            self.client_status_lbl.setStyleSheet(
                "background: #e8f8f5; color: #1e8449; border: 1px solid #a3e4d7; border-radius: 4px; padding: 4px 10px;"
            )
        else:
            self.client_status_lbl.setText("EM200: Waiting")
            self.client_status_lbl.setStyleSheet(
                "background: #f4f6f9; color: #34495e; border: 1px solid #dcdde1; border-radius: 4px; padding: 4px 10px;"
            )

    def _on_connectivity_update(self, online: bool, detail: str) -> None:
        if not self.cfg.get("lims_enabled", True):
            self.lims_status_lbl.setText("LIMS: Disabled")
            return
        if online:
            self.lims_status_lbl.setText("LIMS: Online")
            self.lims_status_lbl.setStyleSheet(
                "background: #e8f8f5; color: #1e8449; border: 1px solid #a3e4d7; border-radius: 4px; padding: 4px 10px;"
            )
        else:
            self.lims_status_lbl.setText("LIMS: Offline (Queued)")
            self.lims_status_lbl.setToolTip(detail)
            self.lims_status_lbl.setStyleSheet(
                "background: #fdedec; color: #c0392b; border: 1px solid #f5b7b1; border-radius: 4px; padding: 4px 10px;"
            )

    def _on_astm_message_received(self, raw_astm: str) -> None:
        parsed = parse_astm_message(raw_astm)
        rec_id = self.db.add_record(parsed, sync_status="PENDING")
        self._append_log(
            "INFO",
            f"Saved EM200 record #{rec_id} (Barcode={parsed.sample_barcode or '-'}, Results={len(parsed.results)})",
        )
        self._refresh_records_table(select_id=rec_id)

        if self.cfg.get("lims_enabled", True) and self.cfg.get("lims_auto_sync", True):
            if self.sync_worker:
                self.sync_worker.trigger_sync()

    def _on_sync_result(self, rec_id: int, ok: bool, msg: str, patient_id: str, order_no: str) -> None:
        level = "INFO" if ok else "WARN"
        self._append_log(level, f"Record #{rec_id} LIMS sync {'OK' if ok else 'FAILED'}: {msg}")
        self._sync_refresh_timer.start()

    def _on_coalesced_sync_refresh(self) -> None:
        self._refresh_records_table(select_id=self._selected_record_id)
        if self._selected_record_id is not None:
            self._load_record_details(self._selected_record_id)

    def _on_tab_changed(self, idx: int) -> None:
        if idx == 1:
            self._refresh_all_tests_table()

    # ---- Records Table & Details ----

    def _refresh_records_table(self, select_id: int | None = None) -> None:
        counts = self.db.get_counts()
        self.queue_counts_lbl.setText(
            f"Queue: {counts['PENDING']} Pending | {counts['SYNCED']} Synced | {counts['FAILED']} Failed"
        )

        rows = self.db.get_recent_records(
            limit=200,
            search=self.search_edit.text(),
            status_filter=self.status_filter_cmb.currentText(),
        )
        target_row = -1
        self.records_table.setUpdatesEnabled(False)
        self.records_table.blockSignals(True)
        try:
            self.records_table.setRowCount(len(rows))
            for idx, row in enumerate(rows):
                rec_id = int(row["id"])
                if select_id is not None and rec_id == select_id:
                    target_row = idx

                try:
                    res_count = len(json.loads(row["results_json"] or "[]"))
                except Exception:
                    res_count = 0

                status = (row["sync_status"] or "PENDING").upper()
                processed_dt = (row["header_timestamp"] or row["created_at"] or "").strip()
                items = [
                    QTableWidgetItem(str(rec_id)),
                    QTableWidgetItem(processed_dt or "-"),
                    QTableWidgetItem(row["sample_barcode"] or "-"),
                    QTableWidgetItem(row["patient_name"] or row["lims_patient_id"] or "-"),
                    QTableWidgetItem(str(res_count)),
                    QTableWidgetItem(row["lims_order_no"] or "-"),
                    QTableWidgetItem(status),
                ]

                status_item = items[6]
                if status == "SYNCED":
                    status_item.setForeground(QColor("#1e8449"))
                elif status == "FAILED":
                    status_item.setForeground(QColor("#c0392b"))
                else:
                    status_item.setForeground(QColor("#d35400"))

                for col, item in enumerate(items):
                    self.records_table.setItem(idx, col, item)

            if target_row >= 0:
                self.records_table.selectRow(target_row)
        finally:
            self.records_table.blockSignals(False)
            self.records_table.setUpdatesEnabled(True)

        if self.tabs.currentIndex() == 1:
            self._refresh_all_tests_table()

    def _refresh_all_tests_table(self) -> None:
        events = self.db.get_recent_test_events(limit=500, search=self.search_edit.text())
        self.all_tests_table.setUpdatesEnabled(False)
        self.all_tests_table.blockSignals(True)
        try:
            self.all_tests_table.setRowCount(len(events))
            for idx, ev in enumerate(events):
                flag = str(ev["flag"] or "")
                lims_st = str(ev["lims_status"] or "PENDING").upper()
                processed_dt = (ev["result_timestamp"] or ev["received_at"] or "").strip()
                vals = [
                    processed_dt or "-",
                    ev["sample_barcode"] or "-",
                    ev["patient_name"] or "-",
                    ev["test_code"] or "",
                    ev["value"] or "",
                    ev["unit"] or "",
                    flag,
                    lims_st,
                ]
                for col, val in enumerate(vals):
                    item = QTableWidgetItem(str(val))
                    if col in (4, 6) and flag.upper() in ("H", "HH", "HI"):
                        item.setForeground(QColor("#c0392b"))
                    elif col in (4, 6) and flag.upper() in ("L", "LL", "LO"):
                        item.setForeground(QColor("#2980b9"))
                    if col == 7:
                        if lims_st in ("UPDATED", "SYNCED"):
                            item.setForeground(QColor("#1e8449"))
                        elif lims_st in ("UNMAPPED", "FAILED"):
                            item.setForeground(QColor("#c0392b"))
                        else:
                            item.setForeground(QColor("#d35400"))
                    self.all_tests_table.setItem(idx, col, item)
        finally:
            self.all_tests_table.blockSignals(False)
            self.all_tests_table.setUpdatesEnabled(True)

    def _on_record_selected(self) -> None:
        sel = self.records_table.selectedItems()
        if not sel:
            self._selected_record_id = None
            self.push_now_btn.setEnabled(False)
            self.requeue_btn.setEnabled(False)
            self.bind_btn.setEnabled(False)
            return
        rec_id = int(self.records_table.item(sel[0].row(), 0).text())
        self._selected_record_id = rec_id
        self._load_record_details(rec_id)

    def _load_record_details(self, rec_id: int) -> None:
        row = self.db.get_record(rec_id)
        if not row:
            return

        self.push_now_btn.setEnabled(True)
        self.requeue_btn.setEnabled(True)
        self.bind_btn.setEnabled(self._last_lookup_data is not None)

        barcode = row["sample_barcode"] or "-"
        if barcode != "-" and not self.lookup_edit.text().strip():
            self.lookup_edit.setText(barcode)

        processed_dt = (row["header_timestamp"] or row["created_at"] or "-").strip()
        self.record_meta_lbl.setText(
            f"Record #{rec_id}  |  Processed: {processed_dt}  |  Barcode: {barcode}  |  "
            f"Patient: {row['patient_name'] or '-'}  |  Sample: {row['sample_type'] or '-'}  "
            f"|  LIMS Patient: {row['lims_patient_id'] or '-'}  |  Order: {row['lims_order_no'] or '-'}"
        )

        updated_keys = set()
        unmapped_keys = set()
        skipped_keys = set()
        if row["lims_response_json"]:
            try:
                resp_obj = json.loads(row["lims_response_json"])
                res_obj = resp_obj.get("result") or {}
                updated_keys = {str(u.get("erba_key") or "").upper() for u in (res_obj.get("updated_subtests") or [])}
                unmapped_keys = {str(k).upper() for k in (res_obj.get("unmapped_keys") or [])}
                skipped_keys = {str(s.get("erba_key") or "").upper() for s in (res_obj.get("skipped_verified") or [])}
            except Exception:
                pass

        status = row["sync_status"] or "PENDING"
        results = json.loads(row["results_json"] or "[]")
        self.results_table.setRowCount(len(results))
        for idx, r in enumerate(results):
            code = str(r.get("test_code") or "")
            code_up = code.upper()
            if code_up in updated_keys:
                map_status = "UPDATED"
            elif code_up in skipped_keys:
                map_status = "VERIFIED"
            elif code_up in unmapped_keys:
                map_status = "UNMAPPED"
            elif status == "SYNCED":
                map_status = "SYNCED"
            elif status == "FAILED":
                map_status = "FAILED"
            else:
                map_status = "PENDING"

            flag = str(r.get("flag") or r.get("abnormal") or "")
            vals = [
                code,
                r.get("test_name", ""),
                r.get("value", ""),
                r.get("unit", ""),
                r.get("ref_range", ""),
                flag,
                map_status,
                r.get("timestamp", "") or processed_dt,
                r.get("comment", ""),
            ]
            for col, val in enumerate(vals):
                item = QTableWidgetItem(str(val))
                if col in (2, 5) and flag.upper() in ("H", "HH", "HI"):
                    item.setForeground(QColor("#c0392b"))
                elif col in (2, 5) and flag.upper() in ("L", "LL", "LO"):
                    item.setForeground(QColor("#2980b9"))
                if col == 6:
                    if map_status in ("UPDATED", "SYNCED"):
                        item.setForeground(QColor("#1e8449"))
                    elif map_status in ("UNMAPPED", "FAILED"):
                        item.setForeground(QColor("#c0392b"))
                    else:
                        item.setForeground(QColor("#d35400"))
                self.results_table.setItem(idx, col, item)

        self.raw_astm_edit.setPlainText((row["raw_astm"] or "").replace("\r", "\n"))

        status = row["sync_status"] or "PENDING"
        err = row["sync_error"] or ""
        synced_at = row["synced_at"] or ""
        if status == "SYNCED":
            self.sync_detail_lbl.setStyleSheet("color: #1e8449;")
            self.sync_detail_lbl.setText(f"Synced at {synced_at} (Order {row['lims_order_no']})")
        elif status == "FAILED":
            self.sync_detail_lbl.setStyleSheet("color: #c0392b;")
            self.sync_detail_lbl.setText(f"Sync failed: {err}")
        else:
            self.sync_detail_lbl.setStyleSheet("color: #d35400;")
            self.sync_detail_lbl.setText("Pending LIMS sync...")

    # ---- LIMS Actions ----

    def _run_bg(self, fn, callback) -> None:
        task = AsyncTaskThread(fn)
        self._bg_tasks.append(task)

        def _done(res):
            if task in self._bg_tasks:
                self._bg_tasks.remove(task)
            callback(res)

        task.finished_signal.connect(_done)
        task.start()

    def _ping_lims_async(self) -> None:
        self.cfg = self.config_mgr.load_config()
        if not self.cfg.get("lims_enabled", True):
            self._on_connectivity_update(False, "Disabled")
            return
        url = self.cfg.get("lims_url", "")
        key = self.cfg.get("lims_api_key", "")
        self.ping_btn.setEnabled(False)

        def _do():
            return LimsClient(url, key, timeout=10.0).ping()

        def _done(res):
            ok, data, _ = res
            self.ping_btn.setEnabled(True)
            self._on_connectivity_update(ok, str(data))

        self._run_bg(_do, _done)

    def _lookup_in_lims(self) -> None:
        query = self.lookup_edit.text().strip()
        if not query:
            QMessageBox.warning(self, "Lookup", "Enter a Barcode, Order No, or Patient ID.")
            return
        self.cfg = self.config_mgr.load_config()
        url = self.cfg.get("lims_url", "")
        key = self.cfg.get("lims_api_key", "")
        self.lookup_btn.setEnabled(False)
        self.lookup_info_lbl.setText("Searching LIMS...")

        def _do():
            return LimsClient(url, key, timeout=12.0).lookup_em200(query)

        def _done(res):
            ok, data, _ = res
            self.lookup_btn.setEnabled(True)
            if ok and isinstance(data, dict):
                self._last_lookup_data = data
                p = data.get("patient") or {}
                o = data.get("order") or {}
                codes = data.get("em200_test_codes") or []
                has_em200 = data.get("has_em200_item", False)
                self.lookup_info_lbl.setStyleSheet("color: #1e8449; font-weight: 600;")
                self.lookup_info_lbl.setText(
                    f"Patient: {p.get('name', '-')} ({p.get('patientId', '-')})  |  "
                    f"Order: {o.get('order_no', '-')}  |  "
                    f"EM200 Eligible: {'Yes' if has_em200 else 'No'}  |  "
                    f"Codes: {', '.join(codes) if codes else 'None'}"
                )
                self.bind_btn.setEnabled(self._selected_record_id is not None)
            else:
                self._last_lookup_data = None
                self.bind_btn.setEnabled(False)
                self.lookup_info_lbl.setStyleSheet("color: #c0392b; font-weight: 600;")
                self.lookup_info_lbl.setText(f"Lookup failed: {data}")

        self._run_bg(_do, _done)

    def _bind_lookup_to_record(self) -> None:
        if not self._selected_record_id or not self._last_lookup_data:
            return
        rec_id = self._selected_record_id
        barcode = self.lookup_edit.text().strip()
        p = self._last_lookup_data.get("patient") or {}
        o = self._last_lookup_data.get("order") or {}
        pid = str(p.get("patientId") or "")
        order_no = str(o.get("order_no") or "")

        self.bind_btn.setEnabled(False)
        self.sync_detail_lbl.setText("Binding record...")

        def _do():
            self.db.bind_and_requeue_record(
                rec_id,
                sample_barcode=barcode,
                lims_patient_id=pid,
                lims_order_no=order_no,
            )
            return True

        def _done(_res):
            self.bind_btn.setEnabled(True)
            self._append_log("INFO", f"Bound record #{rec_id} -> Barcode={barcode}, Order={order_no or '-'}")
            self._refresh_records_table(select_id=rec_id)
            self._load_record_details(rec_id)
            if self.cfg.get("lims_enabled", True) and self.sync_worker:
                self.sync_worker.trigger_sync()

        self._run_bg(_do, _done)

    def _push_selected_now(self) -> None:
        if not self._selected_record_id:
            return
        rec_id = self._selected_record_id
        row = self.db.get_record(rec_id)
        if not row:
            return
        self.cfg = self.config_mgr.load_config()
        url = self.cfg.get("lims_url", "")
        key = self.cfg.get("lims_api_key", "")
        payload = build_em200_sync_payload(row)
        self.push_now_btn.setEnabled(False)
        self.sync_detail_lbl.setText("Pushing to LIMS...")

        def _do():
            return LimsClient(url, key, timeout=15.0).push_em200_results(payload)

        def _done(res):
            ok, data, status_code = res
            self.push_now_btn.setEnabled(True)
            if ok and isinstance(data, dict):
                res_obj = data.get("result", {})
                pid = str(res_obj.get("patient_id") or "")
                order_no = str(res_obj.get("order_no") or "")
                msg = str(data.get("message") or "Synced to LIMS.")
                self.db.update_sync_result(
                    rec_id,
                    "SYNCED",
                    lims_patient_id=pid,
                    lims_order_no=order_no,
                    sync_error="",
                    lims_response=data,
                    retryable=False,
                )
                self._append_log("INFO", f"Manual sync #{rec_id} OK: {msg}")
            else:
                is_retryable = status_code == 0 or status_code >= 500
                self.db.update_sync_result(
                    rec_id,
                    "FAILED",
                    sync_error=str(data),
                    retryable=is_retryable,
                )
                self._append_log("WARN", f"Manual sync #{rec_id} FAILED: {data}")
            self._refresh_records_table(select_id=rec_id)
            self._load_record_details(rec_id)

        self._run_bg(_do, _done)

    def _requeue_selected(self) -> None:
        if not self._selected_record_id:
            return
        self.db.mark_for_retry(self._selected_record_id)
        self._refresh_records_table(select_id=self._selected_record_id)
        self._load_record_details(self._selected_record_id)
        if self.sync_worker:
            self.sync_worker.trigger_sync()

    def _trigger_sync_now(self) -> None:
        if self.sync_worker:
            self.sync_worker.trigger_sync()
            self._append_log("INFO", "Triggered immediate LIMS queue flush.")

    def _delete_selected_record(self) -> None:
        if not self._selected_record_id:
            return
        ans = QMessageBox.question(
            self,
            "Delete Record",
            f"Delete local EM200 record #{self._selected_record_id}?",
        )
        if ans == QMessageBox.Yes:
            self.db.delete_record(self._selected_record_id)
            self._selected_record_id = None
            self.results_table.setRowCount(0)
            self.raw_astm_edit.clear()
            self._refresh_records_table()

    def _simulate_sample(self) -> None:
        sample_astm = (
            "H|`^&||||||||||P|E 1394-97|20261211141941\r"
            "P|1|0|||TEST PATIENT|||F||||||||0|0\r"
            "O|1|104043274326||^^^HA1cD`^^^MBG`^^^GLU`^^^CRENZ`^^^UREA`^^^ALBD`^^^ALPU`^^^BIDD`^^^BIT`^^^CA`^^^CHOL`^^^FED`^^^HDLC`^^^PRO`^^^SGOTD`^^^SGPTD`^^^TRIG`^^^UA`^^^UIBC|||||||||||SERUM\r"
            "R|1|^^^HA1cD|6.5|%|^DEFAULT|N|N|F||||20261211141941\r"
            "R|2|^^^MBG|140|%|^DEFAULT|N|N|F||||20261211141941\r"
            "R|3|^^^GLU|122.2|mg/dL|^70-110|H|H|F||||20261211141941\r"
            "R|4|^^^CRENZ|1.05|mg/dL|^0.6-1.3|N|N|F||||20261211141941\r"
            "R|5|^^^UREA|32.4|mg/dL|^15-45|N|N|F||||20261211141941\r"
            "R|6|^^^ALBD|4.00|g/dL|^3.5-5.2|N|N|F||||20261211141941\r"
            "R|7|^^^ALPU|117|U/L|^40-129|N|N|F||||20261211141941\r"
            "R|8|^^^BIDD|0.13|mg/dL|^0.0-0.2|N|N|F||||20261211141941\r"
            "R|9|^^^BIT|0.42|mg/dL|^0.1-1.2|N|N|F||||20261211141941\r"
            "R|10|^^^CA|9.0|mg/dL|^8.6-10.2|N|N|F||||20261211141941\r"
            "R|11|^^^CHOL|143|mg/dL|^0-200|N|N|F||||20261211141941\r"
            "R|12|^^^FED|36.4|ug/dL|^50-170|L|N|F||||20261211141941\r"
            "R|13|^^^HDLC|28.2|mg/dL|^40-60|L|N|F||||20261211141941\r"
            "R|14|^^^PRO|8.44|g/dL|^6.4-8.3|H|N|F||||20261211141941\r"
            "R|15|^^^SGOTD|23.3|U/L|^0-40|N|N|F||||20261211141941\r"
            "R|16|^^^SGPTD|17.5|U/L|^0-41|N|N|F||||20261211141941\r"
            "R|17|^^^TRIG|127.5|mg/dL|^0-150|N|N|F||||20261211141941\r"
            "R|18|^^^UA|4.9|mg/dL|^3.4-7.0|N|N|F||||20261211141941\r"
            "R|19|^^^UIBC|347.6|ug/dL|^110-370|N|N|F||||20261211141941\r"
            "L|1|N\r"
        )
        self._on_astm_message_received(sample_astm)

    def _import_log_file(self) -> None:
        filepath, _ = QFileDialog.getOpenFileName(
            self,
            "Import EM200 / EM360 ASTM Log File",
            str(app_base_dir()),
            "Log / Text Files (*.txt *.log);;All Files (*.*)",
        )
        if not filepath:
            return
        self.import_log_btn.setEnabled(False)

        def _do():
            try:
                text = Path(filepath).read_text(encoding="utf-8", errors="replace")
            except Exception as exc:
                return ("READ_ERR", str(exc), 0)

            messages = extract_astm_messages_from_log(text)
            if not messages:
                return ("EMPTY", "", 0)

            last_id = None
            for msg in messages:
                parsed = parse_astm_message(msg)
                if parsed.results or parsed.sample_barcode:
                    last_id = self.db.add_record(parsed, sync_status="PENDING")
            return ("OK", len(messages), last_id)

        def _done(res):
            self.import_log_btn.setEnabled(True)
            status_tag, val, last_id = res
            if status_tag == "READ_ERR":
                QMessageBox.critical(self, "Import Failed", f"Could not read file: {val}")
                return
            if status_tag == "EMPTY":
                QMessageBox.warning(self, "Import Log", "No ASTM H|...|L| messages found in the selected file.")
                return
            self._append_log("INFO", f"Imported {val} ASTM message(s) from {Path(filepath).name}.")
            self._refresh_records_table(select_id=last_id)
            if last_id is not None:
                self._load_record_details(last_id)
            if self.cfg.get("lims_enabled", True) and self.cfg.get("lims_auto_sync", True):
                if self.sync_worker:
                    self.sync_worker.trigger_sync()

        self._run_bg(_do, _done)

    def _open_settings(self) -> None:
        old_ip = self.cfg.get("tcp_ip")
        old_port = self.cfg.get("tcp_port")
        dlg = SettingsDialog(self.config_mgr, self)
        if dlg.exec() == QDialog.Accepted:
            self.cfg = self.config_mgr.load_config()
            if self.cfg.get("tcp_ip") != old_ip or self.cfg.get("tcp_port") != old_port:
                self._start_tcp_server()
            self._start_sync_worker()
            self._ping_lims_async()

    def closeEvent(self, event) -> None:
        if self.tcp_server and self.tcp_server.isRunning():
            self.tcp_server.stop()
            self.tcp_server.wait(2000)
        if self.sync_worker and self.sync_worker.isRunning():
            self.sync_worker.stop()
            self.sync_worker.wait(2000)
        for task in list(self._bg_tasks):
            if task.isRunning():
                task.wait(2000)
        super().closeEvent(event)


def main() -> None:
    app = QApplication(sys.argv)
    app.setStyle("Fusion")
    app.setStyleSheet(GLOBAL_STYLE)
    icon_file = resource_path("assets/icons/em200_logo.ico")
    if os.path.exists(icon_file):
        app.setWindowIcon(QIcon(icon_file))
    win = MainWindow()
    win.show()
    sys.exit(app.exec())


if __name__ == "__main__":
    main()
