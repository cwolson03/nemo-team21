#!/usr/bin/env python3
"""
Motors: what is being commanded, and what each controller measures.

Everything in this file only reads. It never writes to a PWM output and never
sends a drive command to a motor controller.

1. Watcher. Run this file on the computer that runs the motor menu:

       python3 nemo_motors.py --hub <address of the cart computer>

   Once a second it reads the pulse width on each PWM output from
   /sys/class/pwm, names the command (neutral, forward low, turn left ...),
   prints it, logs it to logs/motors_<time>.csv and sends it to the hub on
   UDP port 5006. The motor menu is not changed and does not know the watcher
   is there. Start and stop either one in any order.

2. Listener. nemo_hub.py imports MotorListener from this file. It receives
   the watcher's reports and puts them in the telemetry record as "prop".

3. Controller reader, optional, on either computer:

       python3 nemo_motors.py --hub <address> --vesc-left /dev/ttyACM0 --vesc-right /dev/ttyACM1

   asks each VESC for its measured values over USB (COMM_GET_VALUES): motor
   current, battery current, input voltage, ERPM, duty and temperature. It
   needs pyserial and a USB cable from the controller. VESC Tool cannot be
   connected to the same controller at the same time. Not yet proven on the
   Flipsky 75200: check the first numbers against VESC Tool.

       python3 nemo_motors.py --list        show the PWM outputs and USB serial ports found

4. One computer for everything (Dec 2026). When the motor menu runs on the
   cart Pi itself, the hub reads the PWM outputs directly and no watcher is
   needed. Two helpers store the controllers' USB ports for the hub:

       python3 nemo_motors.py --find-vesc   find the controllers on USB, check each answers, store them
       python3 nemo_motors.py --swap-vesc   swap left and right in nemo_config.json

   The hub also checks the sides by itself: during "turn left" or "turn right"
   the motor the menu holds at neutral must not draw current. If it does, the
   two cables are swapped, and the hub swaps them back, logs it and says so.
"""

import argparse
import csv
import glob
import json
import os
import platform
import socket
import struct
import sys
import threading
import time
from datetime import datetime

try:
    import serial
    from serial.tools import list_ports
except ImportError:
    serial = None
    list_ports = None

HERE = os.path.dirname(os.path.abspath(__file__))
MOTOR_PORT = 5006               # UDP port the hub listens on for watcher reports
STALE_S = 5.0                   # a report older than this is shown as "no report"
SIDE_SETTLE_S = 2.5             # the side check ignores the first seconds after a command changes
SYSFS_PWM = "/sys/class/pwm"
PI5_HEADER_PWM = "1f00098000.pwm"       # the controller the motor menu drives on a Pi 5
# The PWM controller behind the 40-pin header, by board: (part of its sysfs path, channel on GPIO12, channel
# on GPIO19). The motor menu uses GPIO12 (pin 32) for the left motor and GPIO19 (pin 35) for the right on
# every board, so only the channel numbers change.
HEADER_PWM = (
    (PI5_HEADER_PWM, 0, 3),         # Raspberry Pi 5 (RP1): PWM0 channels 0 and 3
    ("20c000.pwm", 0, 1),           # Raspberry Pi 2 and 3 (3f20c000.pwm), Pi 4 (fe20c000.pwm): PWM0 and PWM1
)

# Pulse widths from the motor menu, in nanoseconds, and the motor current each
# one asks the controller for. Change these when the menu's numbers change.
NEUTRAL_NS = 1500000
SETPOINTS = (
    (1844167, 1.90, "low"),
    (1893750, 2.25, "high"),
)
MATCH_NS = 2000                 # a pulse this close to a setpoint counts as that setpoint
NEUTRAL_BAND_NS = 10000         # a pulse this close to neutral counts as neutral

VESC_USB_ID = (0x0483, 0x5740)  # STMicroelectronics virtual COM port, as the VESC shows up
# USB-to-serial adapter chips. A VESC's own USB port is never one of these. The GPS receiver is (FTDI).
ADAPTERS = {0x0403: "FTDI", 0x1A86: "CH340", 0x10C4: "CP210x", 0x067B: "Prolific"}
SIDES = (("l", "left"), ("r", "right"))


# ---------------------------------------------------------------- PWM outputs

