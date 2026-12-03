#!/usr/bin/env python3
"""
Turn a hub run into the numbers and figures for the slides and the report.

    python nemo_report.py logs/run_20261123_095000_G2 --ref 38.038412,-84.505233
    python nemo_report.py logs/run_..._G3 --bearings N=12.5,E=102.5,S=192.5,W=282.5 --heading-offset 90
    python nemo_report.py logs/run_..._G4 --route route.csv
    python nemo_report.py logs/run_..._I1 --home logs/rx_2026-11-23.jsonl --cmd logs/cmd_2026-11-23.jsonl
    python nemo_report.py logs/heading_20261111_233350.log --window A=23:37:27-23:39:14

The run is split at each MARK typed during the test. A segment where the cart
is still gets position scatter and heading statistics. A segment where it is
moving gets heading compared with course over ground. Results go to a report/
folder inside the run folder: report.txt, and PNG figures when matplotlib is
installed (pip install matplotlib).

    --ref LAT,LON        known coordinates of the point the master antenna stood over
    --ref-mark LABEL     which mark was made at that point (default: marks starting with "ref")
    --bearings A=deg,..  true bearing the cart pointed along at each mark
    --heading-offset D   degrees added to the receiver heading to get the cart's forward direction
    --route FILE         planned route, one lat,lon per line, for the track comparison
    --home FILE          home-base rx_*.jsonl for the same run (loss, gaps, delay)
    --cmd FILE           home-base cmd_*.jsonl (command round trips)
    --window L=A-B       analyse a time window HH:MM:SS-HH:MM:SS as its own segment named L
    --motors FILE        watcher logs (motors_*.csv) from the motor computer. Found by themselves when they sit
                         in the logs folder next to the run
    --nmea-out FILE      also write the plain NMEA sentences, without timestamps, for another parser to read
    --trim S             seconds dropped from each end of a still segment (default 3)
"""

import argparse
import csv
import glob
import json
import math
import os
import statistics
import sys
from datetime import datetime, timezone

from nemo_gnss import angle_diff, nmea_checksum_ok, to_degrees, unicore_crc_ok

KN_TO_MS = 0.514444
STILL_KN = 0.3          # a segment with median speed under this is treated as still
MOVING_KN = 0.8         # course over ground is compared with heading above this speed
STEADY_DEG = 3.0        # still-segment statistics use the longest stretch within this of the median heading
SETTLE_S = 20.0         # an unmarked run is analysed from this long after the first fix
SKIP_LABELS = ("move", "moving", "turn", "x", "-")     # marks typed while repositioning the cart


# ------------------------------------------------------------------ small maths

def circular(values):
    """Mean and standard deviation of angles in degrees."""
    if not values:
        return None, None
    s = sum(math.sin(math.radians(v)) for v in values) / len(values)
    c = sum(math.cos(math.radians(v)) for v in values) / len(values)
    mean = math.degrees(math.atan2(s, c)) % 360.0
    r = min(1.0, math.hypot(s, c))
    sd = math.degrees(math.sqrt(max(0.0, -2.0 * math.log(r)))) if r > 0 else 180.0
    return mean, sd


def percentile(values, q):
    ordered = sorted(values)
    if not ordered:
        return None
    k = (len(ordered) - 1) * q / 100.0
    lo, hi = math.floor(k), math.ceil(k)
    return ordered[lo] + (ordered[hi] - ordered[lo]) * (k - lo)


def east_north(lat, lon, lat0, lon0):
    """Metres east and north of (lat0, lon0) on the WGS84 ellipsoid."""
    a, e2 = 6378137.0, 6.69437999014e-3
    s = math.sin(math.radians(lat0))
    prime = a / math.sqrt(1.0 - e2 * s * s)
    meridian = a * (1.0 - e2) / (1.0 - e2 * s * s) ** 1.5
    return (math.radians(lon - lon0) * prime * math.cos(math.radians(lat0)),
            math.radians(lat - lat0) * meridian)


def point_to_segment(p, a, b):
    ax, ay = a
    bx, by = b
    px, py = p
    dx, dy = bx - ax, by - ay
    if dx == 0 and dy == 0:
        return math.hypot(px - ax, py - ay)
    t = max(0.0, min(1.0, ((px - ax) * dx + (py - ay) * dy) / (dx * dx + dy * dy)))
    return math.hypot(px - (ax + t * dx), py - (ay + t * dy))


def hms(seconds):
    seconds = int(round(seconds))
    return f"{seconds // 3600:02d}:{seconds % 3600 // 60:02d}:{seconds % 60:02d}"


def clock(t):
    return datetime.fromtimestamp(t).strftime("%H:%M:%S")


# ------------------------------------------------------------------ reading the logs

class Epoch:
    __slots__ = ("t", "utc", "fix", "sats", "hdop", "lat", "lon", "sog", "cog", "hdt", "locked", "acc")

    def __init__(self, t):
        self.t = t
        self.utc = None
        self.fix = 0
        self.sats = 0
        self.hdop = None
        self.lat = self.lon = None
        self.sog = self.cog = None
        self.hdt = None
        self.locked = None
        self.acc = None


def gnss_seconds(ddmmyy, hhmmss):
    """An RMC date and time as seconds since the epoch (UTC), or None."""
    try:
        whole, _, frac = hhmmss.partition(".")
        moment = datetime.strptime(ddmmyy + whole, "%d%m%y%H%M%S").replace(tzinfo=timezone.utc)
        return moment.timestamp() + (float("0." + frac) if frac else 0.0)
    except (ValueError, TypeError):
        return None


def read_receiver_log(path):
    """Every position epoch, heading solution, mark and power cycle in a receiver log."""
    log = {"epochs": [], "solutions": [], "marks": [], "opens": [], "counts": {}, "lines": 0,
           "bad": 0, "start": None, "end": None, "has_solution": False, "powered": 0.0,
           "skew": 0.0, "aligned": False, "replay": False}
    skews = []
    epoch = None
    last_line = None
    solution_t, solution_locked = 0.0, False
    with open(path, "r", encoding="utf-8", errors="replace") as fh:
        for row in fh:
            stamp, tab, line = row.rstrip("\r\n").partition("\t")
            if not tab:
                continue
            try:
                t = datetime.strptime(stamp, "%Y-%m-%dT%H:%M:%S.%f").timestamp()
            except ValueError:
                continue
            if log["start"] is None:
                log["start"] = t
            log["end"] = t
            if line.startswith("PORT_OPEN"):
                log["opens"].append(t)
                log["replay"] = log["replay"] or " replay:" in line
                continue
            if line.startswith("MARK "):
                log["marks"].append((t, " ".join(line[5:].split())))
                continue
            if line.startswith("#UNIHEADINGA"):
                log["lines"] += 1
                if not unicore_crc_ok(line):
                    log["bad"] += 1
                    continue
                try:
                    f = line.split(";", 1)[1].split("*")[0].split(",")
                    locked = f[0] == "SOL_COMPUTED" and f[1] == "NARROW_INT"
                    log["solutions"].append((t, locked, float(f[2]), float(f[4]), float(f[6])))
                except (IndexError, ValueError):
                    log["bad"] += 1
                    continue
                log["counts"]["UNIHEADINGA"] = log["counts"].get("UNIHEADINGA", 0) + 1
                log["has_solution"] = True
                solution_t, solution_locked = t, locked
                continue
            if not line.startswith("$") or line.startswith("$command") or line.startswith("$CONFIG"):
                continue
            if last_line is not None and t - last_line < 5.0:
                log["powered"] += t - last_line
            last_line = t
            log["lines"] += 1
            if not nmea_checksum_ok(line):
                log["bad"] += 1
                continue
            f = line.split("*")[0].split(",")
            kind = f[0][3:]
            log["counts"][kind] = log["counts"].get(kind, 0) + 1
            try:
                if kind == "GGA":
                    epoch = Epoch(t)
                    log["epochs"].append(epoch)
                    epoch.fix = int(f[6] or 0)
                    epoch.sats = int(f[7] or 0)
                    epoch.hdop = float(f[8]) if f[8] else None
                    if f[1]:
                        epoch.utc = int(f[1][0:2]) * 3600 + int(f[1][2:4]) * 60 + float(f[1][4:])
                    if epoch.fix > 0:
                        epoch.lat = to_degrees(f[2], f[3])
                        epoch.lon = to_degrees(f[4], f[5])
                elif epoch is None:
                    continue
                elif kind == "RMC" and f[2] == "A":
                    epoch.sog = float(f[7]) if f[7] else None
                    epoch.cog = float(f[8]) if f[8] else None
                    moment = gnss_seconds(f[9], f[1])
                    if moment is not None:
                        skews.append(t - moment)
                elif kind == "VTG" and len(f) > 9 and f[9] != "N":
                    if f[5]:
                        epoch.sog = float(f[5])
                    if f[1]:
                        epoch.cog = float(f[1])
                elif kind == "HDT" and f[1]:
                    epoch.hdt = float(f[1])
                    if log["has_solution"]:
                        epoch.locked = solution_locked and (t - solution_t) <= 1.6
                elif kind == "GST" and f[6] and f[7]:
                    epoch.acc = math.hypot(float(f[6]), float(f[7]))
            except (IndexError, ValueError):
                log["bad"] += 1
    if not log["opens"] and log["start"] is not None:
        log["opens"].append(log["start"])
    if skews and not log["replay"]:
        log["skew"], log["aligned"] = statistics.median(skews), True
    return log


