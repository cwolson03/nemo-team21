"""
Shared boat-side helpers for the N.E.M.O. telemetry stream (schema v1).

Used by boat_sim.py and nav_logger.py. See TELEMETRY_SCHEMA.md.
Stdlib only.
"""

import json
import os
import socket
import time
from datetime import datetime, timezone

SCHEMA_VERSION = 1
MAX_DATAGRAM_BYTES = 1200      # Tailscale MTU is 1280; stay under it
AIS_TARGETS_PER_CHUNK = 8
AIS_TARGET_TIMEOUT_S = 600


def iso_utc(dt=None):
    """ISO 8601 UTC with milliseconds and a Z, e.g. 2026-09-17T18:03:22.000Z."""
    if dt is None:
        dt = datetime.now(timezone.utc)
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.") + f"{dt.microsecond // 1000:03d}Z"


class JsonlLogger:
    """Appends one JSON object per line to logs/<prefix>_YYYY-MM-DD.jsonl (UTC day)."""

    def __init__(self, directory="logs", prefix="tx"):
        self.directory = directory
        self.prefix = prefix
        self._fh = None
        self._day = None
        os.makedirs(directory, exist_ok=True)

    def write(self, obj):
        day = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        if day != self._day:
            if self._fh:
                self._fh.close()
            self._day = day
            path = os.path.join(self.directory, f"{self.prefix}_{day}.jsonl")
            self._fh = open(path, "a", encoding="utf-8")
        self._fh.write(json.dumps(obj, separators=(",", ":")) + "\n")
        self._fh.flush()

    def close(self):
        if self._fh:
            self._fh.close()
            self._fh = None


class TelemetrySender:
    """Builds schema-v1 envelopes, enforces the datagram size cap, sends UDP, logs locally."""

    def __init__(self, host, port, src, log_dir="logs", verbose=False):
        self.addr = (host, port)
        self.src = src
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.seq = {"nav": 0, "ais": 0}
        self.logger = JsonlLogger(log_dir, prefix="tx") if log_dir else None
        self.verbose = verbose
        self.sent = 0
        self.oversize = 0

    def _envelope(self, msg_type, t_iso):
        env = {
            "v": SCHEMA_VERSION,
            "type": msg_type,
            "t": t_iso,
            "seq": self.seq[msg_type],
            "src": self.src,
        }
        self.seq[msg_type] += 1
        return env

    def _send(self, msg):
        payload = json.dumps(msg, separators=(",", ":")).encode("utf-8")
        if len(payload) > MAX_DATAGRAM_BYTES:
            # Never silently fragment. Drop the pwr/link extras first, then give up.
            self.oversize += 1
            msg = dict(msg)
            msg.pop("pwr", None)
            msg.pop("link", None)
            payload = json.dumps(msg, separators=(",", ":")).encode("utf-8")
            if len(payload) > MAX_DATAGRAM_BYTES:
                if self.verbose:
                    print(f"[tx] dropped oversize {msg['type']} datagram ({len(payload)} B)")
                return 0
        self.sock.sendto(payload, self.addr)
        self.sent += 1
        if self.logger:
            self.logger.write(msg)
        if self.verbose:
            print(f"[tx] {msg['type']} seq={msg['seq']} {len(payload)} B")
        return len(payload)

    def send_nav(self, t_iso, nav, pwr=None, link=None):
        msg = self._envelope("nav", t_iso)
        msg["nav"] = nav
        msg["pwr"] = pwr
        msg["link"] = link
        return self._send(msg)

    def send_ais(self, t_iso, targets):
        """Chunk the target list so each datagram stays under the size cap. One seq per batch."""
        targets = list(targets)
        if not targets:
            msg = self._envelope("ais", t_iso)
            msg.update({"chunk": 1, "chunks": 1, "total": 0, "targets": []})
            return self._send(msg)
        chunks = [targets[i:i + AIS_TARGETS_PER_CHUNK] for i in range(0, len(targets), AIS_TARGETS_PER_CHUNK)]
        seq = self.seq["ais"]
        total_bytes = 0
        for i, chunk in enumerate(chunks, start=1):
            msg = {
                "v": SCHEMA_VERSION, "type": "ais", "t": t_iso, "seq": seq, "src": self.src,
                "chunk": i, "chunks": len(chunks), "total": len(targets), "targets": chunk,
            }
            total_bytes += self._send(msg)
        self.seq["ais"] = seq + 1
        return total_bytes

    def close(self):
        self.sock.close()
        if self.logger:
            self.logger.close()


def clean_cog(sog_kn, cog_deg):
    """COG is noise below ~0.5 kn. Schema says null in that case."""
    if sog_kn is None or cog_deg is None or sog_kn < 0.5:
        return None
    return round(cog_deg % 360.0, 1)


def now_monotonic():
    return time.monotonic()
