"""Unit and integration tests for Erba EM200 LIMS Desktop Bridge."""

import os
import socket
import sys
import tempfile
import unittest
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

APP_DIR = Path(__file__).resolve().parent.parent
if str(APP_DIR) not in sys.path:
    sys.path.insert(0, str(APP_DIR))

from PySide6.QtCore import QCoreApplication
from PySide6.QtWidgets import QApplication

from astm_parser import compute_astm_checksum, extract_astm_messages_from_log, parse_astm_message
from astm_server import ACK, ENQ, EOT, AstmTcpServerThread
from database import DatabaseManager
from lims_sync import build_em200_sync_payload


REAL_EM200_BODY = (
    "1H|`^&||||||||||P|E 1394-97|20261211141941\r"
    "P|1|0|||archana|||F||||||||0|0\r"
    "O|1|104043274326||^^^HA1cD`^^^MBG|||||||||||SERUM\r"
    "R|1|^^^HA1cD|6.5|%|^DEFAULT|N|N|F||||20261211124818\r"
    "C|1|I|Instrument Flag N\r"
    "R|2|^^^MBG|140|%|^DEFAULT|N|N|F||||20261211124818\r"
    "C|1|I|Instrument Flag N\r"
    "L|1|N\r"
)


class TestEm200Bridge(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def test_checksum_matches_real_em200_log(self):
        frame_body = REAL_EM200_BODY.encode("ascii") + b"\x03"
        self.assertEqual(compute_astm_checksum(frame_body), "23")

    def test_parse_astm_message(self):
        msg = REAL_EM200_BODY[1:]  # strip leading frame number '1'
        parsed = parse_astm_message(msg)
        self.assertEqual(parsed.patient_name, "archana")
        self.assertEqual(parsed.gender, "F")
        self.assertEqual(parsed.sample_barcode, "104043274326")
        self.assertEqual(parsed.sample_type, "SERUM")
        self.assertEqual(parsed.requested_tests, ["HA1cD", "MBG"])
        self.assertEqual(len(parsed.results), 2)
        self.assertEqual(parsed.results[0].test_code, "HA1cD")
        self.assertEqual(parsed.results[0].value, "6.5")
        self.assertEqual(parsed.results[0].comment, "Instrument Flag N")
        self.assertEqual(parsed.results[1].test_code, "MBG")
        self.assertEqual(parsed.results[1].value, "140")

    def test_database_and_payload_builder(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            db = DatabaseManager(str(Path(tmpdir) / "test_em200.db"))
            parsed = parse_astm_message(REAL_EM200_BODY[1:])
            rec_id = db.add_record(parsed)
            row = db.get_record(rec_id)
            self.assertIsNotNone(row)

            # Unchanged barcode -> raw astm_message payload
            p1 = build_em200_sync_payload(row)
            self.assertIn("astm_message", p1)
            self.assertEqual(p1["analyzer_model"], "Erba EM200")

            # Overridden barcode -> structured JSON payload
            db.update_lims_binding(rec_id, "109999999999", "P001", "ORD001")
            row2 = db.get_record(rec_id)
            p2 = build_em200_sync_payload(row2)
            self.assertEqual(p2["sample_barcode"], "109999999999")
            self.assertEqual(p2["results"]["HA1cD"]["value"], "6.5")
            self.assertEqual(p2["results"]["MBG"]["value"], "140")

            # Sync status & counts
            db.update_sync_result(rec_id, "SYNCED", "P001", "ORD001", retryable=False)
            counts = db.get_counts()
            self.assertEqual(counts["SYNCED"], 1)
            self.assertEqual(counts["PENDING"], 0)

    def test_multi_frame_barcode_consolidation_and_na_rerun(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            db = DatabaseManager(str(Path(tmpdir) / "test_merge.db"))
            msg1 = (
                "H|`^&||||||||||P|E 1394-97|20261211151141\r"
                "P|1|0|||sneha saini|||M||||||||0|0\r"
                "O|1|104043314330||^^^SGPTD|||||||||||SERUM\r"
                "R|1|^^^SGPTD|NA|U/L||A|N|F||||20261211151140\r"
                "L|1|N\r"
            )
            msg2 = (
                "H|`^&||||||||||P|E 1394-97|20261211151217\r"
                "P|1|0|||sneha saini|||M||||||||0|0\r"
                "O|1|104043314330||^^^ALPU|||||||||||SERUM\r"
                "R|1|^^^ALPU|188|U/L|^DEFAULT|H|N|F||||20261211151216\r"
                "L|1|N\r"
            )
            msg3 = (
                "H|`^&||||||||||P|E 1394-97|20261211152419\r"
                "P|1|0|||sneha saini|||M||||||||0|0\r"
                "O|1|104043314330||^^^SGPTD|||||||||||SERUM\r"
                "R|1|^^^SGPTD|4728.6|U/L|^DEFAULT|A|N|F||||20261211152418\r"
                "L|1|N\r"
            )
            id1 = db.add_record(parse_astm_message(msg1))
            id2 = db.add_record(parse_astm_message(msg2))
            id3 = db.add_record(parse_astm_message(msg3))
            self.assertEqual(id1, id2)
            self.assertEqual(id2, id3)

            row = db.get_record(id1)
            payload = build_em200_sync_payload(row)
            self.assertEqual(payload["sample_barcode"], "104043314330")
            self.assertEqual(payload["results"]["SGPTD"]["value"], "4728.6")
            self.assertEqual(payload["results"]["ALPU"]["value"], "188")

            events = db.get_recent_test_events()
            self.assertEqual(len(events), 3)

    def test_extract_astm_messages_from_real_log(self):
        log_path = Path(r"c:\Users\PC\Documents\react-study\LIMS\public\erba em 200 configs and logs\log file em200 data.txt")
        if log_path.exists():
            msgs = extract_astm_messages_from_log(log_path.read_text(encoding="utf-8", errors="replace"))
            self.assertGreaterEqual(len(msgs), 8)
            codes = set()
            for m in msgs:
                for r in parse_astm_message(m).results:
                    codes.add(r.test_code)
            self.assertIn("PRO", codes)
            self.assertGreaterEqual(len(codes), 19)

    def test_astm_tcp_server_framing(self):
        # Find an available port
        s = socket.socket()
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
        s.close()

        received = []
        srv = AstmTcpServerThread(host="127.0.0.1", port=port)
        srv.message_received.connect(received.append)
        srv.start()

        # Wait briefly for bind
        for _ in range(30):
            QCoreApplication.processEvents()
            try:
                cli = socket.create_connection(("127.0.0.1", port), timeout=2.0)
                break
            except OSError:
                import time
                time.sleep(0.05)
        else:
            srv.stop()
            srv.wait(2000)
            self.fail("TCP server did not start listening in time")

        try:
            cli.settimeout(2.0)
            cli.sendall(ENQ)
            self.assertEqual(cli.recv(1), ACK)

            frame = b"\x02" + REAL_EM200_BODY.encode("ascii") + b"\x0323\r\n"
            cli.sendall(frame)
            self.assertEqual(cli.recv(1), ACK)

            cli.sendall(EOT)
            for _ in range(30):
                QCoreApplication.processEvents()
                if received:
                    break
                import time
                time.sleep(0.05)
        finally:
            cli.close()
            srv.stop()
            srv.wait(2000)

        self.assertEqual(len(received), 1)
        self.assertIn("104043274326", received[0])


if __name__ == "__main__":
    unittest.main()