def read_status(path):
    rows = []
    try:
        with open(path, newline="", encoding="utf-8") as fh:
            for row in csv.DictReader(fh):
                try:
                    row["_t"] = datetime.strptime(row["time_local"], "%Y-%m-%d %H:%M:%S").timestamp()
                except (ValueError, KeyError):
                    continue
                rows.append(row)
    except OSError:
        pass
    return rows


def numbers(rows, key):
    out = []
    for row in rows:
        try:
            out.append((row["_t"], float(row[key])))
        except (ValueError, KeyError, TypeError):
            continue
    return out


def read_jsonl(path):
    out = []
    try:
        with open(path, encoding="utf-8") as fh:
            for line in fh:
                try:
                    out.append(json.loads(line))
                except ValueError:
                    continue
    except OSError:
        pass
    return out


def export_nmea(log_path, out_path):
    """The receiver's NMEA sentences exactly as sent, one per line, for another team's parser."""
    count = 0
    with open(log_path, "r", encoding="utf-8", errors="replace") as src, \
            open(out_path, "w", encoding="ascii", errors="replace", newline="\r\n") as dst:
        for row in src:
            line = row.rstrip("\r\n").partition("\t")[2]
            if line.startswith("$") and not line.startswith("$command") and nmea_checksum_ok(line):
                dst.write(line + "\n")
                count += 1
    return count


def iso_seconds(text):
    """A UTC timestamp such as 2026-11-23T16:40:05.200Z to seconds since the epoch."""
    return datetime.strptime(text, "%Y-%m-%dT%H:%M:%S.%fZ").replace(tzinfo=timezone.utc).timestamp()


def expand(patterns):
    """PowerShell does not expand wildcards, so do it here."""
    paths = []
    for pattern in patterns or []:
        paths.extend(sorted(glob.glob(pattern)) or [pattern])
    return paths


# ------------------------------------------------------------------ analysis

def power_cycles(log):
    cycles = []
    for i, opened in enumerate(log["opens"]):
        closed = log["opens"][i + 1] if i + 1 < len(log["opens"]) else float("inf")
        epochs = [e for e in log["epochs"] if opened <= e.t < closed]
        fix = next((e.t for e in epochs if e.fix > 0), None)
        heading = next((s[0] for s in log["solutions"] if opened <= s[0] < closed and s[1]), None)
        before = [e.t for e in log["epochs"] if e.t < opened]
        cycles.append({"opened": opened,
                       "first_data": epochs[0].t - opened if epochs else None,
                       "off": opened - before[-1] if before else None,
                       "ttff": None if fix is None else fix - opened,
                       "tth": None if heading is None else heading - opened})
    return cycles


def missing_epochs(epochs):
    """Position epochs the receiver produced but the log does not hold, from gaps in GNSS time."""
    times = [e.utc for e in epochs if e.utc is not None]
    steps = [(b - a) % 86400.0 for a, b in zip(times, times[1:])]
    steps = [s for s in steps if 0 < s < 30]
    if not steps:
        return 0, len(times), None
    step = statistics.median(steps)
    missing = sum(int(round(s / step)) - 1 for s in steps if s > 1.5 * step)
    return missing, len(times) + missing, step


def split_segments(log, windows, day):
    """Marked segments, skipping the ones typed while moving the cart between positions."""
    segments = []
    marks = log["marks"]
    for i, (t, label) in enumerate(marks):
        end = marks[i + 1][0] if i + 1 < len(marks) else log["end"]
        if label.lower() in SKIP_LABELS or label.lower().startswith(("move ", "x ")):
            continue
        segments.append((label, t, end))
    if not marks and log["start"] is not None:
        first_fix = next((e.t for e in log["epochs"] if e.fix > 0), log["start"])
        segments.append(("(whole run)", first_fix + SETTLE_S, log["end"]))
    for name, span in windows:
        a, b = span.split("-")
        start = datetime.strptime(f"{day} {a}", "%Y-%m-%d %H:%M:%S").timestamp()
        end = datetime.strptime(f"{day} {b}", "%Y-%m-%d %H:%M:%S").timestamp()
        segments.append((name, start, end))
    return segments


def steady_part(epochs):
    """The longest run of epochs whose heading stays near the segment's median heading."""
    headed = [e.hdt for e in epochs if e.hdt is not None and e.locked is not False]
    if len(headed) < 10:
        return epochs
    # median on the circle: measure from the mean so the 0/360 seam cannot split the data
    mean, _ = circular(headed)
    middle = (statistics.median([angle_diff(h, mean) for h in headed]) + mean) % 360.0
    best, run = [], []
    for e in epochs:
        near = e.hdt is None or e.locked is False or abs(angle_diff(e.hdt, middle)) <= STEADY_DEG
        if near:
            run.append(e)
        else:
            if len(run) > len(best):
                best = run
            run = []
    if len(run) > len(best):
        best = run
    return best if len(best) >= 10 else epochs