def read_number(path):
    try:
        with open(path) as fh:
            return int(fh.read().strip())
    except (OSError, ValueError):
        return None


def header_pwm(root=SYSFS_PWM):
    """(chip folder, left channel, right channel) for this Pi's header PWM controller, or None when it is off."""
    for chip in sorted(glob.glob(os.path.join(root, "pwmchip*"))):
        real = os.path.realpath(chip)
        for name, left, right in HEADER_PWM:
            if name in real:
                return chip, left, right
    return None


def find_chip(root, channels):
    """The PWM controller that has the motor channels exported, or None when the menu is not running."""
    chips = sorted(glob.glob(os.path.join(root, "pwmchip*")))
    first = [c for c in chips if any(name in os.path.realpath(c) for name, _, _ in HEADER_PWM)]
    for chip in first + [c for c in chips if c not in first]:
        if any(os.path.isdir(os.path.join(chip, f"pwm{ch}")) for ch in channels):
            return chip
    return None


def read_output(chip, channel):
    """One PWM output: pulse width in ns and whether it is switched on. None when it is not exported."""
    if chip is None:
        return None
    folder = os.path.join(chip, f"pwm{channel}")
    pulse = read_number(os.path.join(folder, "duty_cycle"))
    if pulse is None:
        return None
    return {"ns": pulse, "on": read_number(os.path.join(folder, "enable")) == 1,
            "period_ns": read_number(os.path.join(folder, "period"))}


def setpoint(pulse_ns):
    """(amps, level name) when the pulse is one of the menu's setpoints, else (None, None)."""
    if abs(pulse_ns - NEUTRAL_NS) <= NEUTRAL_BAND_NS:
        return 0.0, None
    for ns, amps, level in SETPOINTS:
        if abs(pulse_ns - ns) <= MATCH_NS:
            return amps, level
    return None, None


def kind(output):
    if output is None or not output["on"]:
        return "off"
    if abs(output["ns"] - NEUTRAL_NS) <= NEUTRAL_BAND_NS:
        return "neutral"
    return "forward" if output["ns"] > NEUTRAL_NS else "reverse"


def local_pwm_available(root=SYSFS_PWM):
    """True on a Raspberry Pi whose header PWM controller (the one the motor menu drives) is enabled."""
    return header_pwm(root) is not None


def name_command(left, right):
    """The command the two outputs add up to, in the motor menu's words."""
    if left is None and right is None:
        return "motor program not running"
    lk, rk = kind(left), kind(right)
    if lk == rk == "off":
        return "outputs off"
    if lk == rk == "neutral":
        return "neutral"
    if lk == rk == "forward":
        if abs(left["ns"] - right["ns"]) <= MATCH_NS:
            level = setpoint(left["ns"])[1]
            return f"forward {level}" if level else "forward"
        return "forward, turning left" if right["ns"] > left["ns"] else "forward, turning right"
    if lk == rk == "reverse":
        return "reverse"
    if lk in ("neutral", "off") and rk == "forward":
        return "turn left"
    if lk == "forward" and rk in ("neutral", "off"):
        return "turn right"
    return f"left {lk}, right {rk}"


def side_report(output):
    if output is None:
        return None
    out = {"us": round(output["ns"] / 1000.0, 1), "on": output["on"]}
    if output["on"]:
        amps = setpoint(output["ns"])[0]
        if amps is not None:
            out["cmd_a"] = amps
    return out


# ---------------------------------------------------------------- VESC over USB

def crc16(data):
    crc = 0
    for byte in data:
        crc ^= byte << 8
        for _ in range(8):
            crc = ((crc << 1) ^ 0x1021) & 0xFFFF if crc & 0x8000 else (crc << 1) & 0xFFFF
    return crc


def frame(payload):
    return bytes([2, len(payload)]) + payload + struct.pack(">H", crc16(payload)) + b"\x03"


ASK_VERSION = frame(b"\x00")    # COMM_FW_VERSION
ASK_VALUES = frame(b"\x04")     # COMM_GET_VALUES. These two requests are the only bytes ever sent.
VALUES = struct.Struct(">hhiiiihihiiiiiib")


