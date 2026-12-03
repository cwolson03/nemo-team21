#!/usr/bin/env python3
"""
Home base: receives telemetry from the cart over UDP, logs every record,
serves the tracking page and sends commands back. Standard library only.

    python home_base.py                      UDP 0.0.0.0:5005, page at http://localhost:8080
    python home_base.py --http-port 8000

Page and API:
    GET /                    the map page (index.html)
    GET /api/latest          latest record, link status, counters, command statistics
    GET /api/track?n=1800    last n track points [[t, lat, lon], ...]
    GET /api/route           optional planned route from route.csv (lat,lon per line)
    GET /api/cmd?cmd=ping&n=20       send a command to the cart (ping, rate, mark)
    GET /api/commands        recent commands with their round-trip times

Logs (logs/ next to this file):
    rx_YYYY-MM-DD.jsonl      every record received, with its arrival time
    cmd_YYYY-MM-DD.jsonl     every command sent and every acknowledgement

Commands go back to the address the cart's records arrive from, so they work
through Tailscale and through NAT without knowing the cart's address.
"""

import argparse
import csv
import json
import os
import socket
import statistics
import threading
import time
from collections import deque
from datetime import datetime, timezone
from http.server import ThreadingHTTPServer, SimpleHTTPRequestHandler
from urllib.parse import urlparse, parse_qs

STALE_S = 5.0
LOST_S = 30.0
TRACK_LEN = 3600
HERE = os.path.dirname(os.path.abspath(__file__))


def utcnow():
    return datetime.now(timezone.utc)


def iso(moment):
    return moment.strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


def parse_iso(text):
    if not text:
        return None
    try:
        return datetime.strptime(text, "%Y-%m-%dT%H:%M:%S.%fZ").replace(tzinfo=timezone.utc)
    except ValueError:
        return None


class DayLog:
    """One JSON object per line, a new file each UTC day."""

    def __init__(self, directory, prefix):
        self.directory, self.prefix = directory, prefix
        self.lock = threading.Lock()
        self._fh, self._day = None, None
        if directory:
            os.makedirs(directory, exist_ok=True)

    def write(self, obj):
        if not self.directory:
            return
        with self.lock:
            day = utcnow().strftime("%Y-%m-%d")
            if day != self._day:
                if self._fh:
                    self._fh.close()
                self._day = day
                self._fh = open(os.path.join(self.directory, f"{self.prefix}_{day}.jsonl"), "a", encoding="utf-8")
            self._fh.write(json.dumps(obj, separators=(",", ":")) + "\n")
            self._fh.flush()