def analyse_segment(log, label, start, end, trim, offset):
    epochs = [e for e in log["epochs"] if start <= e.t < end and e.fix > 0 and e.lat is not None]
    seg = {"label": label, "start": start, "end": end, "n": len(epochs), "kind": "empty"}
    if len(epochs) < 5:
        return seg
    speeds = [e.sog for e in epochs if e.sog is not None]
    seg["kind"] = "still" if (not speeds or statistics.median(speeds) < STILL_KN) else "moving"

    if seg["kind"] == "still":
        epochs = [e for e in epochs if start + trim <= e.t < end - trim] or epochs
        whole = len(epochs)
        epochs = steady_part(epochs)
        seg["n"] = len(epochs)
        seg["steady_pct"] = 100.0 * len(epochs) / whole
        seg["used_s"] = epochs[-1].t - epochs[0].t
        lat0 = statistics.fmean(e.lat for e in epochs)
        lon0 = statistics.fmean(e.lon for e in epochs)
        points = [east_north(e.lat, e.lon, lat0, lon0) for e in epochs]
        radial = [math.hypot(x, y) for x, y in points]
        seg.update({
            "lat": lat0, "lon": lon0, "points": points,
            "cep": statistics.median(radial), "r95": percentile(radial, 95),
            "drms2": 2.0 * math.sqrt(statistics.pvariance(x for x, _ in points)
                                     + statistics.pvariance(y for _, y in points)),
            "sats": statistics.fmean(e.sats for e in epochs),
            "hdop": statistics.fmean(e.hdop for e in epochs if e.hdop is not None),
            "acc": statistics.fmean([e.acc for e in epochs if e.acc is not None] or [float("nan")]),
        })
        s0, s1 = epochs[0].t, epochs[-1].t
    else:
        lat0, lon0 = epochs[0].lat, epochs[0].lon
        points = [east_north(e.lat, e.lon, lat0, lon0) for e in epochs]
        seg["points"] = points
        seg["origin"] = (lat0, lon0)
        seg["distance"] = sum(math.hypot(b[0] - a[0], b[1] - a[1]) for a, b in zip(points, points[1:]))
        seg["speed"] = statistics.fmean(speeds) * KN_TO_MS
        rolling = [e for e in epochs if e.sog is not None and e.sog >= MOVING_KN
                   and e.cog is not None and e.hdt is not None and e.locked is not False]
        seg["rolling_n"] = len(rolling)
        if rolling:
            raw_offset, _ = circular([angle_diff(e.cog, e.hdt) for e in rolling])
            seg["implied_offset"] = angle_diff(raw_offset, 0.0)
            differences = [angle_diff(e.hdt + offset, e.cog) for e in rolling]
            mean, sd = circular(differences)
            seg["hdg_minus_cog"] = angle_diff(mean, 0.0)
            seg["hdg_minus_cog_sd"] = sd
        s0, s1 = start, end

    usable = [e for e in epochs if e.hdt is not None and e.locked is not False]
    with_heading = [e for e in epochs if e.hdt is not None]
    seg["lock_pct"] = 100.0 * len(usable) / len(with_heading) if with_heading and log["has_solution"] else None
    if usable and seg["kind"] == "still":
        mean, sd = circular([e.hdt for e in usable])
        seg["hdg_raw"], seg["hdg"], seg["hdg_sd"], seg["hdg_n"] = mean, (mean + offset) % 360.0, sd, len(usable)
    lengths = [s[2] for s in log["solutions"] if s0 <= s[0] <= s1 and s[1]]
    if lengths:
        seg["baseline"] = statistics.fmean(lengths)
        seg["baseline_sd_mm"] = statistics.pstdev(lengths) * 1000.0
        seg["pitch"] = statistics.fmean(s[3] for s in log["solutions"] if s0 <= s[0] <= s1 and s[1])
    return seg


def against_reference(seg, ref):
    east, north = east_north(seg["lat"], seg["lon"], ref[0], ref[1])
    radial = [math.hypot(x + east, y + north) for x, y in seg["points"]]
    return {"east": east, "north": north, "offset": math.hypot(east, north),
            "r50": statistics.median(radial), "r95": percentile(radial, 95), "max": max(radial),
            "drms2": 2.0 * math.sqrt(statistics.fmean(r * r for r in radial))}


def against_route(seg, route):
    lat0, lon0 = seg["origin"]
    line = [east_north(lat, lon, lat0, lon0) for lat, lon in route]
    distances = [min(point_to_segment(p, a, b) for a, b in zip(line, line[1:])) for p in seg["points"]]
    return {"mean": statistics.fmean(distances), "p95": percentile(distances, 95), "max": max(distances),
            "line": line}


def home_base_accounting(tx, rx):
    """Match what the cart sent with what home base logged, by sequence number and GNSS time."""
    sent = {(m.get("seq"), m.get("t")) for m in tx if m.get("type") == "nav"}
    arrivals, positions, delays, seen, timed = [], [], [], set(), set()
    fields = {"speed": 0, "course or heading": 0, "fix status": 0, "link status": 0, "power status": 0}
    for m in rx:
        key = (m.get("seq"), m.get("t"))
        if m.get("type") != "nav" or key not in sent or key in seen:
            continue
        try:
            arrived = iso_seconds(m["_rx"]["t"])
        except (KeyError, ValueError):
            continue
        seen.add(key)
        arrivals.append(arrived)
        # A record that repeats an earlier GNSS time was sent while the receiver was silent (unplugged,
        # or between power cycles). Its time stamp is old by construction, so it is not a delay sample.
        if m.get("t") and m["t"] not in timed:
            timed.add(m["t"])
            delays.append((arrived - iso_seconds(m["t"])) * 1000.0)
        nav = m.get("nav") or {}
        if nav.get("lat") is not None and nav.get("lon") is not None:
            positions.append(arrived)
        fields["speed"] += nav.get("sog_kn") is not None
        fields["course or heading"] += nav.get("cog_deg") is not None or nav.get("hdg_deg") is not None
        fields["fix status"] += nav.get("fix") is not None
        fields["link status"] += bool(m.get("link"))
        fields["power status"] += bool(m.get("pwr"))
    arrivals.sort()
    positions.sort()
    gaps = [b - a for a, b in zip(positions, positions[1:])]
    return {"sent": len(sent), "received": len(seen), "arrivals": arrivals, "positions": len(positions),
            "delays": delays, "longest_gap": max(gaps) if gaps else None, "fields": fields}


# ------------------------------------------------------------------ report text

# ------------------------------------------------------------------ motors

MOTOR_KEYS = ("us", "cmd_a", "a", "in_a", "v", "w", "erpm", "fet_c", "fault")
NOT_RUNNING = ("no report", "outputs off", "motor program not running")


def _number(value):
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _side(get):
    block = {key: _number(get(key)) for key in MOTOR_KEYS}
    return block if any(v is not None for v in block.values()) else None


def motor_samples(status, skew, rx, csv_paths, run_from, run_to):
    """
    About one sample a second of what the motors were told and what a controller measured, on true time.
    Taken from the first source that has any: the hub's own log (the watcher reported to the hub, or the
    hub read a controller), a watcher log (motors_*.csv), or reports the watcher sent straight to home base.
    """
    samples = []
    for row in status:
        state = (row.get("mot_state") or "").strip()
        if state:
            samples.append({"t": row["_t"] - skew, "state": state,
                            "l": _side(lambda k: row.get(f"mot_l_{k}")), "r": _side(lambda k: row.get(f"mot_r_{k}"))})
    if any(s["state"] != "no report" for s in samples):
        return samples, "the hub's log"
    samples = []
    for path in csv_paths:
        try:
            with open(path, newline="", encoding="utf-8") as fh:
                for row in csv.DictReader(fh):
                    t = _number(row.get("time_unix"))
                    if t is None or not run_from <= t <= run_to:
                        continue
                    samples.append({"t": t, "state": (row.get("state") or "").strip(),
                                    "l": _side(lambda k: row.get(f"left_{k}")), "r": _side(lambda k: row.get(f"right_{k}"))})
        except OSError:
            continue
    if samples:
        samples.sort(key=lambda s: s["t"])
        return samples, "the watcher's log on the motor computer (" + ", ".join(os.path.basename(p) for p in csv_paths) + ")"
    for m in rx:
        if m.get("type") != "prop":
            continue
        try:
            t = iso_seconds(m["_rx"]["t"])
        except (KeyError, ValueError):
            continue
        if run_from <= t <= run_to:
            samples.append({"t": t, "state": (m.get("state") or "").strip(),
                            "l": _side((m.get("l") or {}).get), "r": _side((m.get("r") or {}).get)})
    samples.sort(key=lambda s: s["t"])
    return samples, "reports the watcher sent straight to home base (not through the hub or Starlink)"


