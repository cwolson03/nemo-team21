#!/usr/bin/env python3
"""
Boat-side navigation logger — reads the Holybro UM982 over serial, emits
schema-v1 `nav` telemetry at 1 Hz over UDP, and logs every raw NMEA line.
Optionally reads an em-trak B921 on a second port for AIS targets.

Runs on the Pi 3 now and the Jetson later. Replaces boat_sim.py when hardware is present.

    pip install pyserial pynmea2            # pyais only if --ais-port is used
    python nav_logger.py --port /dev/ttyUSB0 --host 100.x.y.z
    python nav_logger.py --port COM4 --baud 230400            # Windows bench
    python nav_logger.py --port logs/nmea_2026-09-20.log      # replay a saved log (paced)
    python nav_logger.py --port /dev/ttyUSB0 --ais-port /dev/ttyUSB1 --ais-baud 38400

Sentences used (enable in UPrecise, then SAVECONFIG):
    GGA  fix quality, sats, HDOP, position          (spring config had this)
    RMC  UTC date+time, position, SOG, COG, status  (spring config had this)
    GST  1-sigma position error -> nav.acc_m        (spring config had this)
    VTG  SOG/COG (redundant with RMC, used if present)   <- NOT enabled yet
    HDT  true heading from the dual antennas -> nav.hdg_deg  <- NOT enabled yet
"""

import argparse
import os
import sys
import threading
import time
from datetime import datetime, timezone, timedelta

import pynmea2

from telemetry_common import TelemetrySender, JsonlLogger, clean_cog, iso_utc, AIS_TARGET_TIMEOUT_S

try:
    import serial
except ImportError:
    serial = None


# --------------------------------------------------------------------------- input sources

def open_line_source(port, baud, replay_hz):
    """Yield decoded lines from a serial port, or from a text file (paced) if `port` is a file."""
    if os.path.isfile(port):
        def file_lines():
            with open(port, "r", encoding="utf-8", errors="replace") as fh:
                for line in fh:
                    yield line.strip()
                    if replay_hz > 0:
                        time.sleep(1.0 / replay_hz)
        return file_lines()
    if serial is None:
        sys.exit("pyserial is not installed: pip install pyserial")
    ser = serial.Serial(port, baudrate=baud, timeout=1.0)

    def serial_lines():
        while True:
            raw = ser.readline()
            if not raw:
                continue
            yield raw.decode("ascii", errors="replace").strip()
    return serial_lines()


# --------------------------------------------------------------------------- GNSS state

class GnssState:
    """Latest values from the receiver. Updated by the reader thread, sampled by the 1 Hz loop."""

    def __init__(self):
        self.lock = threading.Lock()
        self.fix = 0
        self.sats = 0
        self.hdop = None
        self.lat = None
        self.lon = None
        self.sog_kn = None
        self.cog_deg = None
        self.hdg_deg = None
        self.acc_m = None
        self.date = None            # datetime.date from RMC
        self.time = None            # datetime.time from GGA/RMC
        self.last_gga = 0.0         # monotonic
        self.last_hdt = 0.0
        self.last_gst = 0.0
        self.lines = 0
        self.bad = 0

    def update(self, line):
        if not line.startswith("$"):
            return
        try:
            msg = pynmea2.parse(line, check=True)
        except (pynmea2.ParseError, pynmea2.ChecksumError, ValueError):
            self.bad += 1
            return
        self.lines += 1
        st = msg.sentence_type
        now = time.monotonic()
        with self.lock:
            if st == "GGA":
                self.fix = int(msg.gps_qual or 0)
                self.sats = int(msg.num_sats or 0)
                self.hdop = float(msg.horizontal_dil) if msg.horizontal_dil else None
                if self.fix > 0 and msg.latitude and msg.longitude:
                    self.lat, self.lon = msg.latitude, msg.longitude
                else:
                    self.lat = self.lon = None
                if msg.timestamp:
                    self.time = msg.timestamp
                self.last_gga = now
            elif st == "RMC":
                if msg.datestamp:
                    self.date = msg.datestamp
                if msg.timestamp:
                    self.time = msg.timestamp
                if msg.status == "A":
                    if msg.spd_over_grnd is not None:
                        self.sog_kn = float(msg.spd_over_grnd)
                    if msg.true_course is not None:
                        self.cog_deg = float(msg.true_course)
                    if self.lat is None and msg.latitude and msg.longitude:
                        self.lat, self.lon = msg.latitude, msg.longitude
                else:
                    self.sog_kn = None
                    self.cog_deg = None
            elif st == "VTG":
                if msg.spd_over_grnd_kts is not None:
                    self.sog_kn = float(msg.spd_over_grnd_kts)
                if msg.true_track is not None:
                    self.cog_deg = float(msg.true_track)
            elif st == "HDT":
                if msg.heading:
                    self.hdg_deg = float(msg.heading)
                    self.last_hdt = now
            elif st == "GST":
                try:
                    slat = float(msg.std_dev_latitude)
                    slon = float(msg.std_dev_longitude)
                    self.acc_m = round((slat ** 2 + slon ** 2) ** 0.5, 2)
                    self.last_gst = now
                except (TypeError, ValueError, AttributeError):
                    self.acc_m = None

    def snapshot(self, stale_s=3.0):
        """Return (t_iso, nav dict). Marks fix=0 if the receiver went quiet."""
        now = time.monotonic()
        with self.lock:
            quiet = (now - self.last_gga) > stale_s
            fix = 0 if quiet else self.fix
            t_iso = None
            if self.date and self.time:
                dt = datetime.combine(self.date, self.time).replace(tzinfo=timezone.utc)
                t_iso = iso_utc(dt)
            hdg = self.hdg_deg if (now - self.last_hdt) < stale_s else None
            acc = self.acc_m if (now - self.last_gst) < stale_s else None
            sog = self.sog_kn if fix else None
            nav = {
                "fix": fix,
                "sats": self.sats if not quiet else 0,
                "hdop": self.hdop if not quiet else None,
                "acc_m": acc if fix else None,
                "lat": round(self.lat, 6) if (fix and self.lat is not None) else None,
                "lon": round(self.lon, 6) if (fix and self.lon is not None) else None,
                "sog_kn": round(sog, 1) if sog is not None else 0.0,
                "cog_deg": clean_cog(sog, self.cog_deg) if fix else None,
                "hdg_deg": round(hdg, 1) if hdg is not None else None,
            }
            return t_iso, nav


