"""ASTM E1394-97 parser and checksum helpers for Erba EM200 / EM360."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import datetime
from typing import Dict, List


EM200_TEST_NAMES: Dict[str, str] = {
    "HA1cD": "HbA1c",
    "MBG": "Mean Blood Glucose",
    "GLU": "Glucose",
    "CRENZ": "Creatinine",
    "UREA": "Urea",
    "ALBD": "Albumin",
    "ALPU": "Alkaline Phosphatase (ALP)",
    "BIDD": "Bilirubin Direct",
    "BIT": "Bilirubin Total",
    "CA": "Calcium",
    "CHOL": "Cholesterol Total",
    "FED": "Iron",
    "HDLC": "HDL Cholesterol",
    "PRO": "Total Protein",
    "SGOTD": "AST (SGOT)",
    "SGPTD": "ALT (SGPT)",
    "TRIG": "Triglycerides",
    "UA": "Uric Acid",
    "UIBC": "UIBC",
    "GGT": "Gamma-GT (GGT)",
    "LDH": "Lactate Dehydrogenase (LDH)",
    "CK": "Creatine Kinase (CK)",
    "AMY": "Amylase",
    "LIP": "Lipase",
    "MG": "Magnesium",
    "PHOS": "Phosphorus",
    "NA": "Sodium (Na)",
    "K": "Potassium (K)",
    "CL": "Chloride (Cl)",
}


def compute_astm_checksum(frame_body: bytes) -> str:
    """Compute ASTM E1381 2-hex-digit checksum (sum of bytes after STX through ETX/ETB mod 256)."""
    return f"{sum(frame_body) & 0xFF:02X}"


def format_astm_timestamp(raw_ts: str) -> str:
    """Convert YYYYMMDDHHMMSS into YYYY-MM-DD HH:MM:SS when valid."""
    raw_ts = (raw_ts or "").strip()
    if len(raw_ts) == 14 and raw_ts.isdigit():
        try:
            return datetime.strptime(raw_ts, "%Y%m%d%H%M%S").strftime("%Y-%m-%d %H:%M:%S")
        except ValueError:
            pass
    return raw_ts


@dataclass
class ParsedAstmResult:
    seq: int
    test_code: str
    test_name: str
    value: str
    unit: str
    ref_range: str
    flag: str
    abnormal: str
    status: str
    timestamp: str
    comment: str = ""

    def to_dict(self) -> dict:
        return {
            "seq": self.seq,
            "test_code": self.test_code,
            "test_name": self.test_name,
            "value": self.value,
            "unit": self.unit,
            "ref_range": self.ref_range,
            "flag": self.flag,
            "abnormal": self.abnormal,
            "status": self.status,
            "timestamp": self.timestamp,
            "comment": self.comment,
        }


@dataclass
class ParsedAstmMessage:
    sample_barcode: str = ""
    patient_id: str = ""
    patient_name: str = ""
    gender: str = ""
    sample_type: str = ""
    header_timestamp: str = ""
    requested_tests: List[str] = field(default_factory=list)
    results: List[ParsedAstmResult] = field(default_factory=list)
    raw_message: str = ""

    def results_as_map(self) -> Dict[str, dict]:
        """Return {TEST_CODE: {value, unit, flag, ref_range, timestamp}} for LIMS JSON payload."""
        out: Dict[str, dict] = {}
        for r in self.results:
            if not r.test_code:
                continue
            out[r.test_code] = {
                "value": r.value,
                "unit": r.unit,
                "flag": r.flag or r.abnormal or "N",
                "ref_range": r.ref_range,
                "timestamp": r.timestamp,
            }
        return out


def _extract_test_code(field_val: str, component_sep: str = "^") -> str:
    parts = (field_val or "").split(component_sep)
    for part in parts:
        cleaned = part.strip()
        if cleaned:
            return cleaned
    return (field_val or "").strip()


def parse_astm_message(raw_message: str) -> ParsedAstmMessage:
    """Parse an ASTM E1394-97 message from Erba EM200 into structured patient/order/results."""
    normalized = (raw_message or "").replace("\r\n", "\r").replace("\n", "\r")
    lines = [line.strip() for line in normalized.split("\r") if line.strip()]

    parsed = ParsedAstmMessage(raw_message=raw_message or "")
    repeat_sep = "`"
    component_sep = "^"

    for line in lines:
        fields = line.split("|")
        rec_type = fields[0].strip().upper() if fields else ""

        if rec_type == "H":
            if len(fields) > 1 and len(fields[1]) >= 2:
                repeat_sep = fields[1][0]
                component_sep = fields[1][1]
            if len(fields) > 13 and fields[13].strip():
                parsed.header_timestamp = format_astm_timestamp(fields[13])

        elif rec_type == "P":
            if len(fields) > 2:
                parsed.patient_id = fields[2].strip()
            if len(fields) > 5:
                parsed.patient_name = fields[5].strip()
            if len(fields) > 8:
                parsed.gender = fields[8].strip()

        elif rec_type == "O":
            if len(fields) > 2 and fields[2].strip():
                parsed.sample_barcode = fields[2].strip()
            if len(fields) > 4 and fields[4].strip():
                raw_tests = fields[4].strip()
                sep = repeat_sep if repeat_sep in raw_tests else ("\\" if "\\" in raw_tests else repeat_sep)
                parsed.requested_tests = [
                    _extract_test_code(item, component_sep)
                    for item in raw_tests.split(sep)
                    if _extract_test_code(item, component_sep)
                ]
            if len(fields) > 15 and fields[15].strip():
                parsed.sample_type = fields[15].strip()

        elif rec_type == "R":
            seq_str = fields[1].strip() if len(fields) > 1 else ""
            try:
                seq = int(seq_str)
            except ValueError:
                seq = len(parsed.results) + 1

            test_code = _extract_test_code(fields[2] if len(fields) > 2 else "", component_sep)
            value = fields[3].strip() if len(fields) > 3 else ""
            unit = fields[4].strip() if len(fields) > 4 else ""
            ref_range = fields[5].strip().lstrip(component_sep).strip() if len(fields) > 5 else ""
            flag = fields[6].strip() if len(fields) > 6 else ""
            abnormal = fields[7].strip() if len(fields) > 7 else ""
            status = fields[8].strip() if len(fields) > 8 else ""
            ts = format_astm_timestamp(fields[12] if len(fields) > 12 else "")

            parsed.results.append(
                ParsedAstmResult(
                    seq=seq,
                    test_code=test_code,
                    test_name=EM200_TEST_NAMES.get(test_code, test_code),
                    value=value,
                    unit=unit,
                    ref_range=ref_range,
                    flag=flag,
                    abnormal=abnormal,
                    status=status,
                    timestamp=ts,
                )
            )

        elif rec_type == "C":
            comment_text = fields[3].strip() if len(fields) > 3 else ""
            if comment_text and parsed.results:
                prev = parsed.results[-1].comment
                parsed.results[-1].comment = f"{prev}; {comment_text}" if prev else comment_text

    return parsed


def extract_astm_messages_from_log(log_text: str) -> List[str]:
    """Extract complete ASTM H|...|L|1|N messages from Erba EM200/EM360 communication logs."""
    text = log_text or ""

    # 1. Reassemble <STX>...<ETB>/<ETX> frames (handles multi-frame ETB splits & duplicate log echoes)
    if "<STX>" in text:
        messages: List[str] = []
        frame_chunks: List[str] = []
        current_frame: List[str] = []
        in_stx = False
        last_frame_key: str | None = None

        for raw_line in text.splitlines():
            line = re.sub(r"^\d{2}:\d{2}:\d{2}\s+", "", raw_line.strip())
            if line.startswith("<STX>"):
                in_stx = True
                current_frame = []
                line = re.sub(r"^<STX>\d", "", line)

            if not in_stx:
                continue

            if "<ETB>" in line:
                part = line.split("<ETB>", 1)[0].replace("<CR>", "\r").replace("<LF>", "")
                current_frame.append(part)
                frame_text = "".join(current_frame)
                in_stx = False
                if frame_text != last_frame_key:
                    last_frame_key = frame_text
                    frame_chunks.append(frame_text)
                continue

            if "<ETX>" in line:
                part = line.split("<ETX>", 1)[0].replace("<CR>", "\r").replace("<LF>", "")
                current_frame.append(part)
                frame_text = "".join(current_frame)
                in_stx = False
                if frame_text == last_frame_key:
                    continue
                last_frame_key = frame_text
                frame_chunks.append(frame_text)
                assembled = "".join(frame_chunks).strip()
                frame_chunks = []
                if assembled.startswith("H|"):
                    messages.append(assembled + "\r")
                continue

            current_frame.append(line.replace("<CR>", "\r").replace("<LF>", ""))

        if messages:
            return messages

    # 2. Fallback: plain H|...|L| lines
    plain_msgs: List[str] = []
    cur: List[str] = []
    for raw_line in text.splitlines():
        line = re.sub(r"^\d{2}:\d{2}:\d{2}\s+", "", raw_line.strip()).replace("<CR>", "").replace("<LF>", "")
        if line.startswith("H|"):
            if cur:
                plain_msgs.append("\r".join(cur) + "\r")
            cur = [line]
        elif cur and re.match(r"^[PORC]\|", line):
            cur.append(line)
        elif cur and line.startswith("L|"):
            cur.append(line)
            plain_msgs.append("\r".join(cur) + "\r")
            cur = []
    return plain_msgs
