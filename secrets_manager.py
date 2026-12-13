"""Local .env loader and Fernet/DPAPI secret encryption helpers for EM200 Bridge."""

from __future__ import annotations

import base64
import ctypes
from ctypes import wintypes
import os
from pathlib import Path
from cryptography.fernet import Fernet, InvalidToken


_ENC_PREFIX = "fernet:v1:"
_KEY_FILENAME = ".em200.key"


class _DATA_BLOB(ctypes.Structure):
    _fields_ = [
        ("cbData", wintypes.DWORD),
        ("pbData", ctypes.POINTER(ctypes.c_byte)),
    ]


def _dpapi_protect(raw: bytes) -> bytes:
    """Protect bytes using Windows DPAPI when available; falls back to raw bytes."""
    if os.name != "nt":
        return raw
    try:
        crypt32 = ctypes.windll.crypt32
        kernel32 = ctypes.windll.kernel32
        in_blob = _DATA_BLOB(len(raw), ctypes.cast(ctypes.create_string_buffer(raw), ctypes.POINTER(ctypes.c_byte)))
        out_blob = _DATA_BLOB()
        if not crypt32.CryptProtectData(ctypes.byref(in_blob), "EM200Bridge", None, None, None, 0, ctypes.byref(out_blob)):
            return raw
        try:
            return b"DPAPI:" + ctypes.string_at(out_blob.pbData, out_blob.cbData)
        finally:
            kernel32.LocalFree(out_blob.pbData)
    except Exception:
        return raw


def _dpapi_unprotect(data: bytes) -> bytes:
    """Unprotect Windows DPAPI-wrapped bytes."""
    if not data.startswith(b"DPAPI:") or os.name != "nt":
        return data
    payload = data[len(b"DPAPI:") :]
    try:
        crypt32 = ctypes.windll.crypt32
        kernel32 = ctypes.windll.kernel32
        in_blob = _DATA_BLOB(len(payload), ctypes.cast(ctypes.create_string_buffer(payload), ctypes.POINTER(ctypes.c_byte)))
        out_blob = _DATA_BLOB()
        if not crypt32.CryptUnprotectData(ctypes.byref(in_blob), None, None, None, None, 0, ctypes.byref(out_blob)):
            return data
        try:
            return ctypes.string_at(out_blob.pbData, out_blob.cbData)
        finally:
            kernel32.LocalFree(out_blob.pbData)
    except Exception:
        return data


def load_dotenv_file(env_path: Path) -> None:
    """Load KEY=VALUE pairs from .env into os.environ without overriding existing env vars."""
    if not env_path.exists():
        return
    try:
        for raw_line in env_path.read_text(encoding="utf-8").splitlines():
            line = raw_line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, val = line.split("=", 1)
            key = key.strip()
            val = val.strip()
            if (val.startswith('"') and val.endswith('"')) or (val.startswith("'") and val.endswith("'")):
                val = val[1:-1]
            if key:
                os.environ.setdefault(key, val)
    except Exception:
        pass


def _get_or_create_fernet_key(base_dir: Path) -> bytes:
    env_key = os.environ.get("EM200_FERNET_KEY", "").strip()
    if env_key:
        return env_key.encode("utf-8")

    key_file = base_dir / _KEY_FILENAME
    if key_file.exists():
        raw = _dpapi_unprotect(key_file.read_bytes().strip())
        # Validate base64 32-byte Fernet key
        try:
            if len(base64.urlsafe_b64decode(raw)) == 32:
                return raw
        except Exception:
            pass

    new_key = Fernet.generate_key()
    key_file.write_bytes(_dpapi_protect(new_key))
    return new_key


def encrypt_secret(plaintext: str, base_dir: Path) -> str:
    """Encrypt a secret string using Fernet + local DPAPI-protected key."""
    text = (plaintext or "").strip()
    if not text:
        return ""
    if text.startswith(_ENC_PREFIX):
        return text
    token = Fernet(_get_or_create_fernet_key(base_dir)).encrypt(text.encode("utf-8")).decode("ascii")
    return f"{_ENC_PREFIX}{token}"


def decrypt_secret(ciphertext: str, base_dir: Path) -> str:
    """Decrypt a secret string produced by encrypt_secret()."""
    raw = (ciphertext or "").strip()
    if not raw:
        return ""
    if not raw.startswith(_ENC_PREFIX):
        return raw
    token = raw[len(_ENC_PREFIX) :].encode("ascii")
    try:
        return Fernet(_get_or_create_fernet_key(base_dir)).decrypt(token).decode("utf-8")
    except (InvalidToken, Exception):
        return ""