def unframe(buffer):
    """(payload, rest) for the first complete, checked packet in buffer. (None, rest) when there is none yet."""
    while buffer:
        if buffer[0] == 2:
            head = 2
            if len(buffer) < head:
                return None, buffer
            size = buffer[1]
        elif buffer[0] == 3:
            head = 3
            if len(buffer) < head:
                return None, buffer
            size = (buffer[1] << 8) | buffer[2]
        else:
            buffer = buffer[1:]
            continue
        total = head + size + 3
        if size == 0 or size > 1024:
            buffer = buffer[1:]
            continue
        if len(buffer) < total:
            return None, buffer
        payload = bytes(buffer[head:head + size])
        check = struct.unpack(">H", bytes(buffer[head + size:head + size + 2]))[0]
        if buffer[total - 1] == 3 and crc16(payload) == check:
            return payload, buffer[total:]
        buffer = buffer[1:]
    return None, buffer


def parse_values(payload):
    """COMM_GET_VALUES reply to a dict, or None when it is not one or the numbers make no sense."""
    if len(payload) < 1 + VALUES.size or payload[0] != 4:
        return None
    (t_fet, _t_motor, i_motor, i_in, _id, _iq, duty, erpm, v_in,
     _ah, _ah_charged, wh, _wh_charged, _tach, _tach_abs, fault) = VALUES.unpack_from(payload, 1)
    volts, amps_in = v_in / 10.0, i_in / 100.0
    if not (5.0 <= volts <= 120.0) or not (-60.0 <= t_fet / 10.0 <= 200.0) or abs(duty) > 1000:
        return None
    return {"a": i_motor / 100.0, "in_a": amps_in, "v": volts, "w": volts * amps_in,
            "erpm": erpm, "duty": duty / 1000.0, "fet_c": t_fet / 10.0, "wh": wh / 10000.0, "fault": fault}


def not_a_vesc(port):
    """The reason to leave a port alone, or "" when it may be a controller."""
    if list_ports is None:
        return ""
    names = {port, os.path.realpath(port)}
    for found in list_ports.comports():
        if found.device in names and found.vid in ADAPTERS:
            return (f"{port} is a {ADAPTERS[found.vid]} serial adapter ({found.description}), not a motor controller. "
                    "It is left alone. python3 nemo_motors.py --list shows the ports")
    return ""


def vesc_ports():
    """[(name, device, description)] for each controller on USB. name is the stable /dev/serial/by-id path
    when there is one, so left and right stay the same after a reboot or a replug."""
    if list_ports is None:
        return []
    by_id = {os.path.realpath(link): link for link in glob.glob("/dev/serial/by-id/*")}
    found = [(by_id.get(os.path.realpath(p.device), p.device), p.device, p.description)
             for p in list_ports.comports() if (p.vid, p.pid) == VESC_USB_ID]
    return sorted(found)


class VescReader(threading.Thread):
    """Polls one controller for its measured values. Reopens the port if the cable is pulled."""

    def __init__(self, port, period=0.5):
        super().__init__(daemon=True)
        self.port = port
        self.period = period
        self.stopping = False
        self.status = "starting"
        self.firmware = None
        self.replies = 0
        self.failures = 0
        self._latest = None

    def run(self):
        if serial is None:
            self.status = "pyserial is not installed"
            return
        refused = not_a_vesc(self.port)
        if refused:
            self.status = refused
            return
        while not self.stopping:
            try:
                options = {"exclusive": True} if os.name == "posix" else {}
                with serial.Serial(self.port, 115200, timeout=0.1, **options) as ser:
                    self.status = f"{self.port} open"
                    self._poll(ser)
            except (serial.SerialException, OSError, ValueError) as exc:
                self.status = f"{self.port}: {type(exc).__name__}"
            wait = 2.0
            while wait > 0 and not self.stopping:
                time.sleep(0.2)
                wait -= 0.2

    def _ask(self, ser, request, wait=0.4):
        ser.reset_input_buffer()
        ser.write(request)
        deadline = time.time() + wait
        buffer = bytearray()
        while time.time() < deadline and not self.stopping:
            buffer += ser.read(256)
            payload, buffer = unframe(buffer)
            if payload is not None:
                return payload
        return None

    def _poll(self, ser):
        version = self._ask(ser, ASK_VERSION)
        if version and version[0] == 0 and len(version) >= 3:
            self.firmware = f"{version[1]}.{version[2]:02d}"
        silent = 0
        while not self.stopping:
            started = time.time()
            payload = self._ask(ser, ASK_VALUES)
            values = parse_values(payload) if payload else None
            if values:
                values["t"] = time.time()
                self._latest = values
                self.replies += 1
                silent = 0
                self.status = f"{self.port} reporting" + (f", firmware {self.firmware}" if self.firmware else "")
            else:
                self.failures += 1
                silent += 1
                if silent >= 4:
                    self.status = (f"{self.port}: reply is not the expected COMM_GET_VALUES layout" if payload
                                   else f"{self.port}: no answer. Is this a VESC, and is VESC Tool closed?")
            pause = self.period - (time.time() - started)
            while pause > 0 and not self.stopping:
                time.sleep(min(pause, 0.1))
                pause -= 0.1

    def snapshot(self, now=None):
        now = now or time.time()
        latest = self._latest
        if latest is None or now - latest["t"] > 3.0:
            return None
        return {"a": round(latest["a"], 2), "in_a": round(latest["in_a"], 2), "v": round(latest["v"], 1),
                "w": round(latest["w"], 1), "erpm": latest["erpm"], "duty": round(latest["duty"], 3),
                "fet_c": round(latest["fet_c"], 1), "fault": latest["fault"]}


