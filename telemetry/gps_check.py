#!/usr/bin/env python3
"""
GPS check: test the UM982 receiver by itself, on one screen.

    python gps_check.py                                 receiver on any USB port
    python gps_check.py --name G123 --tape 19in         name the run, give the taped antenna spacing
    python gps_check.py --ref 38.038412,-84.505233      known point for the position test
    python gps_check.py --port COM5
    python gps_check.py --port logs/heading_20261111_233350.log --replay-speed 10     no hardware needed

Start it first and plug the receiver in second, so the time to first fix is
counted from power-on.

The screen shows what the receiver reports, a list of checks that turn to PASS
by themselves, and the test that is running. To run a test, type its name and
press Enter:

    ref               G2: 15 minutes still over the known point
    b1 b2 b3 b4       G3: 2 minutes still on each bearing
    c1 c2 c3 c4       G4: 30 seconds stopped on each corner
    lap1 lap2 lap3    G4: rolling laps, ended by the next name or by stop
    north 3           any other name, held 3 minutes  (north 45s for seconds)
    north             any other name, until stop

    stop              end the test that is running
    tape 19in         antenna spacing from the tape measure (0.483, 483mm, 48.3cm or 19in)
    q                 quit and print the summary

A timed test ends by itself, beeps and marks the log "move", so the time spent
turning the cart is left out of the numbers. Everything is saved under
logs/run_<time>_<name>/ in the format the hub writes, and the full report with
figures comes from the same file:

    python nemo_report.py logs/run_<time>_<name> --ref LAT,LON --bearings b1=12.5,b2=102.5,b3=192.5,b4=282.5
"""

import argparse
import json
import math
import os
import queue
import shutil
import statistics
import sys
import textwrap
import threading
import time
import traceback
from datetime import datetime

import nemo_report as report
from nemo_console import FIX_TEXT, KN_TO_MPH, clock, enable_ansi, leave, num
from nemo_gnss import BAUD, RawLog, Receiver, ReplaySource, SerialSource, angle_diff

try:
    from serial.tools import list_ports
except ImportError:
    list_ports = None

HERE = os.path.dirname(os.path.abspath(__file__))
WIDTH = 78
INNER = WIDTH - 10          # text width to the right of the row titles

# Pass lines, from the cart verification plan
FIX_LIMIT_S = 60.0          # G1, ER16: first fix within 60 s of power-on
OFF_TARGET_S = 30 * 60      # G1: receiver unplugged at least this long before a timed start
REF_LIMIT_M = 5.0           # G2: 2DRMS about the known point
SCATTER_LIMIT_DEG = 0.5     # G3: heading scatter, 1 sigma
LOCK_LIMIT_PCT = 95.0       # G3: share of the hold with a locked heading
TURN_LIMIT_DEG = 2.0        # G3: a quarter turn reads 90 degrees within this
TAPE_LIMIT_M = 0.010        # G3: receiver spacing against the tape measure
COURSE_LIMIT_DEG = 2.0      # G4: heading against course while rolling
NOT_POWER_ON_S = 2.0        # a fix sooner than this means the receiver was already running
TRIM_S = 3.0                # seconds dropped from each end of a still test, as in nemo_report.py

# name: (what it is, seconds it is held, what to do meanwhile, kind)
# Any other name is allowed too and runs until "stop".
PLAN = {
    "ref":  ("G2 position at the known point", 900, "Master antenna plumb over the point. Hands off, stand back.", "point"),
    "b1":   ("G3 heading on bearing 1", 120, "Side rail on the painted line. Hands off the cart.", "bearing"),
    "b2":   ("G3 heading on bearing 2", 120, "A quarter turn from the last bearing. Hands off the cart.", "bearing"),
    "b3":   ("G3 heading on bearing 3", 120, "A quarter turn from the last bearing. Hands off the cart.", "bearing"),
    "b4":   ("G3 heading on bearing 4", 120, "A quarter turn from the last bearing. Hands off the cart.", "bearing"),
    "c1":   ("G4 corner 1", 30, "Stopped on the corner.", "corner"),
    "c2":   ("G4 corner 2", 30, "Stopped on the corner.", "corner"),
    "c3":   ("G4 corner 3", 30, "Stopped on the corner.", "corner"),
    "c4":   ("G4 corner 4", 30, "Stopped on the corner.", "corner"),
    "lap1": ("G4 rolling lap 1", None, "Push straight along each leg at a steady walk.", "lap"),
    "lap2": ("G4 rolling lap 2", None, "Push straight along each leg at a steady walk.", "lap"),
    "lap3": ("G4 rolling lap 3", None, "Push straight along each leg at a steady walk.", "lap"),
}
ORDER = list(PLAN)
AFTER = {"point": "Move the cart on to the painted line.",
         "bearing": "Turn the cart a quarter turn and let it come to rest.",
         "corner": "Roll on to the next corner and stop.",
         "lap": "", "other": ""}