def driven(block, state):
    """True while this motor is being driven forward. A controller's own reading wins over the command."""
    if not block:
        return False
    if block.get("a") is not None:
        return block["a"] > 0.3
    return state not in NOT_RUNNING and block.get("us") is not None and block["us"] > 1510.0


def command_key(sample):
    left, right = sample["l"] or {}, sample["r"] or {}
    return (None if left.get("us") is None else round(left["us"]), None if right.get("us") is None else round(right["us"]))


def longest_drive(samples, max_gap=90.0):
    """
    The longest stretch with both motors driven at one unchanged command.

    The watcher can be stopped and started without the motors noticing, so a silence of up to max_gap
    seconds is bridged when the command is the same on both sides of it. Returns a dict, or None.
    """
    best = None
    run = None
    for i, sample in enumerate(samples):
        on = driven(sample["l"], sample["state"]) and driven(sample["r"], sample["state"])
        if on and run is not None and command_key(sample) == run["key"] and sample["t"] - samples[i - 1]["t"] <= max_gap:
            gap = sample["t"] - samples[i - 1]["t"]
            if gap > 5.0:
                run["gaps"] += 1
                run["longest_gap"] = max(run["longest_gap"], gap)
            run["last"] = i
        elif on:
            run = {"first": i, "last": i, "key": command_key(sample), "gaps": 0, "longest_gap": 0.0}
        else:
            run = None
        if run is not None:
            run["length"] = samples[run["last"]]["t"] - samples[run["first"]]["t"]
            if best is None or run["length"] > best["length"]:
                best = dict(run)
    return best