def start_readers(left_port, right_port):
    readers = {}
    for key, port in (("l", left_port), ("r", right_port)):
        if port:
            readers[key] = VescReader(port)
            readers[key].start()
    return readers


def measured(readers, now=None):
    return {key: reader.snapshot(now) for key, reader in readers.items()}


def reader_status(readers):
    return "   ".join(f"{name} {readers[key].status}" for key, name in SIDES if key in readers)


# ---------------------------------------------------------------- the report

def build_report(left, right, vesc=None):
    """What the watcher sends: the command by name, and one block per motor."""
    report = {"state": name_command(left, right), "src": "pwm", "l": side_report(left), "r": side_report(right)}
    return add_measured(report, vesc)


def add_measured(report, vesc):
    """Fold controller readings into a report. Readings already there (from the watcher) are kept."""
    seen = False
    for key, _ in SIDES:
        values = (vesc or {}).get(key)
        if values:
            block = dict(report.get(key) or {})
            for name, value in values.items():
                block.setdefault(name, value)
            report[key] = block
        seen = seen or bool(report.get(key) and report[key].get("a") is not None)
    if seen and "vesc" not in (report.get("src") or ""):
        report["src"] = (report["src"] + "+vesc") if report.get("src") else "vesc"
    return report


def describe(report):
    """One line for a screen: the command, then each motor."""
    if not report:
        return "no report"
    parts = [report.get("state") or "measured values only"]
    for key, name in SIDES:
        block = report.get(key)
        if not block:
            continue
        if block.get("a") is not None:
            text = f"{block['a']:.2f} A"
            if block.get("w") is not None:
                text += f" {block['w']:.0f} W"
        elif block.get("cmd_a") is not None:
            text = f"{block['cmd_a']:.2f} A"
        elif block.get("us") is not None:
            text = f"{block['us']:.0f} us"
        else:
            continue
        parts.append(f"{name[0].upper()} {text}")
        if block.get("fault"):
            parts.append(f"FAULT {block['fault']}")
    if "vesc" in (report.get("src") or ""):
        volts = [b["v"] for b in (report.get("l"), report.get("r")) if b and b.get("v") is not None]
        parts.append(f"{volts[0]:.1f} V measured" if volts else "measured")
    elif report.get("src") == "pwm" and (report.get("l") or report.get("r")):
        parts.append("commanded")
    return "   ".join(parts)