HELP = "Type a name + Enter:  ref  b1..b4  c1..c4  lap1..3  |  stop  tape 19in  q"


# ------------------------------------------------------------------ small helpers

def mmss(seconds):
    seconds = int(max(seconds, 0.0) + 0.5)
    return f"{seconds // 60}:{seconds % 60:02d}"


def parse_hold(word):
    """A hold time typed after a name: 15 or 15m is minutes, 45s is seconds. None if it is not a time."""
    text, scale = word.lower(), 60.0
    if text.endswith("s"):
        text, scale = text[:-1], 1.0
    elif text.endswith("m"):
        text = text[:-1]
    try:
        seconds = float(text) * scale
    except ValueError:
        return None
    return seconds if 1.0 <= seconds <= 86400.0 else None


def parse_length(word):
    """A tape measurement in metres: 0.483, 483mm, 48.3cm or 19in."""
    text, scale = word.lower().replace('"', "in"), 1.0
    for unit, factor in (("mm", 0.001), ("cm", 0.01), ("in", 0.0254), ("m", 1.0)):
        if text.endswith(unit):
            text, scale = text[:-len(unit)], factor
            break
    try:
        metres = float(text) * scale
    except ValueError:
        return None
    return metres if 0.05 <= metres <= 5.0 else None


def parse_point(text):
    try:
        lat, lon = (float(part) for part in text.split(","))
    except ValueError:
        return None
    return (lat, lon) if -90.0 <= lat <= 90.0 and -180.0 <= lon <= 180.0 else None


def length_arg(text):
    metres = parse_length(text)
    if metres is None:
        raise argparse.ArgumentTypeError("give the spacing as 0.483, 483mm, 48.3cm or 19in")
    return metres


def point_arg(text):
    point = parse_point(text)
    if point is None:
        raise argparse.ArgumentTypeError("give the point as LAT,LON in decimal degrees: 38.038412,-84.505233")
    return point


def ports_now():
    return set() if list_ports is None else {p.device for p in list_ports.comports()}


def beep():
    try:
        import winsound
        winsound.Beep(880, 400)
    except Exception:
        sys.stdout.write("\a")
        sys.stdout.flush()


# ------------------------------------------------------------------ what is being measured

class Test:
    """One named stretch of the run. Keeps a sample a second for the numbers shown while it runs."""

    def __init__(self, label, seconds, now):
        self.label = label
        self.title, _, self.todo, self.kind = PLAN.get(label.lower(), ("", None, "", "other"))
        self.seconds = seconds
        self.start = now
        self.origin = None
        self.points = []        # metres east and north of the first sample, while still
        self.headings = []      # receiver heading while still and locked
        self.rolling = []       # course minus receiver heading while rolling and locked

    def sample(self, g):
        if not g["fix"] or g["lat"] is None:
            return
        speed = g["sog_kn"] or 0.0
        locked = g["hdg_state"] == "LOCKED"
        if speed < report.STILL_KN:
            if self.origin is None:
                self.origin = (g["lat"], g["lon"])
            self.points.append(report.east_north(g["lat"], g["lon"], *self.origin))
            if locked:
                self.headings.append(g["hdg_raw_deg"])
        elif speed >= report.MOVING_KN and locked and g["cog_deg"] is not None:
            self.rolling.append(angle_diff(g["cog_deg"], g["hdg_raw_deg"]))

    def so_far(self):
        if len(self.rolling) >= 5 and len(self.rolling) >= len(self.points) // 4:
            mean, sd = report.circular(self.rolling)
            return (f"so far: course minus heading {angle_diff(mean, 0.0):+.1f} deg, scatter {sd:.1f}, "
                    f"{len(self.rolling)} s rolling")
        parts = []
        if len(self.headings) >= 5:
            mean, sd = report.circular(self.headings)
            parts.append(f"heading {mean:.2f} deg, scatter {sd:.2f}")
        if len(self.points) >= 5:
            east = statistics.fmean(x for x, _ in self.points)
            north = statistics.fmean(y for _, y in self.points)
            cep = statistics.median(math.hypot(x - east, y - north) for x, y in self.points)
            parts.append(f"position CEP {cep:.2f} m")
        return "so far: " + "   ".join(parts) if parts else "collecting"


