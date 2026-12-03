#!/usr/bin/env python3
"""
Play a logged run back on the map page, for a room with no sky.

    python replay_run.py logs\\rx_2026-11-24.jsonl                          the whole day's home-base log, 20 times real speed
    python replay_run.py logs\\rx_2026-11-24.jsonl --from 11:40 --to 12:50  one run out of it (laptop clock times)
    python replay_run.py logs\\rx_2026-11-24.jsonl --from 12:40 --speed 5   the motor steps at the end, slower
    python replay_run.py logs\\run_20261124_114000_I2                       what the cart sent in one run (its tx.jsonl)

Then open http://localhost:8090. It is the same map page, fed with the logged records in their
original order and spacing. The header shows REPLAY, the date, the clock time being played and the
speed, so nobody takes it for live data. The "telemetry delay" figure is the one measured during the
run. Nothing is logged, nothing is sent to the cart, and the live home base on port 8080 is not touched.

A home-base log (rx_*.jsonl) holds everything that reached the laptop: the cart's records, and the motor
watcher's reports if it sent them straight to the laptop. A run folder holds only what the cart sent.
"""

import argparse
import json
import os
import sys
import threading
import time
from datetime import datetime, timezone
from http.server import ThreadingHTTPServer

import home_base

KINDS = ("nav", "prop", "ais")


def iso_seconds(text):
    return datetime.strptime(text, "%Y-%m-%dT%H:%M:%S.%fZ").replace(tzinfo=timezone.utc).timestamp()


def load(path):
    """[(time the record arrived or was sent, record)] in time order."""
    if os.path.isdir(path):
        path = os.path.join(path, "tx.jsonl")
    records = []
    try:
        with open(path, encoding="utf-8") as fh:
            for line in fh:
                try:
                    message = json.loads(line)
                except ValueError:
                    continue
                if message.get("type") not in KINDS:
                    continue
                received = message.pop("_rx", None)
                try:
                    when = iso_seconds(received["t"]) if received else iso_seconds(message["t"])
                except (KeyError, TypeError, ValueError):
                    continue
                delay = None
                if received and message.get("type") == "nav" and message.get("t"):
                    try:
                        delay = round((when - iso_seconds(message["t"])) * 1000.0)
                    except ValueError:
                        pass
                records.append((when, message, delay))
    except OSError as exc:
        sys.exit(f"Cannot read {path}: {exc.strerror}")
    records.sort(key=lambda item: item[0])
    return records


def clock_to_seconds(text, day):
    """HH:MM or HH:MM:SS on the laptop's clock, on the day of the log, as seconds since the epoch."""
    parts = [int(p) for p in text.split(":")]
    while len(parts) < 3:
        parts.append(0)
    return datetime(day.year, day.month, day.day, parts[0], parts[1], parts[2]).timestamp()


class ReplayState(home_base.State):
    def __init__(self, speed, label):
        super().__init__(home_base.DayLog(None, "cmd"))
        self.speed = speed
        self.label = label
        self.playing = None             # the logged time of the record on screen
        self.ended = False
        self.delay_ms = None            # telemetry delay as it was measured during the run

    def latest(self):
        out = super().latest()
        if self.ended:                  # hold the last record on screen instead of counting it as lost
            out["status"], out["age_s"] = "END OF REPLAY", 0.0
            if out.get("prop"):
                out["prop"]["age_s"] = 0.0
        elif out["age_s"] is not None:
            age = out["age_s"] * self.speed
            out["age_s"] = round(age, 1)
            out["status"] = "LIVE" if age <= home_base.STALE_S else "STALE" if age <= home_base.LOST_S else "LOST"
        out["latency_ms"] = self.delay_ms
        if not self.ended and out.get("prop") and out["prop"].get("age_s") is not None:
            out["prop"]["age_s"] = round(out["prop"]["age_s"] * self.speed, 1)
        out["replay"] = {"of": self.label, "speed": f"{self.speed:g}",
                         "clock": datetime.fromtimestamp(self.playing).strftime("%H:%M:%S") if self.playing else "starting"}
        return out

    def send_command(self, name, arg=None):
        return {"id": 0, "cmd": name, "arg": arg, "sent": "", "rtt_ms": None, "ok": False, "detail": "this is a replay"}


def main():
    ap = argparse.ArgumentParser(description="Play a logged N.E.M.O. run back on the map page", epilog=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("log", help="home-base log (logs/rx_YYYY-MM-DD.jsonl) or a run folder (logs/run_...)")
    ap.add_argument("--from", dest="start", default="", metavar="HH:MM", help="start at this time on the laptop's clock")
    ap.add_argument("--to", dest="end", default="", metavar="HH:MM", help="stop at this time")
    ap.add_argument("--speed", type=float, default=20.0, help="times real speed (default 20, so an hour takes 3 minutes)")
    ap.add_argument("--http-port", type=int, default=8090)
    ap.add_argument("--loop", action="store_true", help="start again when the end is reached")
    args = ap.parse_args()

    records = load(args.log)
    if not records:
        sys.exit("No telemetry records in that log.")
    day = datetime.fromtimestamp(records[0][0])
    if args.start:
        records = [r for r in records if r[0] >= clock_to_seconds(args.start, day)]
    if args.end:
        records = [r for r in records if r[0] <= clock_to_seconds(args.end, day)]
    if not records:
        sys.exit("No records between those times. The times are on this laptop's clock: "
                 f"the log runs from {day.strftime('%H:%M:%S')}.")
    speed = max(0.1, args.speed)
    first, last = records[0][0], records[-1][0]
    kinds = {}
    for _, message, _ in records:
        kinds[message["type"]] = kinds.get(message["type"], 0) + 1

    state = ReplayState(speed, day.strftime("%b %d").replace(" 0", " "))
    try:
        httpd = ThreadingHTTPServer(("127.0.0.1", args.http_port), home_base.make_handler(state))
    except OSError:
        sys.exit(f"Port {args.http_port} is in use. Is another replay running? Close it, or add --http-port 8091.")
    threading.Thread(target=httpd.serve_forever, daemon=True).start()

    print(f"Replay of {day.strftime('%a %b %d')}, {datetime.fromtimestamp(first).strftime('%H:%M:%S')} to "
          f"{datetime.fromtimestamp(last).strftime('%H:%M:%S')} on this laptop's clock")
    print("Records: " + ", ".join(f"{count:,} {kind}" for kind, count in sorted(kinds.items())))
    print(f"At {speed:g} times real speed it takes {(last - first) / speed / 60.0:.1f} min.")
    print(f"\nOpen http://localhost:{args.http_port}/   (Ctrl+C to stop)\n")
    try:
        while True:
            began = time.monotonic()
            shown = 0.0
            for when, message, delay in records:
                wait = (when - first) / speed - (time.monotonic() - began)
                if wait > 0:
                    time.sleep(wait)
                state.playing = when
                if delay is not None:
                    state.delay_ms = delay
                state.ingest(json.dumps(message).encode("utf-8"), ("replay", 0))
                if time.monotonic() - shown >= 1.0:
                    shown = time.monotonic()
                    print(f"\r  playing {datetime.fromtimestamp(when).strftime('%H:%M:%S')}   ", end="", flush=True)
            if not args.loop:
                state.ended = True
                break
            time.sleep(2.0)
            fresh = ReplayState(speed, state.label)
            state.__dict__.update(fresh.__dict__)      # clear the track and start over
        print("\nEnd of the log. The page keeps the last record on screen. Ctrl+C to stop.")
        while True:
            time.sleep(1.0)
    except KeyboardInterrupt:
        print("\nstopped.")


if __name__ == "__main__":
    main()
