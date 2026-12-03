#!/usr/bin/env python3
"""
N.E.M.O. cart hub.

Runs on the cart computer (the Raspberry Pi, or a laptop on the cart). It reads
the UM982 receiver, checks the Starlink link, listens for the solar charge
controller and for the motor watcher, logs everything, shows it on screen and
sends one telemetry record a second to the home-base computer.

    python nemo_hub.py                              receiver on any USB port, home base on this machine
    python nemo_hub.py --host 100.x.y.z --name I1   home base over Tailscale, run named I1
    python nemo_hub.py --port COM3
    python nemo_hub.py --port logs/<run>/receiver.log --replay-speed 5

Settings that stay the same between runs can go in nemo_config.json next to
this file (copy nemo_config.example.json). Command-line options override it.

Each run gets a folder under logs/:
    receiver.log   every receiver line with a PC timestamp, MARK lines and power-cycle events
    status.csv     one row per second: position, heading, link, power, computer
    tx.jsonl       every record sent to home base
    events.log     marks, link changes, commands received
    summary.txt    written when the run ends

While it runs, type a label and press Enter to mark the log (A, north, lap2).
"rate 10" sends a record every 10 s instead of every second. "soc 87" records
a battery charge level read from the Epoch app. q stops the run.

Power: python nemo_power.py --save KEY stores the charge controller's key once.
Motors: when the motor menu runs on this computer (a Raspberry Pi 3, 4 or 5),
the hub reads its PWM outputs by itself. When it runs on another computer,
python3 nemo_motors.py --hub <this computer> there sends what it commands.
python3 nemo_motors.py --find-vesc stores the controllers' USB ports, and the
hub then reads each controller's measured current, voltage and temperature.
"swap" on the keyboard swaps the left and right controller readings.
"""

import argparse
import csv
import json
import os
import platform
import re
import signal
import socket
import statistics
import subprocess
import sys
import threading
import time
import traceback
from datetime import datetime

from nemo_console import Console, clock, leave
from nemo_gnss import BAUD, RawLog, Receiver, ReplaySource, SerialSource
from nemo_link import LinkMonitor

try:
    from nemo_motors import MOTOR_PORT, SYSFS_PWM, MotorListener, header_pwm
except ImportError:             # an older copy of the folder without nemo_motors.py still runs
    MOTOR_PORT, SYSFS_PWM, MotorListener, header_pwm = 5006, "/sys/class/pwm", None, None

HERE = os.path.dirname(os.path.abspath(__file__))
SCHEMA_VERSION = 1
MAX_DATAGRAM = 1200         # Tailscale's MTU is 1280
PING_PERIOD_S = 5.0
TYPED_SOC = re.compile(r"^soc\s*[:=]?\s*(\d{1,3}(?:\.\d+)?)\s*%?$", re.IGNORECASE)

CSV_FIELDS = [
    "time_local", "time_utc", "mark",
    "fix", "sats", "hdop", "lat", "lon", "alt_m", "sog_kn", "cog_deg",
    "hdg_deg", "hdg_raw_deg", "hdg_state", "baseline_m", "pitch_deg", "hdg_sd_deg", "acc_m",
    "link_online", "link_rtt_ms", "dish", "base_rtt_ms", "tx_seq",
    "solar_w", "v_bus", "charge_a", "charge_state", "yield_wh", "soc_pct", "i_bus_a",
    "cpu_c", "undervolt", "undervolt_seen",
    "soc_src", "bat1_soc", "bat1_v", "bat1_a", "bat2_soc", "bat2_v", "bat2_a",
    "mot_state", "mot_src", "mot_age_s",
    "mot_l_us", "mot_l_cmd_a", "mot_l_a", "mot_l_in_a", "mot_l_v", "mot_l_w", "mot_l_erpm", "mot_l_fet_c", "mot_l_fault",
    "mot_r_us", "mot_r_cmd_a", "mot_r_a", "mot_r_in_a", "mot_r_v", "mot_r_w", "mot_r_erpm", "mot_r_fet_c", "mot_r_fault",
    "v5_in",
]


def iso_utc(moment):
    return moment.strftime("%Y-%m-%dT%H:%M:%S.") + f"{moment.microsecond // 1000:03d}Z"


