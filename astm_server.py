"""Built-in ASTM E1394-97 TCP Server for Erba EM200 / EM360."""

from __future__ import annotations

import socket
from typing import List
from PySide6.QtCore import QThread, Signal

from astm_parser import compute_astm_checksum

ENQ = b"\x05"
ACK = b"\x06"
NAK = b"\x15"
EOT = b"\x04"
STX = 0x02
ETX = 0x03
ETB = 0x17


def _format_ascii_preview(raw: bytes) -> str:
    text = raw.decode("utf-8", errors="replace")
    return (
        text.replace("\x02", "<STX>")
        .replace("\x03", "<ETX>")
        .replace("\x17", "<ETB>")
        .replace("\x04", "<EOT>")
        .replace("\x05", "<ENQ>")
        .replace("\x06", "<ACK>")
        .replace("\x15", "<NAK>")
        .replace("\r", "<CR>\n")
        .replace("\n", "<LF>")
    )


class AstmTcpServerThread(QThread):
    """Background TCP server listening for Erba EM200 ASTM E1394-97 connections."""

    status_changed = Signal(str)
    client_connected = Signal(bool, str)
    log_message = Signal(str, str)  # level, message
    message_received = Signal(str)  # complete raw ASTM message

    def __init__(self, host: str = "0.0.0.0", port: int = 12377):
        super().__init__()
        self.host = (host or "0.0.0.0").strip()
        self.port = int(port)
        self._running = True
        self._server_socket: socket.socket | None = None
        self._client_socket: socket.socket | None = None

    def stop(self) -> None:
        self._running = False
        for sock in (self._client_socket, self._server_socket):
            if sock is not None:
                try:
                    sock.close()
                except OSError:
                    pass

    def run(self) -> None:
        srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._server_socket = srv
        try:
            srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            srv.bind((self.host, self.port))
            srv.listen(5)
            srv.settimeout(1.0)
            self.status_changed.emit(f"Listening on {self.host}:{self.port}")
            self.log_message.emit("INFO", f"ASTM TCP Server listening on {self.host}:{self.port}")
        except Exception as exc:
            self.status_changed.emit(f"Bind failed: {exc}")
            self.log_message.emit("ERROR", f"Failed to bind {self.host}:{self.port}: {exc}")
            try:
                srv.close()
            except OSError:
                pass
            return

        while self._running:
            try:
                conn, addr = srv.accept()
            except socket.timeout:
                continue
            except OSError:
                break

            peer = f"{addr[0]}:{addr[1]}"
            self.client_connected.emit(True, peer)
            self.log_message.emit("INFO", f"EM200 connected from {peer}")
            self._handle_client(conn, peer)
            self.client_connected.emit(False, "")
            self.log_message.emit("INFO", f"EM200 disconnected ({peer})")

        try:
            srv.close()
        except OSError:
            pass
        self.status_changed.emit("Server stopped")
        self.log_message.emit("INFO", "ASTM TCP Server stopped")

    def _handle_client(self, conn: socket.socket, peer: str) -> None:
        self._client_socket = conn
        conn.settimeout(1.0)
        buffer = bytearray()
        message_chunks: List[str] = []

        try:
            while self._running:
                try:
                    data = conn.recv(4096)
                except socket.timeout:
                    continue
                if not data:
                    break

                for byte in data:
                    if byte == ENQ[0]:
                        self.log_message.emit("RX", f"[{peer}] <ENQ> (0x05) -> TX <ACK>")
                        buffer.clear()
                        message_chunks.clear()
                        conn.sendall(ACK)
                    elif byte == EOT[0]:
                        self.log_message.emit("RX", f"[{peer}] <EOT> (0x04)")
                        if message_chunks:
                            full_msg = "".join(message_chunks)
                            message_chunks.clear()
                            self.log_message.emit(
                                "INFO",
                                f"Complete ASTM message assembled ({len(full_msg)} chars).",
                            )
                            self.message_received.emit(full_msg)
                    else:
                        buffer.append(byte)
                        if byte == 0x0A and STX in buffer:
                            stx_idx = buffer.index(STX)
                            frame = bytes(buffer[stx_idx:])
                            buffer.clear()

                            end_idx = -1
                            if ETX in frame:
                                end_idx = frame.index(ETX)
                            elif ETB in frame:
                                end_idx = frame.index(ETB)

                            if end_idx != -1 and len(frame) >= end_idx + 3:
                                body_for_cs = frame[1 : end_idx + 1]
                                rx_cs = frame[end_idx + 1 : end_idx + 3].decode("ascii", errors="ignore").upper()
                                calc_cs = compute_astm_checksum(body_for_cs)
                                preview = _format_ascii_preview(frame).strip()
                                if rx_cs == calc_cs:
                                    text_part = body_for_cs[1:-1].decode("utf-8", errors="replace")
                                    message_chunks.append(text_part)
                                    conn.sendall(ACK)
                                    self.log_message.emit(
                                        "RX",
                                        f"[{peer}] Frame OK (CS={rx_cs}) -> TX <ACK>\n{preview}",
                                    )
                                else:
                                    conn.sendall(NAK)
                                    self.log_message.emit(
                                        "WARN",
                                        f"[{peer}] Checksum mismatch RX={rx_cs} CALC={calc_cs} -> TX <NAK>",
                                    )
                            else:
                                conn.sendall(ACK)
                                self.log_message.emit("WARN", f"[{peer}] Unterminated frame -> TX <ACK>")
        except Exception as exc:
            self.log_message.emit("ERROR", f"Socket error ({peer}): {exc}")
        finally:
            self._client_socket = None
            try:
                conn.close()
            except OSError:
                pass