class MotorListener(threading.Thread):
    """
    Hub side. Where the motor command comes from, in this order:
      1. the motor menu's PWM outputs on this computer, when the menu runs here (pwm = the two channels)
      2. reports from the watcher on another computer, on UDP port 5006
    Controllers read over USB on this computer (--vesc-left, --vesc-right) are added to either.
    """

    def __init__(self, port=MOTOR_PORT, left_port=None, right_port=None, pwm=None, sysfs=SYSFS_PWM):
        super().__init__(daemon=True)
        self.port = port
        self.pwm = tuple(pwm) if pwm else None
        self.sysfs = sysfs
        self.stopping = False
        if self.pwm:
            self._status = "motor menu outputs read on this computer"
        else:
            self._status = f"no report yet on UDP {port}" if port else "no watcher expected"
        self.reports = 0
        self.sender = None
        self._last = None               # (arrival time, report)
        self.sock = None
        self.sides = None               # None until checked, then "ok", or "corrected" after a swap
        self.side_note = ""             # one line for the event log when the side check decides
        self._state = None              # the command, and since when, so readings can settle first
        self._state_since = 0.0
        self._streak = (None, 0)        # the side check's verdict on consecutive readings, and how many
        if port:
            self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            self.sock.bind(("0.0.0.0", port))      # no address reuse: a second hub on this computer is refused
            self.sock.settimeout(0.5)
        self.readers = start_readers(left_port, right_port)

    @property
    def ports(self):
        """The controllers' ports, by the name given and by the device it points to (the receiver search skips both)."""
        names = set()
        for reader in self.readers.values():
            names.update({reader.port, os.path.realpath(reader.port)})
        return names

    def _read_pwm(self):
        """The command on this computer's PWM outputs, or None when they are not read here."""
        if not self.pwm:
            return None
        chip = find_chip(self.sysfs, self.pwm)
        return build_report(read_output(chip, self.pwm[0]), read_output(chip, self.pwm[1]))

    def swap_sides(self, why):
        """Left reader becomes right and right becomes left. The stored ports are swapped too."""
        left, right = self.readers.get("l"), self.readers.get("r")
        self.readers = {key: reader for key, reader in (("l", right), ("r", left)) if reader is not None}
        try:
            config = load_config()
            config["vesc_left"] = right.port if right else ""
            config["vesc_right"] = left.port if left else ""
            for key in ("vesc_left", "vesc_right"):
                if not config[key]:
                    config.pop(key)
            save_config(config)
            stored = "nemo_config.json updated"
        except (OSError, SystemExit) as exc:
            stored = f"nemo_config.json NOT updated ({exc})"
        self.side_note = f"motor controller cables were swapped ({why}). Corrected from now on; {stored}"
        self._streak = (None, 0)

    def _check_sides(self, report, now=None):
        """Two controller cables swapped show up as current on the motor the menu holds at neutral.
        Readings lag a command by up to a couple of seconds, so each command gets SIDE_SETTLE_S first,
        and a verdict needs three readings in a row that agree."""
        now = now or time.time()
        state = report.get("state")
        if state != self._state:
            self._state, self._state_since, self._streak = state, now, (None, 0)
        if self.sides or state not in ("turn left", "turn right") or now - self._state_since < SIDE_SETTLE_S:
            return
        driven, idle = ("r", "l") if state == "turn left" else ("l", "r")
        a_driven = (report.get(driven) or {}).get("a")
        a_idle = (report.get(idle) or {}).get("a")
        if a_idle is not None and abs(a_idle) > 0.5:
            vote = "swapped"
        elif a_driven is not None and abs(a_driven) > 0.5 and (a_idle is None or abs(a_idle) < 0.2):
            vote = "ok"
        else:
            self._streak = (None, 0)
            return
        kind, count = self._streak
        self._streak = (vote, count + 1 if kind == vote else 1)
        if self._streak[1] < 3:
            return
        if vote == "ok":
            self.sides = "ok"
            self.side_note = f"motor controller sides checked during {state}: the cables are on the right sides"
        else:
            name = "left" if idle == "l" else "right"
            self.swap_sides(f"during {state} the {name} reading drew {abs(a_idle):.1f} A with that motor at neutral")
            self.sides = "corrected"
            for key in ("l", "r"):                  # this second's readings, relabelled
                report[key] = dict(report.get(key) or {})
            local = measured(self.readers)
            for key in ("l", "r"):
                block = {k: v for k, v in report[key].items() if k in ("us", "on", "cmd_a")}
                block.update(local.get(key) or {})
                report[key] = block or None

    @property
    def status(self):
        """What the hub shows while there is nothing to show: the controllers read here first, then the watcher."""
        return "   ".join(part for part in (reader_status(self.readers), self._status) if part)

    def _fresh_report(self, now):
        return self._last is not None and now - self._last[0] <= STALE_S

    def run(self):
        while not self.stopping and self.sock is not None:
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
            if not isinstance(message, dict) or message.get("type") != "prop":
                continue
            self._last = (time.time(), message)
            self.sender = sender[0]
            self.reports += 1
            self._status = f"reports from {sender[0]}"

    def snapshot(self, now=None):
        """The "prop" block for the telemetry record. None until something has been heard or read."""
        now = now or time.time()
        local = measured(self.readers, now)
        here = self._read_pwm()
        if here is not None and (here["state"] != "motor program not running" or not self._fresh_report(now)):
            # The menu runs on this computer (or nothing else is reporting): its outputs are the command.
            report = add_measured(dict(here, age_s=0.0), local)
        elif self._last is None:
            if not any(local.values()):
                return None
            report = add_measured({"state": None, "src": "", "age_s": None, "l": None, "r": None}, local)
        else:
            arrived, message = self._last
            age = now - arrived
            if age > STALE_S:
                report = {"state": "no report", "src": "", "age_s": round(age, 1), "l": None, "r": None}
            else:
                report = {"state": message.get("state"), "src": message.get("src") or "pwm", "age_s": round(age, 1),
                          "l": message.get("l"), "r": message.get("r")}
            report = add_measured(report, local)
        self._check_sides(report, now)
        if self.sides:
            report["sides"] = self.sides
        return report

    def close(self):
        self.stopping = True
        for reader in self.readers.values():
            reader.stopping = True
        if self.sock is not None:
            try:
                self.sock.close()
            except OSError:
                pass