class Start:
    """One power-on of the receiver (test G1)."""

    def __init__(self, number, opened, off_s, timed, why):
        self.label = f"start {number}"
        self.when = opened
        self.off_s = off_s
        self.timed = timed
        self.why = why
        self.ttff = self.tth = None
        self.connected = True

    def counted(self):
        return self.timed and self.ttff is not None and self.ttff >= NOT_POWER_ON_S

    def line(self, now):
        """(short text for the screen, full text for the summary, verdict)"""
        if not self.timed:
            return self.why, self.why, ""
        if self.ttff is None:
            text = f"waiting for the first fix, {now - self.when:.0f} s" if self.connected else "unplugged before a fix"
            return text, text, ""
        if self.ttff < NOT_POWER_ON_S:
            text = "receiver already running: not timed"
            return text, text, ""
        heading = "--" if self.tth is None else f"{self.tth:.1f} s"
        if self.off_s is None:
            off, off_full = "off not logged", "the off time before it was not logged, so note it by hand"
        else:
            length = f"{self.off_s:.0f} s" if self.off_s < 90.0 else f"{self.off_s / 60.0:.0f} min"
            if self.off_s >= OFF_TARGET_S:
                off, off_full = f"off {length}", f"receiver off {length} before it"
            else:
                off = f"off {length} (warm)"
                off_full = f"receiver off only {length} before it, so a warm start (the plan asks for 30 min)"
        verdict = "PASS" if self.ttff <= FIX_LIMIT_S else "FAIL"
        locked = "heading not locked yet" if self.tth is None else f"heading locked at {heading}"
        return (f"fix {self.ttff:.1f} s  heading {heading}  {off}",
                f"first fix {self.ttff:.1f} s after power-on (limit 60), {locked}, {off_full}",
                verdict)


class Done:
    """A finished test and its result."""

    def __init__(self, label, when, short, full, verdict):
        self.label, self.when, self.short, self.full, self.verdict = label, when, short, full, verdict

    def line(self, now):
        return self.short, self.full, self.verdict


# ------------------------------------------------------------------ the screen

class Screen:
    """The panel is redrawn in place. The line under it stays free for typing."""

    def __init__(self, plain):
        size = shutil.get_terminal_size((80, 24))
        roomy = size.columns >= 80 and size.lines >= 24
        self.full = (not plain) and sys.stdout.isatty() and roomy and enable_ansi()
        self.slots = min(8, max(2, size.lines - 22))    # result lines that fit under the checks
        self.rows = 0
        self.lock = threading.Lock()
        if not plain and sys.stdout.isatty() and not roomy:
            print("Terminal is smaller than 80 x 24: showing one line a second. Enlarge the window for the full screen.")

    def start(self, lines):
        self.rows = len(lines)
        with self.lock:
            sys.stdout.write("\x1b[2J\x1b[H")
        self.draw(lines)
        self.prompt()

    def draw(self, lines):
        with self.lock:
            sys.stdout.write("\x1b7\x1b[H" + "\x1b[K\n".join(lines) + "\x1b[K\x1b8")
            sys.stdout.flush()

    def prompt(self):
        with self.lock:
            sys.stdout.write(f"\x1b[{self.rows + 1};1H\x1b[J > ")
            sys.stdout.flush()

    def finish(self):
        with self.lock:
            sys.stdout.write(f"\x1b[{self.rows + 2};1H\n")
            sys.stdout.flush()


# ------------------------------------------------------------------ the program

