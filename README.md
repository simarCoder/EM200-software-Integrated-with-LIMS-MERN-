# Erba EM200 Biochemistry — Labora+ LIMS Bridge

[![Python](https://img.shields.io/badge/Python-3.10%2B-3776AB?logo=python&logoColor=white)](https://www.python.org/)
[![PySide6](https://img.shields.io/badge/GUI-PySide6%20(Qt)-41CD52?logo=qt&logoColor=white)](https://doc.qt.io/qtforpython-6/)
[![Protocol](https://img.shields.io/badge/Protocol-ASTM%20E1394--97%20TCP-0ea5e9)](https://en.wikipedia.org/wiki/ASTM_E1394)
[![Live LIMS](https://img.shields.io/badge/Connected%20LIMS-laboralims.vercel.app-0d9488?logo=vercel&logoColor=white)](https://laboralims.vercel.app)

A fast, lightweight Windows desktop application (**Python, PySide6, TCP Sockets, SQLite3 WAL**) that connects **Erba EM200 / EM360** biochemistry analyzers to **[Labora+ LIMS](https://laboralims.vercel.app)** ([Repo](https://github.com/simarCoder/LIMS-Mern-Stack)). It listens for analyzer results over TCP using the **ASTM E1394-97** protocol, stores every sample safely in a local SQLite database, and automatically syncs results to the cloud LIMS REST API with offline retry support and **Fernet + Windows DPAPI** secret encryption.

> **Connected Live Web LIMS:** [https://laboralims.vercel.app](https://laboralims.vercel.app)  
> **Related Repositories:** [Labora+ LIMS Full-Stack](https://github.com/simarCoder/LIMS-Mern-Stack) · [Erba H560 CBC Analyzer](https://github.com/simarCoder/CBC-ERBA-ANALYSER)

---

## Design & Architecture

```text
+-------------------+     TCP / ASTM E1394-97      +----------------------------------+
|   Erba EM200 /    | ===========================> |      AstmTcpServerThread         |
|   EM360 Analyzer  |      (Port 12377)            |  ENQ / ACK / STX-ETX / EOT       |
+-------------------+                              +----------------+-----------------+
                                                                    |
                                                                    v
+-------------------------------------------------------------------+-----------------+
|                         MainWindow (PySide6 Desktop UI)                             |
|  - Received Samples Table    - All Incoming Tests Feed    - Live ASTM Log           |
|  - LIMS Lookup & Bind        - Manual Push / Re-Queue     - Encrypted Settings      |
+----------------------------------+--------------------------------+-----------------+
                                   |                                ^
                                   v                                |
                      +------------+-------------+                  |
                      |   Local SQLite (WAL)     |                  |
                      |  - em200_records         |                  |
                      |  - em200_test_events     |                  |
                      +------------+-------------+                  |
                                   |                                |
                                   v                                |
                      +------------+-------------+     HTTPS / JSON |
                      |     LimsSyncWorker       | -----------------+
                      |  (15s Offline Outbox)    |   X-LIS-API-Key
                      +--------------------------+
```

### Core Modules
- **`main.py`**: PySide6 desktop GUI, non-blocking background task runner (`AsyncTaskThread`), debounced table/search updates, and encrypted `ConfigManager`.
- **`secrets_manager.py`**: Loads `.env` overrides and encrypts `LIS_API_KEY` in `config.json` using **Fernet (AES-128-CBC + HMAC-SHA256)** with a Windows **DPAPI**-protected key file (`.em200.key`).
- **`astm_server.py`**: Multi-frame ASTM E1394-97 TCP listener (`AstmTcpServerThread`) with checksum validation and live frame logging.
- **`astm_parser.py`**: Parses `H`, `P`, `O`, `R`, `C`, and `L` ASTM records into structured sample and test objects (supporting 19+ EM200 test codes and machine timestamps).
- **`database.py`**: Local SQLite persistence (`DatabaseManager`) using **WAL (Write-Ahead Logging)** mode for concurrent UI reads and background sync writes without freezing.
- **`lims_sync.py`**: HTTP/HTTPS client (`LimsClient`) and background retry worker (`LimsSyncWorker`) that pushes pending results to Labora+ LIMS.

---

## How the ASTM E1394-97 TCP Server Works (Port 12377)

The built-in TCP server listens on `0.0.0.0:12377` (configurable in Settings) and implements the standard ASTM E1381 / E1394-97 handshake step-by-step:

1. **Connection**: The Erba EM200 / EM360 analyzer opens a TCP connection to `<Bridge-PC-IP>:12377`.
2. **Session Start (`<ENQ>`)**: The analyzer sends `0x05` (`<ENQ>`). The bridge clears its frame buffer and replies with `0x06` (`<ACK>`).
3. **Frame Transfer (`<STX>...<ETX>/<ETB><CS><CR><LF>`)**:
   - The analyzer sends each data frame starting with `<STX>` (`0x02`), followed by the frame number, record text (`H|`, `P|`, `O|`, `R|`, `C|`, `L|`), `<ETX>` (`0x03`) or `<ETB>` (`0x17`), a 2-character hex checksum, and `<CR><LF>`.
   - The bridge computes the ASTM E1381 checksum (sum of bytes after `<STX>` through `<ETX>`/`<ETB>` mod 256).
   - If the checksum matches, the bridge appends the frame text and replies `<ACK>` (`0x06`).
   - If the checksum fails, the bridge replies `<NAK>` (`0x15`) so the analyzer retransmits the frame.
4. **Session End (`<EOT>`)**: The analyzer sends `0x04` (`<EOT>`). The bridge assembles the complete message, parses all test results, consolidates them into SQLite by sample barcode, and queues them for LIMS sync.

---

## Integration with Labora+ LIMS

The bridge communicates with the Labora+ LIMS backend over HTTP/HTTPS using the `X-LIS-API-Key` header:

| Endpoint | Method | Purpose |
|---|---|---|
| `/api/lis/ping` | `GET` | Checks LIMS server availability and updates the **Online / Offline** status badge. |
| `/api/lis/em200-lookup?query=...` | `GET` | Looks up a patient/order in LIMS by tube barcode, order number, or patient ID before binding. |
| `/api/lis/em200-results` | `POST` | Sends consolidated sample results (`sample_barcode`, `results` map, and `astm_message`) to update LIMS test values. |

### Sync & Retry Behavior
- **2xx Success**: Marks the sample as `SYNCED` and records per-test mapping status (`UPDATED`, `VERIFIED_SKIPPED`, `UNMAPPED`, or `SYNCED`).
- **Network / 5xx Error**: Marks the sample as `FAILED` with `retryable = 1` so `LimsSyncWorker` automatically retries every 15 seconds.
- **4xx Validation Error**: Marks as `FAILED` with `retryable = 0` so the user can inspect and bind the correct barcode before retrying.

---

## Features

- **SQLite WAL Sample Consolidation**: Multiple ASTM transmissions for the same barcode are merged into one sample record while keeping every individual test transmission in `em200_test_events`.
- **All Incoming Tests Feed**: Real-time chronological view of every individual test result received from the analyzer.
- **LIMS Lookup, Bind & Auto-Retry Queue**: Search LIMS patients/orders, click **Bind to Selected Record** to attach the correct barcode/order to an unmatched analyzer run, and let the outbox sync automatically (or click **Push to LIMS Now**).
- **Encrypted Secret Storage**: `LIS_API_KEY` is loaded from `.env` or stored encrypted in `config.json` (`fernet:v1:` + Windows DPAPI `.em200.key`) — never hardcoded in source code or committed to GitHub.
- **Log Replay & Simulation**: Built-in **Simulate Sample** and **Import Log File** tools for testing without the physical analyzer.
- **Fast PyInstaller `onedir` Windows Build**: Packaged without UPX/onefile extraction overhead so the `.exe` launches instantly without Windows Defender stalls.

---

## Screenshots

| Main Dashboard & Received Samples | LIMS Lookup & Bind Workflow |
|---|---|
| ![Main Dashboard](docs/screenshots/main-dashboard.png) | ![LIMS Lookup and Bind](docs/screenshots/lims-lookup-bind.png) |

| All Incoming Tests Feed | Live ASTM Frame Log |
|---|---|
| ![All Incoming Tests](docs/screenshots/all-incoming-tests.png) | ![Live ASTM Log](docs/screenshots/live-astm-log.png) |

| Bridge Settings Dialog |
|---|
| ![Settings Dialog](docs/screenshots/settings-dialog.png) |

---

## Setup & Running

### 1. Configure Environment
Copy `.env.example` to `.env` and set your LIMS server URL and API key (never commit `.env` or `config.json` to Git):
```powershell
copy .env.example .env
```

### 2. Run from Source
```powershell
pip install -r requirements.txt
python main.py
```

### 3. Build Windows Executable (`onedir`)
```powershell
python build_exe.py
```
The production build will be created at `dist/EM200_LIMS_Bridge/EM200_LIMS_Bridge.exe`.

---

## Author

**Harsimran Singh** · [GitHub](https://github.com/simarCoder) · [LinkedIn](https://www.linkedin.com/in/harsimransingh1009) · [Labora+ LIMS Live](https://laboralims.vercel.app)