# ---------------------------------------------------------------- settings file, finding the controllers

CONFIG = os.path.join(HERE, "nemo_config.json")


def load_config():
    try:
        with open(CONFIG, encoding="utf-8") as fh:
            return json.load(fh)
    except FileNotFoundError:
        return {}
    except ValueError as exc:
        sys.exit(f"{CONFIG} is not valid JSON: {exc}")


def save_config(config):
    with open(CONFIG, "w", encoding="utf-8") as fh:
        json.dump(config, fh, indent=2)
        fh.write("\n")


def find_vesc(wait=4.0):
    """Find the controllers on USB, check that each answers, store them for the hub. Returns an exit code."""
    if serial is None:
        print("pyserial is not installed: sudo apt install -y python3-serial")
        return 1
    found = vesc_ports()
    if not found:
        print("No motor controller found on USB. Check the USB cable at both ends, that the controller is powered")
        print("from the bus, and that VESC Tool is closed. python3 nemo_motors.py --list shows every port.")
        return 1
    print(f"{len(found)} controller(s) on USB. Asking each one for its values (read only):")
    answering = []
    for name, device, about in found:
        reader = VescReader(name)
        reader.start()
        deadline = time.time() + wait
        while time.time() < deadline and reader.replies == 0 and "not" not in reader.status:
            time.sleep(0.2)
        values = reader.snapshot()
        reader.stopping = True
        reader.join(timeout=3.0)
        if values:
            answering.append(name)
            print(f"  {name}\n      ({device}) answers: {values['v']:.1f} V in, motor {values['a']:.2f} A, "
                  f"{values['fet_c']:.0f} C, fault {values['fault']}"
                  + (f", firmware {reader.firmware}" if reader.firmware else ""))
        else:
            print(f"  {name}\n      ({device}) did not answer: {reader.status}")
    if not answering:
        print("\nNo controller answered. Is VESC Tool still connected to it? Nothing was stored.")
        return 1
    config = load_config()
    stored = [config.get("vesc_left", ""), config.get("vesc_right", "")]
    if sorted(port for port in stored if port) == sorted(answering):
        print("\nThese are the ports already stored. Left and right are kept as they were.")
    else:
        config["vesc_left"] = answering[0]
        if len(answering) > 1:
            config["vesc_right"] = answering[1]
        else:
            config.pop("vesc_right", None)
        save_config(config)
    print(f"\nIn {CONFIG}:")
    print(f"  left  = {config['vesc_left']}")
    print(f"  right = {config.get('vesc_right', '(none)')}")
    print("Which cable is which is a guess until the motors turn. The hub checks it by itself during")
    print("turn left (key 3) and turn right (key 4) and swaps them back if they are crossed.")
    print("To swap them by hand: python3 nemo_motors.py --swap-vesc")
    return 0