class State:
    def __init__(self, cmd_log):
        self.lock = threading.Lock()
        self.sock = None
        self.cart = None                # address the cart's records come from
        self.nav = None
        self.nav_rx_mono = 0.0
        self.nav_rx_wall = None
        self.latency_ms = None
        self.track = deque(maxlen=TRACK_LEN)
        self.ais_targets = []
        self.ais_rx_mono = 0.0
        self._ais_pending = {}
        self.counters = {"nav_rx": 0, "ais_rx": 0, "bad": 0, "nav_dropped": 0, "seq_resets": 0, "pings": 0,
                         "prop_rx": 0}
        self.prop = None                # motor report sent straight here by nemo_motors.py (not through the hub)
        self.prop_rx_mono = 0.0
        self._last_nav_seq = None
        self.started = utcnow()
        self.cmd_log = cmd_log
        self.next_cmd = 1
        self.pending = {}               # id -> command record still waiting for its acknowledgement
        self.commands = deque(maxlen=200)

    # ---- records from the cart

    def ingest(self, raw, addr):
        try:
            msg = json.loads(raw.decode("utf-8"))
            if msg.get("v") != 1 or "type" not in msg:
                raise ValueError("not schema v1")
        except (ValueError, UnicodeDecodeError):
            with self.lock:
                self.counters["bad"] += 1
            return None
        now = time.monotonic()
        wall = utcnow()
        kind = msg["type"]
        with self.lock:
            if kind in ("nav", "ping"):
                self.cart = addr
            if kind == "nav":
                self.counters["nav_rx"] += 1
                seq = msg.get("seq", 0)
                if self._last_nav_seq is not None:
                    if seq < self._last_nav_seq:
                        self.counters["seq_resets"] += 1
                    elif seq > self._last_nav_seq + 1:
                        self.counters["nav_dropped"] += seq - self._last_nav_seq - 1
                self._last_nav_seq = seq
                self.nav = msg
                self.nav_rx_mono = now
                self.nav_rx_wall = wall
                t = parse_iso(msg.get("t"))
                self.latency_ms = round((wall - t).total_seconds() * 1000) if t else None
                nav = msg.get("nav") or {}
                if nav.get("lat") is not None and nav.get("lon") is not None:
                    self.track.append([msg.get("t"), nav["lat"], nav["lon"]])
            elif kind == "ais":
                self.counters["ais_rx"] += 1
                seq = msg.get("seq", 0)
                p = self._ais_pending.setdefault(seq, {"chunks": {}, "n": msg.get("chunks", 1)})
                p["chunks"][msg.get("chunk", 1)] = msg.get("targets", [])
                if len(p["chunks"]) >= p["n"]:
                    targets = []
                    for i in sorted(p["chunks"]):
                        targets.extend(p["chunks"][i])
                    self.ais_targets = targets
                    self.ais_rx_mono = now
                    for k in [k for k in self._ais_pending if k <= seq]:
                        del self._ais_pending[k]
            elif kind == "ping":
                self.counters["pings"] += 1
            elif kind == "prop":
                self.counters["prop_rx"] += 1
                self.prop = msg
                self.prop_rx_mono = now
        if kind == "ping":
            # "t" is this computer's clock, so the cart can tell when it is off (the delay figure uses it)
            self.reply(addr, {"v": 1, "type": "pong", "id": msg.get("id"), "t": iso(wall)})
        elif kind == "ack":
            self.acknowledged(msg)
        msg["_rx"] = {"t": iso(wall), "from": f"{addr[0]}:{addr[1]}"}
        return msg

    def reply(self, addr, obj):
        try:
            self.sock.sendto(json.dumps(obj, separators=(",", ":")).encode("utf-8"), addr)
        except (OSError, AttributeError):
            pass

    # ---- commands to the cart

    def send_command(self, name, arg=None):
        with self.lock:
            cart = self.cart
            number = self.next_cmd
            self.next_cmd += 1
            record = {"id": number, "cmd": name, "arg": arg, "sent": iso(utcnow()),
                      "t0": time.perf_counter(), "rtt_ms": None, "ok": None, "detail": ""}
            if cart is None:
                record["ok"], record["detail"] = False, "nothing heard from the cart yet"
            else:
                self.pending[number] = record
            self.commands.append(record)
        if cart is not None:
            self.reply(cart, {"v": 1, "type": "cmd", "id": number, "cmd": name, "arg": arg, "src": "home"})
        self.cmd_log.write({"event": "sent", "id": number, "cmd": name, "arg": arg, "t": record["sent"],
                            "to": f"{cart[0]}:{cart[1]}" if cart else None})
        return self.public(record)

    def acknowledged(self, msg):
        with self.lock:
            record = self.pending.pop(msg.get("id"), None)
            if record is None:
                return
            record["rtt_ms"] = round((time.perf_counter() - record["t0"]) * 1000.0, 1)
            record["ok"] = bool(msg.get("ok"))
            record["detail"] = msg.get("detail", "")
        self.cmd_log.write({"event": "ack", "id": record["id"], "cmd": record["cmd"], "t": iso(utcnow()),
                            "rtt_ms": record["rtt_ms"], "ok": record["ok"], "detail": record["detail"]})

    @staticmethod
    def public(record):
        return {k: record[k] for k in ("id", "cmd", "arg", "sent", "rtt_ms", "ok", "detail")}

    def command_summary(self):
        with self.lock:
            records = list(self.commands)
        times = sorted(r["rtt_ms"] for r in records if r["rtt_ms"] is not None)
        summary = {"sent": len(records), "answered": len(times), "median_ms": None, "max_ms": None,
                   "recent": [self.public(r) for r in records[-6:]][::-1]}
        if times:
            summary["median_ms"] = round(statistics.median(times), 1)
            summary["max_ms"] = times[-1]
        return summary

    # ---- for the page

    def latest(self):
        now = time.monotonic()
        with self.lock:
            age = (now - self.nav_rx_mono) if self.nav else None
            if age is None:
                status = "NO DATA"
            elif age <= STALE_S:
                status = "LIVE"
            elif age <= LOST_S:
                status = "STALE"
            else:
                status = "LOST"
            out = {
                "status": status,
                "age_s": round(age, 1) if age is not None else None,
                "stale_s": STALE_S, "lost_s": LOST_S,
                "latency_ms": self.latency_ms,
                "rx_wall": iso(self.nav_rx_wall) if self.nav_rx_wall else None,
                "nav_msg": self.nav,
                "ais": {"targets": self.ais_targets,
                        "age_s": round(now - self.ais_rx_mono, 1) if self.ais_rx_mono else None},
                "counters": dict(self.counters),
                "prop": (dict(self.prop, age_s=round(now - self.prop_rx_mono, 1))
                         if self.prop and now - self.prop_rx_mono <= LOST_S else None),
                "track_len": len(self.track),
                "cart": f"{self.cart[0]}:{self.cart[1]}" if self.cart else None,
                "server_started": self.started.strftime("%Y-%m-%dT%H:%M:%SZ"),
            }
        out["commands"] = self.command_summary()
        return out

    def track_points(self, n):
        with self.lock:
            pts = list(self.track)
        return pts[-n:] if n > 0 else pts