def rounded(value, digits):
    return None if value is None else round(value, digits)


def pi5_input_volts():
    """The Pi 5's own reading of its 5 V input (EXT5V_V, from its power chip). None on other computers."""
    try:
        out = subprocess.run(["vcgencmd", "pmic_read_adc", "EXT5V_V"], capture_output=True,
                             text=True, timeout=1.0).stdout
    except (OSError, subprocess.SubprocessError):
        return None
    match = re.search(r"EXT5V_V\s+volt\(\d+\)=([0-9.]+)V", out)
    return float(match.group(1)) if match else None


def read_system():
    """CPU temperature, the Pi's under-voltage flags and, on a Pi 5, its 5 V input. Empty on other computers."""
    info = {"host": platform.node() or "cart computer", "cpu_c": None,
            "undervolt": None, "undervolt_seen": None, "v5_in": pi5_input_volts()}
    try:
        with open("/sys/class/thermal/thermal_zone0/temp") as fh:
            info["cpu_c"] = int(fh.read().strip()) / 1000.0
    except (OSError, ValueError):
        pass
    try:
        out = subprocess.run(["vcgencmd", "get_throttled"], capture_output=True,
                             text=True, timeout=1.0).stdout
        flags = int(out.strip().split("=")[1], 16)
        info["undervolt"] = bool(flags & 0x1)           # supply below 4.63 V right now
        info["undervolt_seen"] = bool(flags & 0x10000)  # has happened since boot
    except (OSError, ValueError, IndexError, subprocess.SubprocessError):
        pass
    return info


class HomeBase:
    """The UDP path to the home-base computer: records out, replies and commands back."""

    def __init__(self, host, port, log_path, on_command):
        self.address = (host, port)
        self.on_command = on_command
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.sock.settimeout(0.5)
        self.lock = threading.Lock()
        self.log = open(log_path, "a", encoding="utf-8")
        self.seq = {}
        self.sent = 0
        self.pings = 0
        self.pongs = 0
        self.rtt_ms = None
        self.rtts = []
        self.heard = 0.0
        self.stopping = False
        self._waiting = {}

    def send(self, kind, body, t_iso=None, to=None):
        with self.lock:
            seq = self.seq.get(kind, 0)
            self.seq[kind] = seq + 1
            message = {"v": SCHEMA_VERSION, "type": kind, "t": t_iso, "seq": seq, "src": "um982" if kind == "nav" else "hub"}
            message.update(body)
            payload = json.dumps(message, separators=(",", ":")).encode("utf-8")
            if len(payload) > MAX_DATAGRAM:
                for extra in ("sys", "prop", "pwr", "link"):
                    message[extra] = None
                    payload = json.dumps(message, separators=(",", ":")).encode("utf-8")
                    if len(payload) <= MAX_DATAGRAM:
                        break
            try:
                self.sock.sendto(payload, to or self.address)
            except OSError:
                pass                    # no route right now: the record is still logged here
            if kind == "nav":
                self.sent += 1
            self.log.write(payload.decode("utf-8") + "\n")
            return seq

    def ping(self):
        number = self.pings
        self.pings += 1
        self._waiting[number] = time.perf_counter()
        for old in [n for n in self._waiting if n < number - 20]:
            del self._waiting[old]
        self.send("ping", {"id": number})

    def listen(self):
        while not self.stopping:
            try:
                raw, sender = self.sock.recvfrom(4096)
            except socket.timeout:
                continue
            except OSError:
                time.sleep(0.2)
                continue
            try:
                message = json.loads(raw.decode("utf-8"))
            except (ValueError, UnicodeDecodeError):
                continue
            kind = message.get("type")
            if kind == "pong":
                started = self._waiting.pop(message.get("id"), None)
                if started is not None:
                    self.rtt_ms = (time.perf_counter() - started) * 1000.0
                    self.rtts.append(self.rtt_ms)
                    self.pongs += 1
                    self.heard = time.time()
            elif kind == "cmd":
                self.heard = time.time()
                self.on_command(message, sender)

    def snapshot(self):
        return {"address": f"{self.address[0]}:{self.address[1]}", "sent": self.sent,
                "rtt_ms": self.rtt_ms, "heard": self.heard}

    def close(self):
        self.stopping = True
        self.log.close()
        self.sock.close()