def build_report(args):
    target = args.run.rstrip("/\\")
    if os.path.isdir(target):
        log_path = os.path.join(target, "receiver.log")
        out_dir = os.path.join(target, "report")
        status = read_status(os.path.join(target, "status.csv"))
        tx = read_jsonl(os.path.join(target, "tx.jsonl"))
    else:
        log_path = target
        out_dir = os.path.splitext(target)[0] + "_report"
        status, tx = [], []
    if not os.path.isfile(log_path):
        sys.exit(f"No receiver log at {log_path}")
    os.makedirs(out_dir, exist_ok=True)

    log = read_receiver_log(log_path)
    if log["start"] is None:
        sys.exit("The log is empty.")
    day = datetime.fromtimestamp(log["start"]).strftime("%Y-%m-%d")
    offset = args.heading_offset
    out = []
    checks = []
    w = out.append

    w("N.E.M.O. navigation and link test report")
    w(f"Source: {log_path}")
    w(f"Logged {day} {clock(log['start'])} to {clock(log['end'])} ({hms(log['end'] - log['start'])}), PC clock")
    # The log's clock times were written by the cart computer. Read on this computer they can sit
    # hours from true time (another time zone, or a Pi whose clock was never set). GNSS time in the
    # same log gives the difference, so the home-base logs can still be lined up with the run.
    skew = log["skew"]
    if abs(skew) > 5.0:
        w(f"The cart computer's clock reads {skew / 3600.0:+.2f} h from GNSS time on this computer (another time zone,")
        w("or a clock that was not set). Clock times in this report are the cart computer's own.")
        w("Home-base commands are matched to the run on GNSS time.")
    # Placed on GNSS time, the run is known to within the home-base clock's error, so a few seconds of
    # slack is enough and a run started under a minute after another does not pick up its commands.
    slack = 5.0 if log["aligned"] else 60.0
    run_from, run_to = log["start"] - skew - slack, log["end"] - skew + slack
    w("")

    # ---- receiver output
    w("RECEIVER OUTPUT")
    duration = max(log["powered"], 1e-9)
    nmea = sum(n for kind, n in log["counts"].items() if kind != "UNIHEADINGA")
    w(f"  Lines logged: {log['lines']:,} ({nmea:,} NMEA sentences)   failed checksum: {log['bad']}"
      f"   receiver powered for {hms(duration)}")
    for kind in ("GGA", "RMC", "VTG", "HDT", "GST"):
        n = log["counts"].get(kind, 0)
        w(f"  {kind}: {n:>7,}   {n / duration:5.2f} per second")
    missing, expected, step = missing_epochs(log["epochs"])
    if step:
        w(f"  Position epochs: {expected - missing:,} logged of {expected:,} produced "
          f"({100.0 * missing / expected:.2f}% missing), one every {step:.2f} s")
    valid = log["counts"].get("GGA", 0) > 0 and log["counts"].get("RMC", 0) > 0 and log["bad"] == 0
    checks.append(("ER21", "GGA and RMC present, no checksum failures",
                   f"GGA {log['counts'].get('GGA', 0):,}, RMC {log['counts'].get('RMC', 0):,}, "
                   f"{log['bad']} failed", valid))
    w("")

    # ---- time to first fix
    cycles = power_cycles(log)
    w("TIME TO FIRST FIX (from the moment the port appears, about 1 to 2 s after power is applied)")
    for i, c in enumerate(cycles, 1):
        fix = "no fix" if c["ttff"] is None else f"{c['ttff']:5.1f} s"
        heading = "no lock" if c["tth"] is None else f"{c['tth']:5.1f} s"
        off = "" if c["off"] is None else f"   off for {c['off'] / 60.0:.0f} min before"
        w(f"  Power cycle {i} at {clock(c['opened'])}:   first fix {fix}   first locked heading {heading}{off}")
        if c["ttff"] is not None and c["ttff"] < 2.0:
            w("    The receiver already had a fix when the port opened, so this is not a power-on time.")
    cycles = [c for c in cycles if c["ttff"] is None or c["ttff"] >= 2.0]
    ttffs = [c["ttff"] for c in cycles if c["ttff"] is not None]
    if ttffs:
        checks.append(("ER16", "every fix under 60 s", ", ".join(f"{t:.1f} s" for t in ttffs),
                       all(t < 60.0 for t in ttffs) and len(ttffs) == len(cycles)))
    w("")

    # ---- segments
    segments = [analyse_segment(log, label, a, b, args.trim, offset)
                for label, a, b in split_segments(log, args.window, day)]
    still = [s for s in segments if s["kind"] == "still"]
    moving = [s for s in segments if s["kind"] == "moving"]
    ref = bearings = None
    if args.ref:
        ref = tuple(float(v) for v in args.ref.split(","))
    if args.bearings:
        bearings = {k.strip().lower(): float(v) for k, v in (item.split("=") for item in args.bearings.split(","))}

    if still:
        w("CART STILL: position scatter and heading" + (f" (heading offset {offset:+.1f} deg applied)" if offset else ""))
        w(f"  {'mark':<18}{'time':>9}{'used s':>7}{'fixes':>7}{'sats':>6}{'CEP m':>8}{'R95 m':>8}{'2DRMS m':>9}"
          f"{'heading':>9}{'sd':>6}{'lock %':>8}{'baseline m':>12}")
        for s in still:
            heading = f"{s['hdg']:9.2f}{s['hdg_sd']:6.2f}" if "hdg" in s else f"{'--':>9}{'--':>6}"
            lock = f"{s['lock_pct']:8.1f}" if s.get("lock_pct") is not None else f"{'--':>8}"
            base = f"{s['baseline']:12.4f}" if "baseline" in s else f"{'--':>12}"
            w(f"  {s['label'][:17]:<18}{clock(s['start']):>9}{s['used_s']:7.0f}{s['n']:7d}{s['sats']:6.1f}"
              f"{s['cep']:8.3f}{s['r95']:8.3f}{s['drms2']:9.3f}{heading}{lock}{base}")
        for s in still:
            if s["steady_pct"] < 80.0:
                w(f"  Note: {s['label'][:17]} used {s['steady_pct']:.0f}% of the segment. The heading moved more than"
                  f" {STEADY_DEG:.0f} deg during the rest (cart being turned, or label typed early).")
        w("  CEP: half the fixes fall within this distance of their own mean. R95: 95% do. 2DRMS: twice the")
        w("  horizontal RMS scatter. These measure repeatability. Accuracy needs a known point (--ref).")
        w(f"  Each row uses the longest stretch where the heading stayed within {STEADY_DEG:.0f} deg of its median.")
        if not log["has_solution"]:
            w("  UNIHEADINGA was not in the log, so heading lock could not be confirmed.")
        w("")
        w("  Mean position of each still segment:")
        for s in still:
            w(f"    {s['label'][:17]:<18}{s['lat']:.8f}, {s['lon']:.8f}")
        w("")
        headed = [s for s in still if "hdg" in s]
        if len(headed) > 1:
            w("  Change in mean heading between consecutive still segments:")
            for a, b in zip(headed, headed[1:]):
                w(f"    {a['label'][:17]} -> {b['label'][:17]}: {angle_diff(b['hdg'], a['hdg']):+8.2f} deg")
            w("")
        if headed:
            worst = max(s["hdg_sd"] for s in headed)
            checks.append(("Heading", "repeatability, 1 sigma, worst still segment", f"{worst:.2f} deg", None))
        lengths = [s["baseline"] for s in still if "baseline" in s]
        if lengths:
            w(f"  Antenna spacing measured by the receiver: {statistics.fmean(lengths):.4f} m"
              f" ({statistics.fmean(lengths) / 0.0254:.2f} in). Compare with the tape.")
            w("")

    if ref and still:
        wanted = args.ref_mark.lower() if args.ref_mark else None
        chosen = [s for s in still if (s["label"].lower() == wanted if wanted else s["label"].lower().startswith("ref"))]
        if not chosen and len(still) == 1:
            chosen = still
        w(f"ACCURACY AGAINST THE REFERENCE POINT {ref[0]:.8f}, {ref[1]:.8f}")
        if not chosen:
            w("  No still segment matches the reference mark. Use --ref-mark LABEL.")
        for s in chosen:
            r = against_reference(s, ref)
            s["ref"] = r
            w(f"  {s['label']}: mean position is {r['offset']:.2f} m from the reference"
              f" ({r['east']:+.2f} m east, {r['north']:+.2f} m north)")
            w(f"    50% of fixes within {r['r50']:.2f} m, 95% within {r['r95']:.2f} m, worst {r['max']:.2f} m,"
              f" 2DRMS about the reference {r['drms2']:.2f} m")
            checks.append(("Accuracy", "2DRMS about the known point at or under 5 m", f"{r['drms2']:.2f} m",
                           r["drms2"] <= 5.0))
        w("  The reference's own uncertainty adds to these figures. State where its coordinates came from.")
        w("")

    if bearings and still:
        w("HEADING AGAINST KNOWN BEARINGS")
        errors = []
        for s in still:
            known = bearings.get(s["label"].lower())
            if known is None or "hdg" not in s:
                continue
            error = angle_diff(s["hdg"], known)
            errors.append(abs(error))
            w(f"  {s['label'][:17]:<18} known {known:7.2f}   measured {s['hdg']:7.2f}   error {error:+6.2f} deg")
        if errors:
            checks.append(("Heading", "within 2 deg of each known bearing", f"worst {max(errors):.2f} deg",
                           max(errors) <= 2.0))
        else:
            w("  No mark matched a bearing label.")
        w("")

    route = None
    if args.route:
        with open(args.route, newline="", encoding="utf-8") as fh:
            route = []
            for row in csv.reader(fh):
                try:
                    route.append((float(row[0]), float(row[1])))
                except (ValueError, IndexError):
                    continue
    if moving:
        w("CART MOVING: heading against course over ground")
        w(f"  {'mark':<18}{'time':>9}{'secs':>6}{'dist m':>8}{'m/s':>6}{'samples':>9}{'hdg-course':>12}{'sd':>6}"
          f"{'implied offset':>16}")
        for s in moving:
            if s.get("rolling_n"):
                tail = f"{s['rolling_n']:9d}{s['hdg_minus_cog']:+12.2f}{s['hdg_minus_cog_sd']:6.2f}{s['implied_offset']:+16.2f}"
            else:
                tail = f"{0:9d}{'--':>12}{'--':>6}{'--':>16}"
            w(f"  {s['label'][:17]:<18}{clock(s['start']):>9}{s['end'] - s['start']:6.0f}{s['distance']:8.1f}"
              f"{s['speed']:6.2f}{tail}")
        w(f"  Samples are those faster than {MOVING_KN} kn with a locked heading. Course comes from the receiver's")
        w("  velocity, heading from the two antennas, so the two are independent measurements.")
        w("  Implied offset is the --heading-offset that would make heading equal course when rolling straight ahead.")
        rolled = [s for s in moving if s.get("rolling_n", 0) >= 20]
        if rolled:
            worst = max(abs(s["hdg_minus_cog"]) for s in rolled)
            checks.append(("Heading", "agrees with course over ground while rolling, within 2 deg",
                           f"worst mean difference {worst:.2f} deg", worst <= 2.0))
        if route and len(route) > 1:
            w("")
            w("  Distance of the logged track from the planned route:")
            for s in moving:
                r = against_route(s, route)
                s["route"] = r
                w(f"    {s['label'][:17]:<18} mean {r['mean']:.2f} m   95% within {r['p95']:.2f} m   worst {r['max']:.2f} m")
            worst = max(s["route"]["p95"] for s in moving)
            checks.append(("Track", "95% of the track within 5 m of the route", f"{worst:.2f} m", worst <= 5.0))
        w("")

    # ---- link, power and computer, from status.csv
    link_rtt = numbers(status, "link_rtt_ms")
    base_rtt = numbers(status, "base_rtt_ms")
    online = numbers(status, "link_online")
    if online:
        w("LINK, MEASURED ON THE CART")
        up = sum(1 for _, v in online if v > 0)
        w(f"  Internet reachable {up:,} of {len(online):,} s ({100.0 * up / len(online):.2f}%)")
        dish = numbers(status, "dish")
        if dish:
            w(f"  Starlink dish seen on the local network: {'yes' if dish[-1][1] > 0 else 'no'}")
        if link_rtt:
            values = [v for _, v in link_rtt]
            w(f"  Internet round trip: median {statistics.median(values):.0f} ms, 95th percentile "
              f"{percentile(values, 95):.0f} ms, longest {max(values):.0f} ms")
        if base_rtt:
            values = [v for _, v in base_rtt]
            w(f"  Round trip to home base: median {statistics.median(values):.0f} ms, 95th percentile "
              f"{percentile(values, 95):.0f} ms, longest {max(values):.0f} ms, over {len(values):,} s")
            checks.append(("ER15", "round trip to home base under 10 s", f"longest {max(values) / 1000.0:.3f} s",
                           max(values) < 10000.0))
        else:
            w("  Home base never answered during this run.")
        w("")

    solar = numbers(status, "solar_w")
    if solar:
        w("POWER, FROM THE CHARGE CONTROLLER BROADCAST")
        values = [v for _, v in solar]
        w(f"  Solar input: lowest {min(values):.0f} W, mean {statistics.fmean(values):.0f} W, highest {max(values):.0f} W,"
          f" over {hms(len(values))}")
        w(f"  Energy from the readings: {sum(values) / 3600.0:.0f} Wh")
        harvest = [v for _, v in numbers(status, "yield_wh")]
        if harvest:
            w(f"  Charger's own counter over the same time: {harvest[-1] - harvest[0]:.0f} Wh (10 Wh steps)")
        volts = [v for _, v in numbers(status, "v_bus")]
        amps = [v for _, v in numbers(status, "charge_a")]
        if volts:
            w(f"  Bus voltage: {min(volts):.2f} to {max(volts):.2f} V")
        if amps:
            w(f"  Charge current: mean {statistics.fmean(amps):.1f} A, highest {max(amps):.1f} A")
        w("")

    level = numbers(status, "soc_pct")
    battery_amps = [v for _, v in numbers(status, "i_bus_a")]
    if level or battery_amps:
        w("BATTERIES")
        if level:
            typed = any(row.get("soc_src") == "typed" for row in status)
            w(f"  Charge level: {level[0][1]:.0f}% at {clock(level[0][0])}, {level[-1][1]:.0f}% at {clock(level[-1][0])}"
              + ("   (typed in from the Epoch app)" if typed else "   (read from the batteries over Bluetooth)"))
        if battery_amps:
            w(f"  Battery current, positive is out of the batteries: mean {statistics.fmean(battery_amps):+.1f} A, "
              f"from {min(battery_amps):+.1f} to {max(battery_amps):+.1f} A")
        w("")

    # ---- home-base logs are needed here already: the motor reports may have gone straight to home base
    home_paths, cmd_paths = expand(args.home), expand(args.cmd)
    motor_paths = expand(getattr(args, "motors", None))
    if os.path.isdir(target):
        nearby = os.path.dirname(os.path.abspath(target))
        home_paths = home_paths or sorted(glob.glob(os.path.join(nearby, "rx_*.jsonl")))
        cmd_paths = cmd_paths or sorted(glob.glob(os.path.join(nearby, "cmd_*.jsonl")))
        motor_paths = motor_paths or sorted(glob.glob(os.path.join(nearby, "motors_*.csv")))
    rx_all = []
    for path in home_paths:
        rx_all.extend(read_jsonl(path))

    motors, motor_source = motor_samples(status, skew, rx_all, motor_paths, run_from, run_to)
    if motors:
        cart = {}
        for row in status:
            cart[int(round(row["_t"] - skew))] = row

        def cart_rows(group):
            """The hub's rows for the same seconds, for solar power, charge current and bus voltage."""
            found = []
            for sample in group:
                second = int(round(sample["t"]))
                row = cart.get(second) or cart.get(second - 1) or cart.get(second + 1)
                if row is not None:
                    found.append(row)
            return found

        def mean(values):
            values = [v for v in values if v is not None]
            return statistics.fmean(values) if values else None

        def column(rows, key):
            return mean(v for _, v in numbers(rows, key))

        def show(value, digits, unit=""):
            return "--" if value is None else f"{value:.{digits}f}{unit}"

        def amps(group, side):
            measured = mean((s[side] or {}).get("a") for s in group)
            if measured is not None:
                return f"{measured:.2f} m"
            return show(mean((s[side] or {}).get("cmd_a") for s in group), 2, " c")

        w("MOTORS, BY COMMAND (in the order the commands were first given)")
        w(f"  Source: {motor_source}")
        w(f"    {'command':<26}{'time':>9}  {'left A':>7} {'right A':>7}  {'L in W':>6} {'R in W':>6}  "
          f"{'solar W':>7}  {'charge A':>8}  {'bus V':>6}")
        by_command = {}
        for sample in motors:
            by_command.setdefault(sample["state"] or "controllers only", []).append(sample)
        for command, group in sorted(by_command.items(), key=lambda item: item[1][0]["t"]):
            rows = cart_rows(group)
            w(f"    {command[:25]:<26}{hms(len(group)):>9}  {amps(group, 'l'):>7} {amps(group, 'r'):>7}  "
              f"{show(mean((s['l'] or {}).get('w') for s in group), 0):>6} {show(mean((s['r'] or {}).get('w') for s in group), 0):>6}  "
              f"{show(column(rows, 'solar_w'), 0):>7}  {show(column(rows, 'charge_a'), 1):>8}  {show(column(rows, 'v_bus'), 2):>6}")
        w("    m: motor current measured by the controller.  c: commanded (the menu's setpoint), not a measurement.")
        w("    In W is the power into that controller, measured by it. Solar, charge and bus are the hub's readings")
        w("    for the same seconds.")

        both = sum(1 for sample in motors if driven(sample["l"], sample["state"]) and driven(sample["r"], sample["state"]))
        stretch = longest_drive(motors)
        if stretch:
            group = motors[stretch["first"]:stretch["last"] + 1]
            first, last, length = group[0], group[-1], stretch["length"]
            w(f"  Both motors driven: {hms(both)} in total. Longest stretch at one unchanged command: {hms(length)},")
            w(f"    from {clock(first['t'])} to {clock(last['t'])}"
              + (f". The watcher was silent {stretch['gaps']} time(s) inside it, longest {stretch['longest_gap']:.0f} s,"
                 " with the same command before and after" if stretch["gaps"] else ""))
            asked = [(first[side] or {}).get("cmd_a") for side in ("l", "r")]
            if None not in asked:
                w(f"    Commanded the whole time: left {asked[0]:.2f} A, right {asked[1]:.2f} A")
            elif None not in stretch["key"]:
                w(f"    Commanded the whole time: pulse widths left {stretch['key'][0]} us, right {stretch['key'][1]} us")
            faulted, read = False, []
            for side, name in (("l", "Left"), ("r", "Right")):
                current = [s[side]["a"] for s in group if s[side] and s[side].get("a") is not None]
                if not current:
                    continue
                read.append(name.lower())
                power = mean((s[side] or {}).get("w") for s in group)
                volts = [s[side]["v"] for s in group if s[side] and s[side].get("v") is not None]
                heat = [s[side]["fet_c"] for s in group if s[side] and s[side].get("fet_c") is not None]
                faults = sorted({int(s[side]["fault"]) for s in group if s[side] and s[side].get("fault")})
                faulted = faulted or bool(faults)
                w(f"    {name} controller, measured over {len(current):,} readings: motor current mean {statistics.fmean(current):.2f} A "
                  f"({min(current):.2f} to {max(current):.2f}), power in {show(power, 1, ' W')}")
                w(f"      input {show(min(volts) if volts else None, 1)} to {show(max(volts) if volts else None, 1)} V, "
                  f"controller temperature {show(min(heat) if heat else None, 1)} to {show(max(heat) if heat else None, 1)} C, "
                  f"fault codes: {', '.join(map(str, faults)) if faults else 'none'}")
                if power is not None:
                    w(f"      energy into this controller over the stretch: {power * length / 3600.0:.1f} Wh")
            unread = [name for name in ("left", "right") if name not in read]
            if len(unread) == 2:
                w("    No controller was read. That the props turned the whole time rests on the command, the video")
                w("    and whoever watched the tote.")
            elif unread:
                w(f"    The {unread[0]} controller was not read. That its prop turned the whole time rests on the command,")
                w("    the video and whoever watched the tote.")
            # A verdict needs an hour and a reading from both controllers. A fault code is a fail whoever saw it.
            verdict = False if faulted else (True if length >= 3600.0 and not unread else None)
            detail = f"{hms(length)} at one command"
            detail += f", {' and '.join(read)} controller read, " + ("FAULT CODE SEEN" if faulted else "no fault") if read else ", commanded only"
            if unread and read:
                detail += f", {unread[0]} not read"
            checks.append(("ER20", "both motors one hour in water at one current, no fault", detail, verdict))
        else:
            w("  Both motors were never driven at the same time in this run.")
        w("")

    cpu = [v for _, v in numbers(status, "cpu_c")]
    low = numbers(status, "undervolt")
    v5 = [v for _, v in numbers(status, "v5_in")]
    if cpu or low or v5:
        w("CART COMPUTER")
        if cpu:
            w(f"  CPU temperature: {min(cpu):.1f} to {max(cpu):.1f} C")
        if v5:
            w(f"  5 V input, the Pi 5's own reading every 2 s: lowest {min(v5):.3f} V, mean {statistics.fmean(v5):.3f} V,"
              f" highest {max(v5):.3f} V")
            w("    Check it once against the meter at the Pi's input. The pass band is 4.75 to 5.25 V.")
            checks.append(("ER9", "Pi 5 V input within 4.75 to 5.25 V the whole run (the Pi's own reading)",
                           f"{min(v5):.2f} to {max(v5):.2f} V", min(v5) >= 4.75 and max(v5) <= 5.25))
        if low:
            dipped = sum(1 for _, v in low if v > 0)
            seen = any(v > 0 for _, v in numbers(status, "undervolt_seen"))
            w(f"  5 V supply under-voltage flag set during {dipped} of {len(low):,} s"
              + ("" if not seen or dipped else " (a dip happened before this run, since boot)"))
            checks.append(("ER9", "Pi 5 V supply never flagged low during the run", f"{dipped} s flagged", dipped == 0))
        w("")

    # ---- home base
    home = None
    if home_paths and tx:
        home = home_base_accounting(tx, rx_all)
        w("TELEMETRY AT HOME BASE")
        lost = home["sent"] - home["received"]
        w(f"  Records sent by the cart: {home['sent']:,}   received at home base: {home['received']:,}"
          f"   lost: {lost:,} ({100.0 * lost / max(home['sent'], 1):.2f}%)")
        if home["arrivals"]:
            span = home["arrivals"][-1] - home["arrivals"][0]
            w(f"  First to last arrival: {hms(span)}   records with a position: {home['positions']:,}")
        if home["arrivals"] and home["longest_gap"] is not None:
            w(f"  Longest gap between positions: {home['longest_gap']:.1f} s")
            if span < 3600.0:
                w("  The run is shorter than 60 min, so ER12 is reported without a verdict.")
            checks.append(("ER12", "no gap over 3,600 s between positions at home base, over 60 min or more",
                           f"longest gap {home['longest_gap']:.1f} s over {hms(span)}",
                           home["longest_gap"] < 3600.0 if span >= 3600.0 else None))
        if home["delays"]:
            d = home["delays"]
            if -1000.0 <= statistics.median(d) <= 3600000.0:
                w(f"  Delay from GNSS time to arrival: median {statistics.median(d):.0f} ms, 95th percentile "
                  f"{percentile(d, 95):.0f} ms, longest {max(d):.0f} ms")
                w("  This includes any error in the home-base computer's clock. Set it to network time first.")
                checks.append(("ER15", "telemetry delay under 10 s", f"longest {max(d) / 1000.0:.3f} s",
                               max(d) < 10000.0))
            else:
                w(f"  Delay from GNSS time to arrival cannot be used: the median is {statistics.median(d) / 1000.0:.0f} s,")
                w("  so the home-base clock is wrong or this run was a replay. Use the round-trip figures instead.")
        w("  Fields present in the records home base logged:")
        for name, n in home["fields"].items():
            w(f"    {name:<20}{n:,} of {home['received']:,}")
        complete = all(n > 0 for name, n in home["fields"].items() if name != "power status")
        power = home["fields"]["power status"] > 0
        checks.append(("ER17", "speed, direction and status in the cart log and the home-base log",
                       "all present" if complete and power else
                       "speed, direction, fix and link present; no power status" if complete else "fields missing",
                       complete and power))
        w("")
    if cmd_paths:
        events = []
        for path in cmd_paths:
            events.extend(read_jsonl(path))
        acks = [e for e in events if e.get("event") == "ack" and e.get("rtt_ms") is not None
                and run_from <= iso_seconds(e["t"]) <= run_to]
        sends = [e for e in events if e.get("event") == "sent"
                 and run_from <= iso_seconds(e["t"]) <= run_to]
        w("COMMANDS FROM HOME BASE")
        w(f"  Sent: {len(sends)}   acknowledged by the cart: {len(acks)}")
        if acks:
            times = [e["rtt_ms"] for e in acks]
            w(f"  Round trip, send to acknowledgement: median {statistics.median(times):.0f} ms, "
              f"longest {max(times):.0f} ms")
            kinds = sorted({e["cmd"] for e in acks})
            w(f"  Commands exercised: {', '.join(kinds)}")
            checks.append(("ER15", "command round trip under 10 s", f"longest {max(times) / 1000.0:.3f} s over {len(times)}",
                           max(times) < 10000.0 and len(acks) == len(sends)))
        w("")

    # ---- summary of checks
    w("CHECKS")
    for name, what, value, passed in checks:
        verdict = "    " if passed is None else ("PASS" if passed else "FAIL")
        w(f"  {verdict}  {name:<9}{what}: {value}")
    w("")

    text = "\n".join(out)
    with open(os.path.join(out_dir, "report.txt"), "w", encoding="utf-8") as fh:
        fh.write(text + "\n")
    figures = []
    if not args.no_plots:
        figures = draw_figures(out_dir, log, segments, status, home, ref, route, offset)
    return text, out_dir, figures