class GpsCheck:
    def __init__(self, options):
        self.options = options
        self.started = time.time()
        stamp = datetime.fromtimestamp(self.started).strftime("%Y%m%d_%H%M%S")
        label = "".join(c for c in options.name if c.isalnum() or c in "-_")
        self.run_name = f"{stamp}_{label}" if label else stamp
        self.folder = os.path.join(options.log_dir, f"run_{self.run_name}")
        os.makedirs(self.folder, exist_ok=True)
        self.log_path = os.path.join(self.folder, "receiver.log")
        self.raw_log = RawLog(self.log_path)

        self.offset = options.heading_offset
        self.tape_m = options.tape
        self.ref = options.ref
        self.live = not os.path.isfile(options.port)        # False when replaying a saved log
        self.ports_at_start = ports_now()

        self.receiver = Receiver()
        if self.live:
            self.source = SerialSource(self.receiver, self.raw_log, options.port, options.baud,
                                       setup=not options.no_setup)
        else:
            self.source = ReplaySource(self.receiver, self.raw_log, options.port, options.replay_speed)

        self.commands = queue.Queue()       # typed lines, handled by the main loop
        self.analysed = queue.Queue()       # finished tests coming back from the analysis thread
        self.test = None                    # the test that is running
        self.pending = 0                    # tests still being analysed
        self.results = []                   # Start and Done objects, oldest first
        self.starts = []
        self.finished = {}                  # name -> numbers that later tests are compared with
        self.last_data = 0.0                # when the receiver last sent a position
        self.spacing = []                   # antenna spacing readings from the last two minutes at rest
        self.message = ""
        self.message_until = 0.0
        self.note = ""                      # first line of the NOW box after a test has ended
        self.after = ""                     # what to do next, after that test
        self.note_until = 0.0
        self.last_checks = {}               # the latest PASS or FAIL seen for each check
        self.quit = False
        self.screen = Screen(options.plain)

    # ---- typed commands

    def keyboard(self):
        while not self.quit:
            try:
                text = input().strip()
            except (EOFError, OSError):
                return
            if text:
                self.commands.put(text)
            if self.screen.full:
                self.screen.prompt()

    def say(self, text, now):
        self.message, self.message_until = text, now + 8.0
        if not self.screen.full:
            print(f"   {text}", flush=True)

    def handle(self, text, now):
        words = text.split()
        head = words[0].lower()
        if head in ("q", "quit", "exit"):
            self.quit = True
        elif head in ("stop", "move", "end"):
            if self.test:
                self.end_test(now, timed_out=False)
            else:
                self.say("No test is running.", now)
        elif head == "tape":
            metres = parse_length(words[1]) if len(words) == 2 else None
            if metres is None:
                self.say("tape needs the antenna spacing: tape 0.483, tape 483mm or tape 19in", now)
            else:
                self.tape_m = metres
                self.raw_log.write(now, f"NOTE tape spacing {metres:.4f} m")
                self.say(f"Tape spacing set to {metres:.3f} m ({metres / 0.0254:.2f} in).", now)
        else:
            seconds = parse_hold(words[-1]) if len(words) > 1 else None
            label = " ".join(words[:-1] if seconds else words)[:40]
            if seconds is None:
                seconds = PLAN.get(label.lower(), ("", None, "", ""))[1]
            self.start_test(label, seconds, now)

    # ---- tests

    def start_test(self, label, seconds, now):
        if self.test:
            self.end_test(now, timed_out=False, mark_move=False)
        self.test = Test(label, seconds, now)
        self.note = self.after = ""
        self.raw_log.write(now, f"MARK {label}")
        held = f"held {mmss(seconds)}" if seconds else "until you type stop"
        self.say(f"{label} started, {held}.", now)

    def end_test(self, now, timed_out, mark_move=True):
        test, self.test = self.test, None
        if mark_move:
            self.raw_log.write(now, "MARK move")
        self.raw_log.flush()
        self.pending += 1
        threading.Thread(target=self.analyse, args=(test, now), daemon=True).start()
        self.note, self.after, self.note_until = f"{test.label} is finished and saved.", AFTER[test.kind], now + 120.0
        if timed_out:
            beep()
            if not self.screen.full:
                print(f"   {self.note} {self.after}".rstrip(), flush=True)

    def analyse(self, test, end):
        """The same analysis nemo_report.py runs, so the screen and the report agree."""
        try:
            log = report.read_receiver_log(self.log_path)
            seg = report.analyse_segment(log, test.label, test.start, end, TRIM_S, self.offset)
        except Exception as exc:        # the log is safe either way: say so and carry on
            seg = {"kind": "error", "error": f"{type(exc).__name__}: {exc}"}
        self.analysed.put((test, end, seg))

    def collect(self):
        """Results that have come back from the analysis thread."""
        while not self.analysed.empty():
            test, end, seg = self.analysed.get()
            short, full, verdict = self.describe(test, seg)
            self.results.append(Done(test.label, end, short, full, verdict))
            self.pending -= 1
            if not self.screen.full:
                print(f"   RESULT {test.label}: {full}   {verdict}".rstrip(), flush=True)

    def describe(self, test, seg):
        """(short text for the screen, full text for the summary, verdict) for a finished test."""
        key = test.label.lower()
        if seg["kind"] == "error":
            text = f"not analysed here: {seg['error']}"
            return text, text + ". The log is saved: run nemo_report.py on the folder", ""
        if seg["kind"] == "empty":
            return "no position fixes during this test", "no position fixes during this test", "FAIL"

        if seg["kind"] == "moving":
            if not seg.get("rolling_n"):
                text = f"{seg['distance']:.0f} m rolled, no locked heading while moving"
                return text, text, "FAIL"
            implied, scatter = seg["implied_offset"], seg["hdg_minus_cog_sd"]
            earlier = [v["implied"] for v in self.finished.values() if "implied" in v]
            self.finished[key] = {"implied": implied}
            short = f"offset {implied:+.1f} sd {scatter:.1f}  {seg['distance']:.0f} m"
            full = (f"course minus receiver heading {implied:+.1f} deg (the heading offset), scatter {scatter:.1f}, "
                    f"{seg['distance']:.0f} m at {seg['speed']:.1f} m/s, {seg['rolling_n']} rolling samples")
            if self.offset:
                error = round(seg["hdg_minus_cog"], 1) + 0.0     # + 0.0 turns -0.0 into 0.0
                verdict = "PASS" if abs(error) <= COURSE_LIMIT_DEG else "FAIL"
                return (f"{short}  hdg-course {error:+.1f}",
                        f"{full}; with the {self.offset:+g} offset, heading minus course {error:+.1f} (limit 2)", verdict)
            if earlier:
                change = round(angle_diff(implied, earlier[0]), 1) + 0.0
                verdict = "PASS" if abs(change) <= COURSE_LIMIT_DEG else "FAIL"
                return (f"{short}  change {change:+.1f}",
                        f"{full}; {change:+.1f} from the first rolling test (limit 2)", verdict)
            return short, full, ""

        # a still test
        used = mmss(seg["used_s"])
        heading = f"{seg['hdg_raw']:.2f} sd {seg['hdg_sd']:.2f}" if "hdg" in seg else "no locked heading"
        lock = "" if seg.get("lock_pct") is None else f"lock {seg['lock_pct']:.0f}%"
        spread = f"CEP {seg['cep']:.2f} m  2DRMS {seg['drms2']:.2f} m"
        full = (f"heading {heading} deg, {lock or 'lock not reported'}, position {spread} about the mean, "
                f"mean {seg['lat']:.7f},{seg['lon']:.7f}, {used} used")

        if test.kind == "bearing":
            fails, turn_text = [], ""
            if "hdg" not in seg:
                fails.append("no heading")
            else:
                if seg["hdg_sd"] > SCATTER_LIMIT_DEG:
                    fails.append("scatter over 0.5")
                if seg.get("lock_pct") is not None and seg["lock_pct"] < LOCK_LIMIT_PCT:
                    fails.append("lock under 95%")
                before = [name for name in ORDER[:ORDER.index(key)] if "hdg" in self.finished.get(name, {})]
                if before:
                    turn = abs(angle_diff(seg["hdg_raw"], self.finished[before[-1]]["hdg"]))
                    turn_text = f"turn {turn:.1f} from {before[-1]}"
                    if abs(turn - 90.0) > TURN_LIMIT_DEG:
                        fails.append("turn not 90 within 2")
                self.finished[key] = {"hdg": seg["hdg_raw"]}
            short = "  ".join(part for part in (heading, lock, turn_text) if part)
            full += (f", {turn_text}" if turn_text else "") + (f". Outside the pass line: {', '.join(fails)}" if fails else "")
            return short, full, "FAIL" if fails else "PASS"

        if test.kind == "point" and self.ref:
            about = report.against_reference(seg, self.ref)
            verdict = "PASS" if about["drms2"] <= REF_LIMIT_M else "FAIL"
            return (f"{about['offset']:.2f} m off the point  2DRMS about it {about['drms2']:.2f}",
                    f"{full}; mean is {about['offset']:.2f} m from the known point "
                    f"({about['east']:+.2f} E, {about['north']:+.2f} N), 2DRMS about the point {about['drms2']:.2f} m (limit 5)",
                    verdict)
        if test.kind == "corner":
            return f"{seg['lat']:.7f},{seg['lon']:.7f}  CEP {seg['cep']:.2f} m", full, ""
        return f"{heading}  {spread}" if "hdg" in seg else spread, full, ""

    # ---- once a second

    def track_starts(self, g, now):
        if g["power_cycles"] > len(self.starts):
            opened = self.receiver.t_open or now
            off_s = opened - self.last_data if self.last_data else None
            timed, why = True, ""
            if not self.live:
                timed, why = False, "replayed log: start times are not real"
            elif not self.starts and g["port"] in self.ports_at_start:
                timed, why = False, "already plugged in at the start: not timed"
            start = Start(len(self.starts) + 1, opened, off_s, timed, why)
            self.starts.append(start)
            self.results.append(start)
        if self.starts:
            start = self.starts[-1]
            start.ttff, start.tth, start.connected = g["ttff_s"], g["tth_s"], g["connected"]
        if self.receiver.t_gga:
            self.last_data = self.receiver.t_gga

    def tick(self, now):
        g = self.receiver.snapshot(now, self.offset)
        self.track_starts(g, now)
        if g["baseline_m"] is not None and (g["sog_kn"] or 0.0) < report.STILL_KN:
            self.spacing = (self.spacing + [g["baseline_m"]])[-120:]
        if self.test:
            self.test.sample(g)
            if self.test.seconds and now - self.test.start >= self.test.seconds:
                self.end_test(now, timed_out=True)
        self.collect()
        checks = self.checks(g, now)
        for i, check in enumerate(checks):
            if check[0] in ("PASS", "FAIL"):
                self.last_checks[i] = check
        if self.screen.full:
            self.screen.draw(self.panel(g, now, checks))
        else:
            print(self.one_line(g, now), flush=True)

    def checks(self, g, now):
        """(state, text, requirement) for each automatic check. States: PASS, FAIL, wait, ----."""
        r = self.receiver
        out = []

        if g["connected"] and r.t_gga and now - r.t_gga < 3.0:
            out.append(("PASS", f"Receiver is sending, {num(g['rate_hz'], 1)} Hz on {g['port']}", ""))
        elif g["connected"] and g["lines"]:
            out.append(("FAIL", "Receiver is connected but has gone silent", ""))
        elif not self.live:
            out.append(("----", "Replay finished", ""))
        elif g["lines"]:
            out.append(("----", f"Receiver unplugged for {mmss(now - self.last_data)}", ""))
        else:
            status = self.source.status
            out.append(("wait", status[:1].upper() + status[1:], ""))

        gga, rmc = r.sentences.get("GGA", 0), r.sentences.get("RMC", 0)
        if g["bad"]:
            out.append(("FAIL", f"{g['bad']} of {g['lines']:,} lines failed the checksum", "ER21"))
        elif gga and rmc:
            out.append(("PASS", f"GGA and RMC valid, 0 failed of {g['lines']:,} lines", "ER21"))
        else:
            out.append(("wait", "GGA and RMC sentences not seen yet", "ER21"))

        counted = [s for s in self.starts if s.counted()]
        current = self.starts[-1] if self.starts else None
        if counted:
            under = sum(1 for s in counted if s.ttff <= FIX_LIMIT_S)
            out.append(("PASS" if under == len(counted) else "FAIL",
                        f"First fix {counted[-1].ttff:.1f} s, limit 60 s ({under} of {len(counted)} starts under)", "ER16"))
        elif current and current.timed and current.ttff is None and current.connected:
            waited = now - current.when
            out.append(("FAIL" if waited > FIX_LIMIT_S else "wait",
                        f"Waiting for the first fix, {waited:.0f} s since power-on", "ER16"))
        elif self.live:
            out.append(("----", "First fix not timed yet. Unplug, wait, plug back in", "ER16"))
        else:
            out.append(("----", "First fix is not timed on a replayed log", "ER16"))

        if g["hdg_state"] == "LOCKED":
            timed = current and current.counted() and current.tth
            out.append(("PASS", "Heading locked" + (f", {current.tth:.1f} s after power-on" if timed else ""), ""))
        elif g["fix"]:
            out.append(("wait", f"Heading not locked yet: {g['solution'] or 'no solution'}", ""))
        else:
            out.append(("wait", "Heading needs a position fix first", ""))

        if not self.spacing:
            out.append(("wait", "Antenna spacing needs a locked heading, cart at rest", "G3"))
        else:
            spacing = statistics.median(self.spacing)
            if self.tape_m is None:
                out.append(("----", f"Spacing {spacing:.3f} m ({spacing / 0.0254:.1f} in). To compare: tape 19in", "G3"))
            else:
                apart = abs(spacing - self.tape_m)
                out.append(("PASS" if apart <= TAPE_LIMIT_M else "FAIL",
                            f"Spacing {spacing:.3f} m, tape {self.tape_m:.3f} m: {apart * 1000:.0f} mm apart, limit 10", "G3"))
        return out

    def now_box(self, g, now):
        """Three lines: what is running, what to do, and the numbers so far."""
        test = self.test
        if test:
            if test.seconds:
                timer = f"{mmss(test.seconds - (now - test.start))} left of {mmss(test.seconds)}"
            else:
                timer = f"{mmss(now - test.start)}, type stop to end"
            head = f"{test.label}   {test.title}".rstrip()
            return [f"{head[:INNER - 1 - len(timer)]:<{INNER - len(timer)}}{timer}",
                    test.todo or ("Ends by itself when the time is up." if test.seconds
                                  else "Runs until you type stop or the next name."),
                    test.so_far()]
        working = "Working out the result." if self.pending else ""
        if now > self.note_until:
            self.note = self.after = ""
        if not self.live and getattr(self.source, "finished", False):
            return [self.note or "Replay finished.", "Type q for the summary.", working]
        if not g["connected"] and not g["lines"]:
            return ["Waiting for the receiver. Plug it in now.", "", ""]
        if not g["connected"]:
            return [self.note or "Receiver unplugged.", "The off time is being counted. Plug it back in to time a start.", working]
        if not g["fix"]:
            return ["Waiting for the first fix.", "The antennas need open sky. Normally well under a minute.", working]
        if g["hdg_state"] != "LOCKED":
            return [self.note or "Position fix. Waiting for the heading to lock.", "Keep both antennas still.", working]
        # the next planned test: the first one not yet run after the last one that was
        ran = [item.label.lower() for item in self.results if item.label.lower() in PLAN]
        later = ORDER[ORDER.index(ran[-1]) + 1:] if ran else ORDER
        coming = next((name for name in later + ORDER if name not in ran), None)
        hint = f"Then type  {coming}  ({PLAN[coming][0]})." if coming else "Every planned test has run. Type q."
        if self.note:
            return [f"{self.note} {working}".rstrip(), self.after or hint, hint if self.after else ""]
        return ["Ready. No test is running.", hint.replace("Then type", "Next in the plan: type"), working]

    def panel(self, g, now, checks):
        bar, rule = "=" * WIDTH, "-" * WIDTH
        stamp = datetime.fromtimestamp(now).strftime("%a %Y-%m-%d %H:%M:%S")
        lines = [f" N.E.M.O. GPS CHECK{stamp:>{WIDTH - 19}}",
                 f" run {self.run_name}   elapsed {clock(now - self.started)}",
                 bar]

        def block(title, rows):
            for i, text in enumerate(rows):
                lines.append(f" {title if i == 0 else '':<9}{text}"[:WIDTH])

        if g["fix"] and g["lat"] is not None:
            ns, ew = ("N" if g["lat"] >= 0 else "S"), ("E" if g["lon"] >= 0 else "W")
            sog = g["sog_kn"] or 0.0
            course = "--" if g["cog_deg"] is None else f"{g['cog_deg']:.0f} deg"
            block("Fix", [f"{FIX_TEXT.get(g['fix'], 'quality %d' % g['fix'])}   {g['sats']} satellites   "
                          f"HDOP {num(g['hdop'])}   estimated error {num(g['acc_m'], 1, ' m')}"])
            block("Position", [f"{abs(g['lat']):.7f} {ns}   {abs(g['lon']):.7f} {ew}   altitude {num(g['alt_m'], 1, ' m')}"])
            block("Motion", [f"{sog:.1f} kn  ({sog * KN_TO_MPH:.1f} mph)   course {course}"])
        else:
            block("Fix", ["NO FIX" if g["connected"] else "--"])
            block("Position", ["--"])
            block("Motion", ["--"])
        if g["hdg_state"] == "LOCKED":
            heading = (f"{g['hdg_raw_deg']:.1f} deg   LOCKED   spacing {num(g['baseline_m'], 3, ' m')}"
                       f"   pitch {num(g['pitch_deg'], 1)}")
            if self.offset:
                heading += f"   forward {g['hdg_deg']:.1f}"
        elif g["hdg_state"] == "NOT LOCKED":
            heading = f"NOT LOCKED ({g['solution'] or 'no solution'})"
        elif g["hdg_state"] == "UNVERIFIED":
            heading = f"{g['hdg_raw_deg']:.1f} deg   lock state unknown"
        else:
            heading = "--"
        block("Heading", [heading])

        lines.append(rule)
        block("NOW", self.now_box(g, now))
        lines.append(rule)
        block("CHECKS", [f"{state:<6}{text[:INNER - 11]:<{INNER - 10}}{tag:>4}" for state, text, tag in checks])
        lines.append(rule)
        rows = []
        for item in self.results[-self.screen.slots:]:
            short, _, verdict = item.line(now)
            left = f"{datetime.fromtimestamp(item.when).strftime('%H:%M')} {item.label[:8]:<9}{short}"
            rows.append(f"{left[:INNER - 5]:<{INNER - 4}}{verdict:>4}")
        if not rows:
            rows.append("none yet")
        rows += [""] * (self.screen.slots - len(rows))
        block("RESULTS", rows)
        lines.append(bar)
        lines.append(" " + (self.message if now < self.message_until else HELP)[:WIDTH - 1])
        return lines

    def one_line(self, g, now):
        text = datetime.fromtimestamp(now).strftime("%H:%M:%S")
        if self.test:
            timer = f"{mmss(self.test.seconds - (now - self.test.start))} left" if self.test.seconds \
                else mmss(now - self.test.start)
            text += f" [{self.test.label} {timer}]"
        if not g["fix"] or g["lat"] is None:
            return f"{text} no fix   {self.source.status}"
        heading = "hdg --" if g["hdg_raw_deg"] is None else \
            f"hdg {g['hdg_raw_deg']:.1f} {g['hdg_state']} {num(g['baseline_m'], 3, ' m')}"
        return f"{text} {g['sats']} sats {g['lat']:.7f} {g['lon']:.7f} | {num(g['sog_kn'], 1, ' kn')} | {heading}"

    # ---- run

    def run(self):
        self.source.start()
        threading.Thread(target=self.keyboard, daemon=True).start()
        now = time.time()
        if self.screen.full:
            first = self.receiver.snapshot(now, self.offset)
            self.screen.start(self.panel(first, now, self.checks(first, now)))
        else:
            print(HELP)
        next_tick = now
        try:
            while not self.quit:
                now = time.time()
                while not self.commands.empty():
                    self.handle(self.commands.get(), now)
                if now >= next_tick:
                    next_tick += 1.0
                    self.tick(now)
                if self.options.duration and now - self.started >= self.options.duration:
                    break
                if getattr(self.source, "finished", False) and self.options.stop_after_replay:
                    break
                time.sleep(max(0.0, min(0.1, next_tick - time.time())))
        except KeyboardInterrupt:
            pass
        self.close()

    def close(self):
        now = time.time()
        self.quit = True
        final_checks = [self.last_checks.get(i, check)
                        for i, check in enumerate(self.checks(self.receiver.snapshot(now, self.offset), now))]
        if self.test:
            self.end_test(now, timed_out=False)
        deadline = time.time() + 30.0
        while self.pending and time.time() < deadline:      # let the last analysis finish
            time.sleep(0.1)
            self.collect()
        self.source.stopping = True
        self.source.join(timeout=3.0)
        self.raw_log.write(time.time(), "END")
        self.raw_log.close()
        text = self.summary(now, final_checks)
        with open(os.path.join(self.folder, "summary.txt"), "w", encoding="utf-8") as fh:
            fh.write(text + "\n")
        if self.screen.full:
            self.screen.finish()
        print(text)

    def summary(self, now, final_checks):
        out = [f"N.E.M.O. GPS check, run {self.run_name}",
               f"Folder: {self.folder}",
               f"Duration: {clock(now - self.started)}   receiver lines: {self.receiver.lines:,}"
               f"   failed checksum: {self.receiver.bad}",
               "",
               "Checks (the last reading of each)"]
        for state, text, tag in final_checks:
            out.append(f"  {state:<6}{text}" + (f"   [{tag}]" if tag else ""))
        out += ["", "Results"]
        for item in self.results:
            _, full, verdict = item.line(now)
            head = f"  {datetime.fromtimestamp(item.when).strftime('%H:%M:%S')}  {item.label:<9} {verdict or '    '}  "
            out += textwrap.wrap(full, width=100, initial_indent=head, subsequent_indent=" " * len(head))
        if not self.results:
            out.append("  none")
        names = {item.label.lower() for item in self.results}
        command = f'python nemo_report.py "{self.folder}"'
        if self.ref:
            command += f" --ref {self.ref[0]},{self.ref[1]}"
        elif "ref" in names:
            command += " --ref LAT,LON"
        if names & {"b1", "b2", "b3", "b4"}:
            command += " --bearings b1=..,b2=..,b3=..,b4=.."
        if self.offset:
            command += f" --heading-offset {self.offset:g}"
        out += ["", "Full report and figures:", f"  {command}"]
        return "\n".join(out)


