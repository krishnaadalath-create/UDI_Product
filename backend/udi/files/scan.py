"""Malware-scanning integration point.

A Scanner inspects the uploaded bytes BEFORE the file becomes usable. Backends: `none` (the file is marked NOT_SCANNED) and `clamd` (ClamAV's
INSTREAM protocol over TCP: the file is streamed, nothing is written to the scanner host). With UDI_SCAN_REQUIRED=1 the policy FAILS CLOSED:
no scanner, an unreachable scanner or an inconclusive answer leaves the file QUARANTINED and unusable, never silently accepted."""
from __future__ import annotations

import os
import socket
import struct
from dataclasses import dataclass
from typing import Protocol

CHUNK = 64 * 1024


@dataclass
class ScanResult:
    status: str  # clean | infected | error | skipped
    detail: str = ""
    engine: str = ""


class Scanner(Protocol):
    name: str

    def scan(self, path: str) -> ScanResult: ...


class NoScanner:
    name = "none"

    def scan(self, path: str) -> ScanResult:
        return ScanResult("skipped", "no malware scanner is configured", "none")


class ClamdScanner:
    name = "clamd"

    def __init__(self, host: str = "127.0.0.1", port: int = 3310, timeout: float = 30.0):
        self.host, self.port, self.timeout = host, port, timeout

    def scan(self, path: str) -> ScanResult:
        try:
            with socket.create_connection((self.host, self.port), timeout=self.timeout) as s:
                s.settimeout(self.timeout)
                s.sendall(b"zINSTREAM\0")
                with open(path, "rb") as f:
                    while True:
                        block = f.read(CHUNK)
                        if not block:
                            break
                        s.sendall(struct.pack("!I", len(block)) + block)
                s.sendall(struct.pack("!I", 0))
                reply = b""
                while not reply.endswith(b"\0") and len(reply) < 4096:
                    part = s.recv(1024)
                    if not part:
                        break
                    reply += part
        except (OSError, socket.timeout) as e:
            return ScanResult("error", f"the scanner could not be reached ({type(e).__name__})", "clamd")
        text = reply.rstrip(b"\0\n").decode("utf-8", "replace")
        if text.endswith("OK"):
            return ScanResult("clean", "", "clamd")
        if text.endswith("FOUND"):
            sig = text.split(":", 1)[-1].replace("FOUND", "").strip()
            return ScanResult("infected", f"malware detected: {sig[:120]}", "clamd")
        return ScanResult("error", f"inconclusive scanner reply: {text[:120]}", "clamd")


def scanner_from_env(env=os.environ) -> Scanner:
    b = env.get("UDI_SCAN_BACKEND", "none").lower()
    if b == "clamd":
        return ClamdScanner(env.get("UDI_CLAMD_HOST", "127.0.0.1"), int(env.get("UDI_CLAMD_PORT", "3310")), float(env.get("UDI_CLAMD_TIMEOUT", "30")))
    if b == "none":
        return NoScanner()
    raise ValueError(f"unknown UDI_SCAN_BACKEND '{b}' (use none or clamd)")


def decide(result: ScanResult, required: bool) -> tuple[str, str]:
    """-> (file status, scan label). READY / QUARANTINED. Fail-closed when scanning is required."""
    if result.status == "clean":
        return "READY", "clean"
    if result.status == "infected":
        return "QUARANTINED", "infected"
    if required:
        return "QUARANTINED", "not_verified"  # scanner missing or inconclusive while scanning is mandatory
    return "READY", "not_scanned" if result.status == "skipped" else "scan_failed"