class Hub:
    def __init__(self, options):
        self.options = options
        self.started = time.time()
        stamp = datetime.fromtimestamp(self.started).strftime("%Y%m%d_%H%M%S")
        label = "".join(c for c in (options.name or "") if c.isalnum() or c in "-_")
        self.run_name = f"{stamp}_{label}" if label else stamp
        self.folder = os.path.join(options.log_dir, f"run_{self.run_name}")
        os.makedirs(self.folder, exist_ok=True)

        self.rate = max(0.2, options.rate)
        self.offset = options.heading_offset
        self.mark = ""
        self.quit = False
        self.seconds = self.seconds_fix = self.seconds_locked = 0
        self.marks = []

        self.raw_log = RawLog(os.path.join(self.folder, "receiver.log"))
        self.events = open(os.path.join(self.folder, "events.log"), "a", encoding="utf-8")
        self.csv_file = open(os.path.join(self.folder, "status.csv"), "w", newline="", encoding="utf-8")
        self.csv = csv.DictWriter(self.csv_file, fieldnames=CSV_FIELDS)
        self.csv.writeheader()

        self.receiver = Receiver()
        if os.path.isfile(options.port):
            self.source = ReplaySource(self.receiver, self.raw_log, options.port, options.replay_speed)
        else:
            self.source = SerialSource(self.receiver, self.raw_log, options.port, options.baud,
                                       setup=not options.no_setup)
        self.link = LinkMonitor(on_change=self.link_changed)
        self.base = HomeBase(options.host, options.udp_port, os.path.join(self.folder, "tx.jsonl"), self.command)

        self.power = None
        self.power_status = "charger readout is not set up (nemo_power.py --save KEY)"
        self.typed_soc = None           # (percent, time typed), from "soc 87"
        if options.victron_key or options.battery:
            try:
                from nemo_power import PowerMonitor
                self.power = PowerMonitor(options.victron_address, options.victron_key, options.battery)
            except ImportError as exc:
                self.power_status = f"missing library: {exc.name}"

        self.motors = None
        self.motor_status = "not listening"
        pwm = None
        board = header_pwm(options.pwm_sysfs) if header_pwm else None    # (chip, left channel, right channel)
        if options.motor_pwm == "on" or (options.motor_pwm == "auto" and board):
            pwm = (options.pwm_left if options.pwm_left is not None else (board[1] if board else 0),
                   options.pwm_right if options.pwm_right is not None else (board[2] if board else 3))
        if MotorListener is None:
            self.motor_status = "nemo_motors.py is not in this folder"
        elif options.motor_port or options.vesc_left or options.vesc_right or pwm:
            try:
                self.motors = MotorListener(options.motor_port, options.vesc_left, options.vesc_right,
                                            pwm=pwm, sysfs=options.pwm_sysfs)
                self.source.skip = self.motors.ports     # the receiver search leaves the controllers' ports alone
            except OSError:
                self.motor_status = f"UDP {options.motor_port} is taken. Is another hub running here?"
        self.seconds_power = self.seconds_motors = 0
        self.side_note = ""
        self.system = read_system()
        self.v5 = []                    # the Pi 5's own 5 V input readings, for the summary
        self.console = Console(plain=options.plain)

    # ---- events

    def event(self, text):
        self.events.write(f"{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}  {text}\n")
        self.events.flush()

    def link_changed(self, online):
        self.event("internet CONNECTED" if online else "internet DISCONNECTED")

    def set_mark(self, label, origin):
        self.mark = label
        self.marks.append((time.time(), label))
        self.raw_log.write(time.time(), f"MARK {label}")
        self.event(f"MARK {label}  ({origin})")

    def set_rate(self, text):
        try:
            self.rate = min(3600.0, max(0.2, float(text)))
        except (TypeError, ValueError):
            return False
        self.event(f"report interval set to {self.rate:g} s")
        return True

    def typed_value(self, text, origin):
        """ "soc 87" is a battery charge level read off the Epoch app, not a label. True when text was one."""
        match = TYPED_SOC.match(text.strip())
        if not match or not 0.0 <= float(match.group(1)) <= 100.0:
            return False
        self.typed_soc = (float(match.group(1)), time.time())
        self.event(f"battery charge level typed in: {self.typed_soc[0]:g}%  ({origin})")
        return True

    def command(self, message, sender):
        """A command from home base. Every one is logged and answered."""
        name, arg = message.get("cmd"), message.get("arg")
        ok, detail = True, ""
        if name == "ping":
            detail = "alive"
        elif name == "rate":
            ok = self.set_rate(arg)
            detail = f"report every {self.rate:g} s" if ok else "rate needs a number of seconds"
        elif name == "mark" and self.typed_value(str(arg or ""), f"home base {sender[0]}"):
            detail = f"battery charge level set to {self.typed_soc[0]:g}%"
        elif name == "mark":
            self.set_mark(str(arg or "").strip()[:40], f"home base {sender[0]}")
            detail = f"marked {self.mark}"
        else:
            ok, detail = False, f"unknown command {name}"
        self.raw_log.write(time.time(), f"CMD {name} {arg if arg is not None else ''}".rstrip())
        self.event(f"command from {sender[0]}: {name} {arg if arg is not None else ''} -> {detail}")
        self.base.send("ack", {"id": message.get("id"), "cmd": name, "ok": ok, "detail": detail}, to=sender)

    def keyboard(self):
        while not self.quit:
            try:
                text = input().strip()
            except (EOFError, OSError):
                return
            if text.lower() in ("q", "quit", "exit"):
                self.quit = True
            elif text.lower().startswith("rate "):
                self.set_rate(text[5:])
            elif text.lower() == "swap" and self.motors and self.motors.readers:
                self.motors.swap_sides("swap typed on the hub keyboard")
                self.motors.sides = None
                self.motors.side_note = ""
                self.event("left and right controller readings swapped (typed swap); nemo_config.json updated")
            elif text and not self.typed_value(text, "keyboard"):
                self.set_mark(text[:40], "keyboard")
            self.console.prompt()

    # ---- once a second

    def tick(self, now, send):
        g = self.receiver.snapshot(now, self.offset)
        link = self.link.snapshot()
        base = self.base.snapshot()
        power = self.power.snapshot() if self.power else None
        if self.power:
            self.power_status = self.power.status
            if self.power.wanted and self.power.battery_status:
                self.power_status += f"; batteries: {self.power.battery_status}"
        if power and power.get("soc_pct") is None and self.typed_soc:
            power["soc_pct"], power["soc_src"] = self.typed_soc[0], "typed"
        prop = self.motors.snapshot(now) if self.motors else None
        if self.motors:
            self.motor_status = self.motors.status
            if self.motors.side_note and self.motors.side_note != self.side_note:
                self.side_note = self.motors.side_note
                self.event(self.side_note)
        self.seconds += 1
        self.seconds_fix += 1 if g["fix"] else 0
        self.seconds_locked += 1 if g["hdg_state"] == "LOCKED" else 0
        self.seconds_power += 1 if power else 0
        self.seconds_motors += 1 if prop and prop.get("state") != "no report" else 0

        seq = ""
        if send:
            seq = self.base.send("nav", self.record(g, link, base, power, prop),
                                 t_iso=iso_utc(g["utc"]) if g["utc"] else None)
        row = {
            "time_local": datetime.fromtimestamp(now).strftime("%Y-%m-%d %H:%M:%S"),
            "time_utc": iso_utc(g["utc"]) if g["utc"] else "",
            "mark": self.mark,
            "fix": g["fix"], "sats": g["sats"], "hdop": g["hdop"],
            "lat": rounded(g["lat"], 8), "lon": rounded(g["lon"], 8), "alt_m": rounded(g["alt_m"], 2),
            "sog_kn": rounded(g["sog_kn"], 3), "cog_deg": rounded(g["cog_deg"], 1),
            "hdg_deg": rounded(g["hdg_deg"], 2), "hdg_raw_deg": rounded(g["hdg_raw_deg"], 2),
            "hdg_state": g["hdg_state"], "baseline_m": rounded(g["baseline_m"], 4),
            "pitch_deg": rounded(g["pitch_deg"], 2), "hdg_sd_deg": rounded(g["hdg_sd_deg"], 2),
            "acc_m": rounded(g["acc_m"], 2),
            "link_online": "" if link["online"] is None else int(link["online"]),
            "link_rtt_ms": rounded(link["rtt_ms"], 1),
            "dish": "" if link["dish"] is None else int(link["dish"]),
            "base_rtt_ms": rounded(base["rtt_ms"], 1) if now - base["heard"] < 15 else None,
            "tx_seq": seq,
            "cpu_c": rounded(self.system["cpu_c"], 1),
            "undervolt": "" if self.system["undervolt"] is None else int(self.system["undervolt"]),
            "undervolt_seen": "" if self.system["undervolt_seen"] is None else int(self.system["undervolt_seen"]),
            "v5_in": rounded(self.system.get("v5_in"), 3),
        }
        if power:
            for key in ("solar_w", "v_bus", "charge_a", "charge_state", "yield_wh", "soc_pct", "i_bus_a", "soc_src"):
                row[key] = power.get(key)
            for i, battery in enumerate((power.get("bat") or [])[:2], start=1):
                row[f"bat{i}_soc"], row[f"bat{i}_v"], row[f"bat{i}_a"] = battery.get("soc"), battery.get("v"), battery.get("a")
        if prop:
            row["mot_state"], row["mot_src"], row["mot_age_s"] = (prop.get("state") or "controllers only",
                                                                  prop.get("src"), prop.get("age_s"))
            for side in ("l", "r"):
                block = prop.get(side) or {}
                for key in ("us", "cmd_a", "a", "in_a", "v", "w", "erpm", "fet_c", "fault"):
                    row[f"mot_{side}_{key}"] = block.get(key)
        self.csv.writerow(row)
        self.console.draw(self.view(now, g, link, base, power, prop))

    def record(self, g, link, base, power, prop=None):
        """The telemetry record body (TELEMETRY_SCHEMA.md, v1 with the v1.1 and v1.2 additions)."""
        return {
            "nav": {
                "fix": g["fix"], "sats": g["sats"], "hdop": rounded(g["hdop"], 1),
                "acc_m": rounded(g["acc_m"], 2),
                "lat": rounded(g["lat"], 7), "lon": rounded(g["lon"], 7),
                "sog_kn": rounded(g["sog_kn"], 2) if g["sog_kn"] is not None else 0.0,
                "cog_deg": rounded(g["cog_deg"], 1), "hdg_deg": rounded(g["hdg_deg"], 1),
                "hdg_state": g["hdg_state"], "baseline_m": rounded(g["baseline_m"], 3),
            },
            "pwr": power,
            "prop": prop,
            "link": {
                "starlink": None if link["online"] is None else ("online" if link["online"] else "offline"),
                "rtt_ms": rounded(link["rtt_ms"], 0),
                "dish": link["dish"],
                "avail_pct": rounded(link["availability"], 1),
                "base_rtt_ms": rounded(base["rtt_ms"], 0),
            },
            "sys": {
                "host": self.system["host"], "cpu_c": rounded(self.system["cpu_c"], 1),
                "undervolt": self.system["undervolt"], "undervolt_seen": self.system["undervolt_seen"],
                "v5": rounded(self.system.get("v5_in"), 2),
                "mark": self.mark, "rate_s": self.rate,
            },
        }

    def view(self, now, g, link, base, power, prop=None):
        typed = None
        if power and power.get("soc_src") == "typed" and self.typed_soc:
            typed = datetime.fromtimestamp(self.typed_soc[1]).strftime("%H:%M")
        return {
            "now": now, "clock": datetime.fromtimestamp(now).strftime("%a %Y-%m-%d %H:%M:%S"),
            "run": self.run_name, "elapsed": now - self.started, "rate": self.rate,
            "mark": self.mark, "offset": self.offset,
            "gnss": g, "source_status": self.source.status,
            "link": link, "base": base,
            "power": power, "power_status": self.power_status, "sys": self.system,
            "soc_typed_at": typed, "motors": prop, "motor_status": self.motor_status,
        }

    # ---- run

    def run(self):
        self.event(f"run started: {' '.join(sys.argv)}")
        self.source.start()
        self.link.start()
        threading.Thread(target=self.base.listen, daemon=True).start()
        if self.power:
            self.power.start()
        if self.motors:
            self.motors.start()
        threading.Thread(target=self.keyboard, daemon=True).start()

        now = time.time()
        self.console.start(self.view(now, self.receiver.snapshot(now, self.offset), self.link.snapshot(),
                                     self.base.snapshot(), None))
        next_tick = next_send = next_ping = next_system = now
        duration = self.options.duration
        try:
            while not self.quit:
                now = time.time()
                if now >= next_ping:
                    next_ping = now + PING_PERIOD_S
                    self.base.ping()
                if now >= next_system:
                    next_system = now + 2.0
                    self.system = read_system()
                    if self.system.get("v5_in") is not None:
                        self.v5.append(self.system["v5_in"])
                    self.csv_file.flush()
                if now >= next_tick:
                    next_tick += 1.0
                    send = now >= next_send
                    if send:
                        next_send = now + self.rate - 0.05
                    self.tick(now, send)
                if duration and now - self.started >= duration:
                    break
                if getattr(self.source, "finished", False) and self.options.stop_after_replay:
                    break
                time.sleep(max(0.0, min(0.1, next_tick - time.time())))
        except KeyboardInterrupt:
            pass
        self.close()

    def close(self):
        self.quit = True
        self.source.stopping = True
        self.link.stopping = True
        if self.power:
            self.power.stopping = True
        if self.motors:
            self.motors.close()
        time.sleep(0.4)
        self.raw_log.write(time.time(), "END")
        self.raw_log.close()
        text = self.summary()
        with open(os.path.join(self.folder, "summary.txt"), "w", encoding="utf-8") as fh:
            fh.write(text + "\n")
        self.event("run ended")
        self.events.close()
        self.csv_file.close()
        self.base.close()
        self.console.finish()
        print(text)
        print(f"\nFull analysis:  python nemo_report.py \"{self.folder}\"")

    def summary(self):
        g = self.receiver
        out = [f"N.E.M.O. cart hub, run {self.run_name}",
               f"Folder: {self.folder}",
               f"Duration: {clock(time.time() - self.started)}",
               "",
               f"Receiver lines: {g.lines:,}   failed checksum: {g.bad}   power cycles: {g.power_cycles}"]
        fixes, headings = [], []
        try:
            with open(os.path.join(self.folder, "receiver.log"), encoding="utf-8") as fh:
                for row in fh:
                    text = row.rstrip("\n").partition("\t")[2]
                    if text.startswith("FIRST_FIX "):
                        fixes.append(text.split()[1])
                    elif text.startswith("FIRST_HEADING "):
                        headings.append(text.split()[1])
        except OSError:
            pass
        out.append("Time to first fix after power-on (s): " + (", ".join(fixes) if fixes else "none recorded"))
        out.append("Time to first locked heading (s): " + (", ".join(headings) if headings else "none recorded"))
        if self.seconds:
            out.append(f"Seconds with a position fix: {self.seconds_fix} of {self.seconds}"
                       f" ({100.0 * self.seconds_fix / self.seconds:.1f}%)")
            out.append(f"Seconds with a locked heading: {self.seconds_locked} of {self.seconds}"
                       f" ({100.0 * self.seconds_locked / self.seconds:.1f}%)")
        link = self.link
        if link.checks:
            out.append("")
            out.append(f"Internet checks: {link.checks}   failed: {link.failures}"
                       f"   availability: {link.availability:.1f}%   outages: {len(link.outages)}")
        if self.seconds and (self.power or self.motors):
            out.append("")
            if self.power:
                out.append(f"Seconds with power status in the record: {self.seconds_power} of {self.seconds}"
                           f"   ({self.power_status})")
            if self.motors:
                out.append(f"Seconds with motor status in the record: {self.seconds_motors} of {self.seconds}"
                           f"   ({self.motor_status})")
                if self.side_note:
                    out.append(f"Motor controller sides: {self.side_note}")
        if self.v5:
            out.append(f"Pi 5 V input (its own reading, every 2 s): lowest {min(self.v5):.3f} V, "
                       f"mean {statistics.fmean(self.v5):.3f} V, highest {max(self.v5):.3f} V")
        base = self.base
        out.append("")
        out.append(f"Records sent to {base.address[0]}:{base.address[1]}: {base.sent:,}")
        out.append(f"Round trips to home base: {base.pongs} answered of {base.pings} sent")
        if base.rtts:
            ordered = sorted(base.rtts)
            out.append(f"Round-trip time: median {statistics.median(ordered):.0f} ms"
                       f"   95th percentile {ordered[int(0.95 * (len(ordered) - 1))]:.0f} ms"
                       f"   longest {ordered[-1]:.0f} ms")
        if self.marks:
            out.append("")
            out.append("Marks: " + ", ".join(f"{datetime.fromtimestamp(t).strftime('%H:%M:%S')} {label}"
                                             for t, label in self.marks))
        return "\n".join(out)