def gnss_reader(lines, state, raw_log):
    for line in lines:
        if not line:
            continue
        if raw_log:
            raw_log.write_line(line)
        state.update(line)


class RawLog:
    """Plain-text NMEA log, one file per UTC day. This is the evidence file for the accuracy tests."""

    def __init__(self, directory="logs", prefix="nmea"):
        self.directory, self.prefix = directory, prefix
        self._fh, self._day = None, None
        os.makedirs(directory, exist_ok=True)

    def write_line(self, line):
        day = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        if day != self._day:
            if self._fh:
                self._fh.close()
            self._day = day
            self._fh = open(os.path.join(self.directory, f"{self.prefix}_{day}.log"), "a", encoding="utf-8")
        self._fh.write(line + "\n")
        self._fh.flush()

    def close(self):
        if self._fh:
            self._fh.close()


# --------------------------------------------------------------------------- AIS (em-trak B921)

class AisTable:
    """Target table keyed by MMSI, fed by decoded AIS messages. Requires `pyais`."""

    def __init__(self):
        self.lock = threading.Lock()
        self.targets = {}      # mmsi -> dict
        self.own = None        # latest !AIVDO own-ship report (fallback position source)
        self.decoded = 0

    def ingest(self, msg, own_ship=False):
        d = msg.asdict()
        mtype = d.get("msg_type")
        mmsi = d.get("mmsi")
        if mmsi is None:
            return
        self.decoded += 1
        now = time.monotonic()
        with self.lock:
            if mtype in (1, 2, 3, 18, 19):
                hdg = d.get("heading")
                rec = {
                    "lat": d.get("lat"), "lon": d.get("lon"),
                    "sog_kn": d.get("speed"),
                    "cog_deg": clean_cog(d.get("speed"), d.get("course")),
                    "hdg_deg": None if hdg in (None, 511) else float(hdg),
                    "_seen": now,
                }
                if own_ship:
                    self.own = rec
                    return
                tg = self.targets.setdefault(mmsi, {"mmsi": mmsi, "name": None})
                tg.update(rec)
            elif mtype in (5, 24):
                name = (d.get("shipname") or "").strip("@ ").strip()
                if name and not own_ship:
                    tg = self.targets.setdefault(mmsi, {"mmsi": mmsi, "name": None, "_seen": now})
                    tg["name"] = name

    def records(self):
        now = time.monotonic()
        out = []
        with self.lock:
            for mmsi in list(self.targets):
                tg = self.targets[mmsi]
                if now - tg.get("_seen", 0) > AIS_TARGET_TIMEOUT_S:
                    del self.targets[mmsi]
                    continue
                if tg.get("lat") is None:
                    continue        # static data only, no position yet
                out.append({
                    "mmsi": mmsi, "name": tg.get("name"),
                    "lat": round(tg["lat"], 6), "lon": round(tg["lon"], 6),
                    "sog_kn": tg.get("sog_kn"), "cog_deg": tg.get("cog_deg"), "hdg_deg": tg.get("hdg_deg"),
                    "age_s": int(now - tg["_seen"]),
                })
        out.sort(key=lambda r: r["age_s"])
        return out