def main():
    config = {}
    try:
        with open(os.path.join(HERE, "nemo_config.json"), encoding="utf-8") as fh:
            config = json.load(fh)
    except FileNotFoundError:
        pass
    except ValueError as exc:
        sys.exit(f"nemo_config.json is not valid JSON: {exc}")

    ap = argparse.ArgumentParser(description="GPS check for the UM982 receiver", epilog=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--port", default=config.get("port", "auto"),
                    help="receiver serial port (COM5, /dev/ttyUSB0), auto, or a saved log to replay")
    ap.add_argument("--baud", type=int, default=config.get("baud", BAUD))
    ap.add_argument("--name", default="GPS", help="short label added to the run folder name, for example G123")
    ap.add_argument("--tape", type=length_arg, default=None, metavar="LENGTH",
                    help="antenna spacing from the tape measure: 0.483, 483mm or 19in")
    ap.add_argument("--ref", type=point_arg, default=None, metavar="LAT,LON",
                    help="known coordinates of the point the master antenna stands over for the ref test")
    ap.add_argument("--heading-offset", type=float, default=config.get("heading_offset_deg", 0.0),
                    help="degrees added to the receiver heading to get the cart's forward direction")
    ap.add_argument("--no-setup", action="store_true", help="do not send output commands to the receiver")
    ap.add_argument("--plain", action="store_true", help="one status line a second instead of the full screen")
    ap.add_argument("--duration", type=float, default=0.0, help="stop by itself after this many seconds")
    ap.add_argument("--replay-speed", type=float, default=1.0)
    ap.add_argument("--stop-after-replay", action="store_true")
    ap.add_argument("--log-dir", default=os.path.join(HERE, "logs"))
    options = ap.parse_args()
    if list_ports is None and not os.path.isfile(options.port):
        sys.exit("pyserial is not installed, so the receiver cannot be read. Run:  pip install pyserial")
    check = GpsCheck(options)
    try:
        check.run()
    except Exception:
        traceback.print_exc()
        leave(1)
    leave(0)


if __name__ == "__main__":
    main()