def load_route():
    """Planned route for the map: route.csv next to this file, one lat,lon pair per line."""
    points = []
    try:
        with open(os.path.join(HERE, "route.csv"), newline="", encoding="utf-8") as fh:
            for row in csv.reader(fh):
                try:
                    points.append([float(row[0]), float(row[1])])
                except (ValueError, IndexError):
                    continue
    except OSError:
        pass
    return points


def udp_loop(state, log, listen, port, verbose):
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    sock.bind((listen, port))
    state.sock = sock
    print(f"[udp] listening on {listen}:{port}")
    while True:
        try:
            raw, addr = sock.recvfrom(4096)
        except ConnectionResetError:
            continue        # Windows reports a reply sent to a closed port (the hub was stopped) here: keep listening
        except OSError:
            break
        msg = state.ingest(raw, addr)
        if msg is None:
            continue
        log.write(msg)
        if verbose:
            print(f"[udp] {msg['type']} seq={msg.get('seq')} from {addr[0]}")


def ping_burst(state, count, gap):
    for _ in range(count):
        state.send_command("ping")
        time.sleep(gap)


def make_handler(state):
    class Handler(SimpleHTTPRequestHandler):
        def __init__(self, *a, **kw):
            super().__init__(*a, directory=HERE, **kw)

        def log_message(self, fmt, *args):
            pass

        def _json(self, obj, code=200):
            body = json.dumps(obj).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            u = urlparse(self.path)
            q = parse_qs(u.query)
            if u.path == "/api/latest":
                return self._json(state.latest())
            if u.path == "/api/track":
                return self._json({"points": state.track_points(int(q.get("n", ["1800"])[0]))})
            if u.path == "/api/route":
                return self._json({"points": load_route()})
            if u.path == "/api/commands":
                with state.lock:
                    records = [state.public(r) for r in state.commands]
                return self._json({"commands": records, "summary": state.command_summary()})
            if u.path == "/api/cmd":
                name = q.get("cmd", [""])[0]
                if name not in ("ping", "rate", "mark"):
                    return self._json({"error": "cmd must be ping, rate or mark"}, 400)
                arg = q.get("arg", [None])[0]
                count = max(1, min(100, int(q.get("n", ["1"])[0])))
                if name == "ping" and count > 1:
                    threading.Thread(target=ping_burst, args=(state, count, 0.5), daemon=True).start()
                    return self._json({"queued": count})
                return self._json(state.send_command(name, arg))
            if u.path in ("/", ""):
                self.path = "/index.html"
            return super().do_GET()
    return Handler


def main():
    ap = argparse.ArgumentParser(description="N.E.M.O. home base: receiver, map page and command sender")
    ap.add_argument("--listen", default="0.0.0.0")
    ap.add_argument("--udp-port", type=int, default=5005)
    ap.add_argument("--http-port", type=int, default=8080)
    ap.add_argument("--log-dir", default=os.path.join(HERE, "logs"))
    ap.add_argument("--no-log", action="store_true")
    ap.add_argument("-v", "--verbose", action="store_true")
    args = ap.parse_args()

    directory = None if args.no_log else args.log_dir
    state = State(DayLog(directory, "cmd"))
    log = DayLog(directory, "rx")
    threading.Thread(target=udp_loop, args=(state, log, args.listen, args.udp_port, args.verbose), daemon=True).start()

    httpd = ThreadingHTTPServer(("0.0.0.0", args.http_port), make_handler(state))
    print(f"[http] map page at http://localhost:{args.http_port}/   (Ctrl+C to stop)")
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\nstopped.")


if __name__ == "__main__":
    main()