def ais_reader(lines, table, raw_log):
    from pyais.stream import IterMessages
    from pyais.exceptions import InvalidNMEAMessageException

    def nmea_only():
        for line in lines:
            if raw_log:
                raw_log.write_line(line)
            if line.startswith("!AIVDM") or line.startswith("!AIVDO"):
                yield line.encode("ascii", errors="ignore")

    for raw in IterMessages(nmea_only()):
        try:
            own = raw.raw.startswith(b"!AIVDO")
            table.ingest(raw.decode(), own_ship=own)
        except (InvalidNMEAMessageException, Exception) as e:   # noqa: BLE001 - never let one bad frame kill the reader
            print(f"[ais] decode error: {e}", file=sys.stderr)


# --------------------------------------------------------------------------- main

def main():
    ap = argparse.ArgumentParser(description="UM982 (+B921) -> schema-v1 UDP telemetry")
    ap.add_argument("--port", required=True, help="serial port (COM4, /dev/ttyUSB0) or a saved NMEA log file to replay")
    ap.add_argument("--baud", type=int, default=230400, help="UM982 baud (spring config: 230400)")
    ap.add_argument("--replay-hz", type=float, default=25.0, help="line rate when replaying a file (5 Hz x 5 sentences)")
    ap.add_argument("--host", default="127.0.0.1", help="home base IP (Tailscale IP in the field)")
    ap.add_argument("--udp-port", type=int, default=5005)
    ap.add_argument("--nav-hz", type=float, default=1.0)
    ap.add_argument("--ais-port", default=None, help="em-trak B921 serial port (USB), optional")
    ap.add_argument("--ais-baud", type=int, default=38400)
    ap.add_argument("--ais-period", type=float, default=5.0)
    ap.add_argument("--log-dir", default="logs")
    ap.add_argument("--no-log", action="store_true")
    ap.add_argument("-v", "--verbose", action="store_true")
    args = ap.parse_args()

    log_dir = None if args.no_log else args.log_dir
    raw_log = RawLog(log_dir, "nmea") if log_dir else None
    ais_raw_log = RawLog(log_dir, "ais") if (log_dir and args.ais_port) else None

    src = "um982"
    tx = TelemetrySender(args.host, args.udp_port, src=src, log_dir=log_dir, verbose=args.verbose)
    state = GnssState()

    gnss_lines = open_line_source(args.port, args.baud, args.replay_hz)
    threading.Thread(target=gnss_reader, args=(gnss_lines, state, raw_log), daemon=True).start()

    ais = None
    if args.ais_port:
        try:
            import pyais  # noqa: F401
        except ImportError:
            sys.exit("--ais-port needs pyais: pip install pyais")
        ais = AisTable()
        ais_lines = open_line_source(args.ais_port, args.ais_baud, args.replay_hz)
        threading.Thread(target=ais_reader, args=(ais_lines, ais, ais_raw_log), daemon=True).start()

    print(f"nav_logger: {args.port} @ {args.baud} -> {args.host}:{args.udp_port} at {args.nav_hz} Hz"
          + (f"; AIS on {args.ais_port}" if ais else "") + ". Ctrl+C to stop.")

    period = 1.0 / args.nav_hz
    next_nav = time.monotonic()
    next_ais = next_nav
    try:
        while True:
            now = time.monotonic()
            if now >= next_nav:
                next_nav += period
                t_iso, nav = state.snapshot()
                tx.send_nav(t_iso, nav, pwr=None, link=None)
                if not args.verbose:
                    print(f"fix={nav['fix']} sats={nav['sats']} hdop={nav['hdop']} acc={nav['acc_m']} "
                          f"lat={nav['lat']} lon={nav['lon']} sog={nav['sog_kn']} cog={nav['cog_deg']} "
                          f"hdg={nav['hdg_deg']} t={t_iso} lines={state.lines} bad={state.bad}"
                          + (f" ais={len(ais.targets)}" if ais else "") + "   ", end="\r")
            if ais and now >= next_ais:
                next_ais += args.ais_period
                tx.send_ais(iso_utc(), ais.records())
            time.sleep(max(0.0, min(next_nav, next_ais if ais else next_nav) - time.monotonic()))
    except KeyboardInterrupt:
        print(f"\nstopped. nav sent={tx.sent} nmea lines={state.lines} bad={state.bad}")
    finally:
        tx.close()
        if raw_log:
            raw_log.close()
        if ais_raw_log:
            ais_raw_log.close()


if __name__ == "__main__":
    main()