def load_config(path):
    try:
        with open(path, encoding="utf-8") as fh:
            return json.load(fh)
    except FileNotFoundError:
        return {}
    except ValueError as exc:
        sys.exit(f"{path} is not valid JSON: {exc}")


def main():
    config = load_config(os.path.join(HERE, "nemo_config.json"))
    ap = argparse.ArgumentParser(description="N.E.M.O. cart hub", epilog=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--port", default=config.get("port", "auto"),
                    help="receiver serial port (COM3, /dev/ttyUSB0), auto, or a saved log to replay")
    ap.add_argument("--baud", type=int, default=config.get("baud", BAUD))
    ap.add_argument("--host", default=config.get("home_base", "127.0.0.1"),
                    help="home-base address (its Tailscale address in the field)")
    ap.add_argument("--udp-port", type=int, default=config.get("udp_port", 5005))
    ap.add_argument("--name", default="", help="short label added to the run folder name, for example G3 or I1")
    ap.add_argument("--heading-offset", type=float, default=config.get("heading_offset_deg", 0.0),
                    help="degrees added to the receiver heading to get the cart's forward direction")
    ap.add_argument("--rate", type=float, default=1.0, help="seconds between telemetry records")
    ap.add_argument("--victron", metavar="[MAC@]KEY", default=None,
                    help="charge controller key, with its address in front if wanted. "
                         "Easier: python nemo_power.py --save KEY once, and the hub finds it")
    ap.add_argument("--battery", default=config.get("battery"),
                    help="auto, or battery Bluetooth names separated by commas. Experimental: "
                         "the phone app cannot connect to a battery while the hub reads it")
    ap.add_argument("--motor-port", type=int, default=config.get("motor_port", MOTOR_PORT),
                    help="UDP port for reports from nemo_motors.py on the motor computer. 0 turns it off")
    ap.add_argument("--vesc-left", default=config.get("vesc_left", ""), metavar="PORT",
                    help="USB serial port of the left motor controller, when it is plugged into this computer")
    ap.add_argument("--vesc-right", default=config.get("vesc_right", ""), metavar="PORT",
                    help="USB serial port of the right motor controller")
    ap.add_argument("--motor-pwm", choices=("auto", "on", "off"), default=config.get("motor_pwm", "auto"),
                    help="read the motor menu's PWM outputs on this computer. auto: when this is a Raspberry Pi "
                         "with the header PWM controller enabled")
    ap.add_argument("--pwm-left", type=int, default=config.get("pwm_left"), help=argparse.SUPPRESS)
    ap.add_argument("--pwm-right", type=int, default=config.get("pwm_right"), help=argparse.SUPPRESS)
    ap.add_argument("--pwm-sysfs", default=config.get("pwm_sysfs", SYSFS_PWM), help=argparse.SUPPRESS)
    ap.add_argument("--no-setup", action="store_true", help="do not send output commands to the receiver")
    ap.add_argument("--plain", action="store_true", help="one status line per second instead of the panel")
    ap.add_argument("--duration", type=float, default=0.0, help="stop by itself after this many seconds")
    ap.add_argument("--replay-speed", type=float, default=1.0)
    ap.add_argument("--stop-after-replay", action="store_true")
    ap.add_argument("--log-dir", default=os.path.join(HERE, "logs"))
    options = ap.parse_args()

    options.victron_address = config.get("victron_address")
    options.victron_key = config.get("victron_key")
    if options.victron:
        address, at, key = options.victron.partition("@")
        options.victron_address, options.victron_key = (address, key) if at else (None, address)

    hub = Hub(options)
    signal.signal(signal.SIGTERM, lambda *_: setattr(hub, "quit", True))
    try:
        hub.run()
    except Exception:
        traceback.print_exc()
        leave(1)
    leave(0)


if __name__ == "__main__":
    main()