# ------------------------------------------------------------------ figures

INK, INK2, MUTED = "#0b0b0b", "#52514e", "#898781"
GRID, AXIS, SURFACE = "#e1e0d9", "#c3c2b7", "#ffffff"
BLUE, ORANGE = "#2a78d6", "#eb6834"


def draw_figures(out_dir, log, segments, status, home, ref, route, offset):
    try:
        import matplotlib
        matplotlib.use("Agg")
        import matplotlib.pyplot as plt
        from matplotlib.dates import DateFormatter
    except ImportError:
        print("matplotlib is not installed: figures skipped (pip install matplotlib).")
        return []

    plt.rcParams.update({
        "font.family": "sans-serif", "font.size": 11, "text.color": INK,
        "axes.edgecolor": AXIS, "axes.labelcolor": INK2, "axes.titlesize": 13, "axes.titleweight": "bold",
        "axes.titlelocation": "left", "axes.spines.top": False, "axes.spines.right": False,
        "axes.grid": True, "grid.color": GRID, "grid.linewidth": 0.8, "axes.axisbelow": True,
        "xtick.color": MUTED, "ytick.color": MUTED, "xtick.labelcolor": INK2, "ytick.labelcolor": INK2,
        "figure.facecolor": SURFACE, "axes.facecolor": SURFACE, "savefig.facecolor": SURFACE,
        "legend.frameon": False, "lines.linewidth": 2.0, "lines.solid_capstyle": "round",
    })
    made = []
    stamp = lambda t: datetime.fromtimestamp(t)
    short_run = (log["end"] - log["start"]) < 600

    def time_axis(ax):
        ax.xaxis.set_major_formatter(DateFormatter("%H:%M:%S" if short_run else "%H:%M"))

    def save(fig, name):
        path = os.path.join(out_dir, name)
        fig.savefig(path, dpi=200, bbox_inches="tight")
        plt.close(fig)
        made.append(path)

    # heading over time
    locked = [e for e in log["epochs"] if e.hdt is not None and e.locked is not False and e.fix > 0]
    if len(locked) > 10:
        fig, ax = plt.subplots(figsize=(9, 4.2))
        xs, ys, last = [], [], None
        for e in locked:
            value = (e.hdt + offset) % 360.0
            if last is not None and (abs(value - last[1]) > 20 or e.t - last[0] > 2.0):
                xs.append(stamp(e.t))
                ys.append(float("nan"))
            xs.append(stamp(e.t))
            ys.append(value)
            last = (e.t, value)
        ax.plot(xs, ys, color=BLUE)
        labelled = []
        for s in segments:
            if s["kind"] != "still" or "hdg" not in s:
                continue
            if any(s["start"] < b and a < s["end"] for a, b in labelled):
                continue                # a --window laid over a marked segment: label it once
            labelled.append((s["start"], s["end"]))
            middle = stamp((s["start"] + s["end"]) / 2)
            below = s["hdg"] > 290
            ax.annotate(f"{s['label'][:14]}\n{s['hdg']:.1f}° ± {s['hdg_sd']:.1f}°", (middle, s["hdg"]),
                        textcoords="offset points", xytext=(0, -34 if below else 12), ha="center",
                        color=INK, fontsize=10)
        ax.set_ylim(0, 360)
        ax.set_yticks(range(0, 361, 90))
        ax.set_ylabel("Heading, degrees true")
        time_axis(ax)
        ax.set_title("Dual-antenna heading, locked solutions only")
        save(fig, "heading.png")

    # position scatter for each still segment
    for s in segments:
        if s["kind"] != "still" or s["n"] < 20:
            continue
        fig, ax = plt.subplots(figsize=(5.6, 5.6))
        xs = [p[0] for p in s["points"]]
        ys = [p[1] for p in s["points"]]
        ax.scatter(xs, ys, s=7, color=BLUE, alpha=0.35, linewidths=0, label=f"{s['n']:,} fixes")
        import matplotlib.patches as patches
        for radius, text, side in ((s["cep"], f"CEP {s['cep']:.2f} m", -1), (s["drms2"], f"2DRMS {s['drms2']:.2f} m", 1)):
            ax.add_patch(patches.Circle((0, 0), radius, fill=False, edgecolor=INK2, linewidth=1.2))
            ax.annotate(text, (radius * 0.7071, side * radius * 0.7071), textcoords="offset points",
                        xytext=(6, 6 * side), va="bottom" if side > 0 else "top", color=INK, fontsize=10)
        ax.scatter([0], [0], s=70, color=BLUE, edgecolors=SURFACE, linewidths=2, zorder=5, label="Mean of the fixes")
        reach = max(s["drms2"], s["r95"]) * 1.5
        if "ref" in s:
            r = s["ref"]
            ax.scatter([-r["east"]], [-r["north"]], s=90, marker="D", color=ORANGE, edgecolors=SURFACE,
                       linewidths=2, zorder=6, label="Reference point")
            reach = max(reach, r["offset"] * 1.25)
        ax.set_xlim(-reach, reach)
        ax.set_ylim(-reach, reach)
        ax.set_aspect("equal")
        ax.set_xlabel("East of the mean, m")
        ax.set_ylabel("North of the mean, m")
        ax.set_title(f"Position scatter, cart still ({s['label'][:20]})")
        ax.legend(loc="upper left", fontsize=10)
        safe = "".join(c if c.isalnum() else "_" for c in s["label"])[:24]
        save(fig, f"scatter_{safe}.png")

    # track of each moving segment
    for s in segments:
        if s["kind"] != "moving":
            continue
        fig, ax = plt.subplots(figsize=(7, 5.6))
        if "route" in s:
            line = s["route"]["line"]
            ax.plot([p[0] for p in line], [p[1] for p in line], color=ORANGE, label="Planned route")
        ax.plot([p[0] for p in s["points"]], [p[1] for p in s["points"]], color=BLUE, label="Logged track")
        ax.scatter([s["points"][0][0]], [s["points"][0][1]], s=70, color=BLUE, edgecolors=SURFACE, linewidths=2, zorder=5)
        ax.annotate("start", s["points"][0], textcoords="offset points", xytext=(8, 8), color=INK, fontsize=10)
        ax.set_aspect("equal", adjustable="datalim")
        ax.set_xlabel("East of the start, m")
        ax.set_ylabel("North of the start, m")
        ax.set_title(f"Logged track ({s['label'][:20]}), {s['distance']:.0f} m")
        if "route" in s:
            ax.legend(loc="best", fontsize=10)
        safe = "".join(c if c.isalnum() else "_" for c in s["label"])[:24]
        save(fig, f"track_{safe}.png")

    # link round trips over time
    base = numbers(status, "base_rtt_ms")
    net = numbers(status, "link_rtt_ms")
    if len(base) > 10 or len(net) > 10:
        fig, ax = plt.subplots(figsize=(9, 3.8))
        if net:
            ax.plot([stamp(t) for t, _ in net], [v for _, v in net], color=ORANGE, label="Cart to the internet")
        if base:
            ax.plot([stamp(t) for t, _ in base], [v for _, v in base], color=BLUE, label="Cart to home base and back")
        ax.set_ylim(bottom=0)
        ax.set_ylabel("Round trip, ms")
        time_axis(ax)
        ax.set_title("Link round-trip time, measured on the cart")
        ax.legend(loc="upper right", fontsize=10)
        save(fig, "link.png")

    # power: one panel per measure, never two scales on one axis
    panels = [(numbers(status, "solar_w"), "Solar input, W"), (numbers(status, "v_bus"), "Bus voltage, V"),
              (numbers(status, "charge_a"), "Charge current, A")]
    panels = [(data, title) for data, title in panels if len(data) > 10]
    if panels:
        fig, axes = plt.subplots(len(panels), 1, figsize=(9, 2.3 * len(panels) + 0.6), sharex=True, squeeze=False)
        for ax, (data, title) in zip(axes[:, 0], panels):
            ax.plot([stamp(t) for t, _ in data], [v for _, v in data], color=BLUE)
            ax.set_title(title, fontsize=11)
            if title.startswith("Solar") or title.startswith("Charge"):
                ax.set_ylim(bottom=0)
        time_axis(axes[-1, 0])
        fig.suptitle("Power status logged by the hub", x=0.06, ha="left", fontsize=13, fontweight="bold")
        fig.tight_layout()
        save(fig, "power.png")
    return made