def swap_vesc():
    config = load_config()
    left, right = config.get("vesc_left", ""), config.get("vesc_right", "")
    if not (left or right):
        print("No controller ports stored yet. Run python3 nemo_motors.py --find-vesc first.")
        return 1
    config["vesc_left"], config["vesc_right"] = right, left
    for key in ("vesc_left", "vesc_right"):
        if not config[key]:
            config.pop(key)
    save_config(config)
    print(f"Swapped. left = {config.get('vesc_left', '(none)')}   right = {config.get('vesc_right', '(none)')}")
    print("A hub that is already running keeps its sides until it is restarted.")
    return 0


# ---------------------------------------------------------------- the watcher program

CSV_FIELDS = ["time_local", "time_unix", "state",
              "left_us", "left_on", "left_cmd_a", "right_us", "right_on", "right_cmd_a",
              "left_a", "left_in_a", "left_v", "left_w", "left_erpm", "left_duty", "left_fet_c", "left_fault",
              "right_a", "right_in_a", "right_v", "right_w", "right_erpm", "right_duty", "right_fet_c", "right_fault"]


def csv_row(now, report):
    row = {"time_local": datetime.fromtimestamp(now).strftime("%Y-%m-%d %H:%M:%S"),
           "time_unix": f"{now:.2f}", "state": report["state"]}
    for key, name in SIDES:
        block = report.get(key) or {}
        for field in ("us", "on", "cmd_a", "a", "in_a", "v", "w", "erpm", "duty", "fet_c", "fault"):
            value = block.get(field)
            if value is not None:
                row[f"{name}_{field}"] = int(value) if isinstance(value, bool) else value
    return row


def list_hardware(root):
    print("PWM outputs:")
    found = False
    for chip in sorted(glob.glob(os.path.join(root, "pwmchip*"))):
        outputs = sorted(glob.glob(os.path.join(chip, "pwm[0-9]*")))
        where = os.path.realpath(chip)
        header = any(name in where for name, _, _ in HEADER_PWM)
        print(f"  {chip}  ({where})" + ("  <- the one the motor menu uses" if header else ""))
        for folder in outputs:
            found = True
            pulse = read_number(os.path.join(folder, "duty_cycle"))
            on = read_number(os.path.join(folder, "enable"))
            print(f"    {os.path.basename(folder)}: pulse {pulse} ns, {'on' if on == 1 else 'off'}")
    if not found:
        print("  none exported. They appear while the motor menu is running.")
    print("\nUSB serial ports:")
    if list_ports is None:
        print("  pyserial is not installed (sudo apt install -y python3-serial). Only needed for --vesc-left / --vesc-right.")
        return
    ports = [p for p in list_ports.comports() if p.vid is not None]
    by_id = {os.path.realpath(link): link for link in glob.glob("/dev/serial/by-id/*")}
    for p in ports:
        note = "  <- looks like a VESC" if (p.vid, p.pid) == VESC_USB_ID else ""
        print(f"  {p.device}  {p.description}  {p.vid:04x}:{p.pid:04x}{note}")
        if os.path.realpath(p.device) in by_id:
            print(f"      {by_id[os.path.realpath(p.device)]}")
    if not ports:
        print("  none")


def parse_target(text):
    host, _, port = text.partition(":")
    return host, int(port) if port else MOTOR_PORT