def main():
    ap = argparse.ArgumentParser(description="Analyse a N.E.M.O. hub run", epilog=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("run", help="run folder made by nemo_hub.py, or a single receiver log file")
    ap.add_argument("--ref")
    ap.add_argument("--ref-mark")
    ap.add_argument("--bearings")
    ap.add_argument("--heading-offset", type=float, default=0.0)
    ap.add_argument("--route")
    ap.add_argument("--home", nargs="+")
    ap.add_argument("--cmd", nargs="+")
    ap.add_argument("--motors", nargs="+", help="watcher logs (motors_*.csv) copied from the motor computer")
    ap.add_argument("--window", action="append", default=[], type=lambda v: tuple(v.split("=", 1)))
    ap.add_argument("--trim", type=float, default=3.0)
    ap.add_argument("--nmea-out")
    ap.add_argument("--no-plots", action="store_true")
    args = ap.parse_args()

    text, out_dir, figures = build_report(args)
    print(text)
    if args.nmea_out:
        target = args.run.rstrip("/\\")
        source = os.path.join(target, "receiver.log") if os.path.isdir(target) else target
        print(f"Wrote {export_nmea(source, args.nmea_out):,} NMEA sentences to {args.nmea_out}")
    print(f"Saved: {os.path.join(out_dir, 'report.txt')}")
    for path in figures:
        print(f"       {path}")


if __name__ == "__main__":
    main()