def main():
    ap = argparse.ArgumentParser(description="N.E.M.O. motor watcher. Reads only.", epilog=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--hub", default="", metavar="ADDRESS[:PORT]",
                    help="where the reports go: the cart computer running nemo_hub.py (port 5006), "
                         "or home base directly (ADDRESS:5005)")
    ap.add_argument("--left", type=int, default=None,
                    help="PWM channel of the left motor, GPIO12. Found by itself: 0 on every Pi")
    ap.add_argument("--right", type=int, default=None,
                    help="PWM channel of the right motor, GPIO19. Found by itself: 3 on a Pi 5, 1 on a Pi 3 or 4")
    ap.add_argument("--vesc-left", default="", metavar="PORT", help="USB serial port of the left controller")
    ap.add_argument("--vesc-right", default="", metavar="PORT", help="USB serial port of the right controller")
    ap.add_argument("--period", type=float, default=1.0, help="seconds between reports")
    ap.add_argument("--log-dir", default=os.path.join(HERE, "logs"))
    ap.add_argument("--no-log", action="store_true")
    ap.add_argument("--list", action="store_true", help="show the PWM outputs and USB serial ports, then stop")
    ap.add_argument("--find-vesc", action="store_true",
                    help="find the motor controllers on USB, check each answers, store their ports for the hub")
    ap.add_argument("--swap-vesc", action="store_true", help="swap the stored left and right controller ports")
    ap.add_argument("--sysfs", default=SYSFS_PWM, help=argparse.SUPPRESS)
    ap.add_argument("--count", type=int, default=0, help=argparse.SUPPRESS)
    args = ap.parse_args()

    if args.list:
        list_hardware(args.sysfs)
        return
    found = header_pwm(args.sysfs)
    if args.left is None:
        args.left = found[1] if found else 0
    if args.right is None:
        args.right = found[2] if found else 3
    if args.find_vesc:
        sys.exit(find_vesc())
    if args.swap_vesc:
        sys.exit(swap_vesc())
    if (args.vesc_left or args.vesc_right) and serial is None:
        sys.exit("pyserial is not installed: sudo apt install -y python3-serial   (or leave --vesc-left / --vesc-right out)")
    for port in (args.vesc_left, args.vesc_right):
        if port and not_a_vesc(port):
            sys.exit(not_a_vesc(port))
    if args.vesc_left and args.vesc_left == args.vesc_right:
        sys.exit("--vesc-left and --vesc-right name the same port. One cable reads one controller: give only that side.")

    target = parse_target(args.hub) if args.hub else None
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    readers = start_readers(args.vesc_left, args.vesc_right)
    host = platform.node() or "motor computer"

    log_file = writer = None
    if not args.no_log:
        os.makedirs(args.log_dir, exist_ok=True)
        path = os.path.join(args.log_dir, f"motors_{datetime.now().strftime('%Y%m%d_%H%M%S')}.csv")
        log_file = open(path, "w", newline="", encoding="utf-8")
        writer = csv.DictWriter(log_file, fieldnames=CSV_FIELDS)
        writer.writeheader()
        print(f"Logging to {path}")
    print("Reports go to " + (f"{target[0]}:{target[1]}" if target else "this screen and the log only (no --hub given)"))
    print("Reading only. Ctrl+C stops the watcher. The motor menu is not affected.\n")

    seq = 0
    last_state = None
    send_errors = 0
    next_tick = time.time()
    try:
        while True:
            now = time.time()
            chip = find_chip(args.sysfs, (args.left, args.right))
            left, right = read_output(chip, args.left), read_output(chip, args.right)
            report = build_report(left, right, measured(readers, now))
            message = {"v": 1, "type": "prop", "seq": seq, "t": round(now, 2), "host": host}
            message.update(report)
            sent = ""
            if target:
                try:
                    sock.sendto(json.dumps(message, separators=(",", ":")).encode("utf-8"), target)
                    sent = f"   -> {target[0]}"
                except OSError as exc:
                    send_errors += 1
                    sent = f"   NOT SENT ({exc.strerror or type(exc).__name__})"
            if writer:
                writer.writerow(csv_row(now, report))
                log_file.flush()
            line = f"{datetime.fromtimestamp(now).strftime('%H:%M:%S')}  {describe(report)}{sent}"
            if readers:
                line += f"   [{reader_status(readers)}]"
            print(("\n" if report["state"] != last_state and last_state is not None else "") + line, flush=True)
            last_state = report["state"]
            seq += 1
            if args.count and seq >= args.count:
                break
            next_tick += args.period
            time.sleep(max(0.0, next_tick - time.time()))
    except KeyboardInterrupt:
        print("\nWatcher stopped. The motor outputs were not touched.")
    finally:
        for reader in readers.values():
            reader.stopping = True
        if log_file:
            log_file.close()
    if send_errors:
        print(f"{send_errors} reports could not be sent. Check the --hub address and the network.")


if __name__ == "__main__":
    main()
