"""
UM982 receiver: serial port handling and parsing of NMEA 0183 and UNIHEADINGA.

Needs pyserial for a live receiver. Replaying a saved log needs nothing.

Heading convention: the receiver reports the direction from the Master antenna
to the Slave antenna, clockwise from true north. A heading is only trusted
while UNIHEADINGA reports a fixed solution (SOL_COMPUTED, NARROW_INT). Before
that the receiver still sends HDT sentences, and their values mean nothing.
"""

import math
import os
import threading
import time
import zlib
from datetime import datetime, timezone

try:
    import serial
    from serial.tools import list_ports
except ImportError:
    serial = None
    list_ports = None

BAUD = 230400

# One program per port. On the Pi a second hub on the same port takes half the bytes and both logs fill
# with failed checksums (Nov 23). With the lock the second one is refused and says so.
EXCLUSIVE = {"exclusive": True} if os.name == "posix" else {}

# Sent each time the port opens. GGA, RMC and GST are already in the
# receiver's saved configuration; these add heading, course and the heading
# solution quality for the session only.
SETUP_COMMANDS = ("GPHDT 0.2", "GPVTG 0.2", "UNIHEADINGA 1")

HEADING_HOLD_S = 2.5    # UNIHEADINGA arrives once a second
QUIET_S = 3.0           # no GGA for this long: treat the receiver as silent
MIN_SPEED_KN = 0.5      # course over ground is noise below this


def nmea_checksum_ok(line):
    if not line.startswith("$") or "*" not in line:
        return False
    body, _, tail = line[1:].rpartition("*")
    try:
        want = int(tail[:2], 16)
    except ValueError:
        return False
    got = 0
    for ch in body:
        got ^= ord(ch)
    return got == want


def unicore_crc_ok(line):
    """Unicore ASCII logs (#...*hhhhhhhh) carry a 32-bit CRC over the text between # and *."""
    if not line.startswith("#") or "*" not in line:
        return False
    body, _, tail = line[1:].rpartition("*")
    try:
        want = int(tail[:8], 16)
    except ValueError:
        return False
    got = zlib.crc32(body.encode("ascii", "replace"), 0xFFFFFFFF) ^ 0xFFFFFFFF
    return got == want


def to_degrees(value, hemisphere):
    """NMEA ddmm.mmmm or dddmm.mmmm to signed decimal degrees."""
    if not value or not hemisphere:
        return None
    dot = value.find(".")
    if dot < 3:
        return None
    degrees = int(value[:dot - 2]) + float(value[dot - 2:]) / 60.0
    return -degrees if hemisphere in "SW" else degrees


def angle_diff(a, b):
    """Signed smallest difference a - b in degrees, from -180 to 180."""
    return (a - b + 180.0) % 360.0 - 180.0


class Receiver:
    """Latest solution from the receiver. Fed one line at a time, read with snapshot()."""

    def __init__(self):
        self.lock = threading.Lock()
        self.lines = 0
        self.bad = 0
        self.sentences = {}
        self.events = []        # (name, value) pairs for the log, drained by the caller
        self.replies = []       # receiver answers to setup commands
        self.port = None
        self.connected = False
        self.power_cycles = 0
        self.expect_solution = False    # set when UNIHEADINGA has been requested this session
        self._clear(None)

    def _clear(self, now):
        self.t_open = now
        self.t_first_line = None
        self.t_first_fix = None
        self.t_first_heading = None
        self.fix = 0
        self.sats = 0
        self.hdop = None
        self.lat = None
        self.lon = None
        self.alt_m = None
        self.sog_kn = None
        self.cog_deg = None
        self.acc_m = None
        self.utc_time = ""
        self.utc_date = ""
        self.heading = None
        self.solution = ""
        self.baseline_m = None
        self.pitch_deg = None
        self.heading_sd = None
        self.t_gga = 0.0
        self.t_hdt = 0.0
        self.t_gst = 0.0
        self.t_solution = 0.0
        self.t_locked = 0.0
        self._last_epoch = None
        self.rate_hz = None

    def port_opened(self, port, now):
        """A new power cycle: clear the solution and restart the first-fix clock."""
        with self.lock:
            self._clear(now)
            self.port = port
            self.connected = True
            self.power_cycles += 1

    def port_closed(self):
        with self.lock:
            self.connected = False

    def feed(self, line, now):
        with self.lock:
            self.lines += 1
            if self.t_first_line is None:
                self.t_first_line = now
            if line.startswith("#UNIHEADINGA"):
                if unicore_crc_ok(line):
                    self._heading_solution(line, now)
                else:
                    self.bad += 1
            elif line.startswith("$command") or line.startswith("$CONFIG"):
                self.replies.append(line)
            elif line.startswith("$"):
                if nmea_checksum_ok(line):
                    self._nmea(line, now)
                else:
                    self.bad += 1

    def _nmea(self, line, now):
        f = line.split("*")[0].split(",")
        kind = f[0][3:]
        self.sentences[kind] = self.sentences.get(kind, 0) + 1
        try:
            if kind == "GGA":
                self.fix = int(f[6] or 0)
                self.sats = int(f[7] or 0)
                self.hdop = float(f[8]) if f[8] else None
                if self.fix > 0:
                    self.lat = to_degrees(f[2], f[3])
                    self.lon = to_degrees(f[4], f[5])
                    self.alt_m = float(f[9]) if f[9] else None
                    if self.t_first_fix is None and self.lat is not None:
                        self.t_first_fix = now
                        if self.t_open is not None:
                            self.events.append(("FIRST_FIX", round(now - self.t_open, 1)))
                else:
                    self.lat = self.lon = self.alt_m = None
                self.t_gga = now
                self._epoch(f[1])
            elif kind == "RMC":
                self.utc_time, self.utc_date = f[1], f[9]
                if f[2] == "A":
                    self.sog_kn = float(f[7]) if f[7] else None
                    self.cog_deg = float(f[8]) if f[8] else None
                else:
                    self.sog_kn = self.cog_deg = None
            elif kind == "VTG":
                if len(f) > 9 and f[9] != "N":
                    if f[5]:
                        self.sog_kn = float(f[5])
                    if f[1]:
                        self.cog_deg = float(f[1])
            elif kind == "HDT":
                if f[1]:
                    self.heading = float(f[1])
                    self.t_hdt = now
            elif kind == "GST":
                if f[6] and f[7]:
                    self.acc_m = math.hypot(float(f[6]), float(f[7]))
                    self.t_gst = now
        except (IndexError, ValueError):
            self.bad += 1

    def _heading_solution(self, line, now):
        try:
            f = line.split(";", 1)[1].split("*")[0].split(",")
            status, kind = f[0], f[1]
            length, pitch, sd = float(f[2]), float(f[4]), float(f[6])
        except (IndexError, ValueError):
            self.bad += 1
            return
        self.sentences["UNIHEADINGA"] = self.sentences.get("UNIHEADINGA", 0) + 1
        self.t_solution = now
        self.solution = kind if status == "SOL_COMPUTED" else status
        if status == "SOL_COMPUTED" and kind == "NARROW_INT":
            self.t_locked = now
            self.baseline_m, self.pitch_deg, self.heading_sd = length, pitch, sd
            if self.t_first_heading is None:
                self.t_first_heading = now
                if self.t_open is not None:
                    self.events.append(("FIRST_HEADING", round(now - self.t_open, 1)))

    def _epoch(self, hhmmss):
        """Output rate from the spacing between consecutive GGA epochs."""
        try:
            t = int(hhmmss[0:2]) * 3600 + int(hhmmss[2:4]) * 60 + float(hhmmss[4:])
        except (ValueError, IndexError):
            return
        if self._last_epoch is not None:
            step = (t - self._last_epoch) % 86400.0
            if 0.0 < step <= 2.0:
                self.rate_hz = 1.0 / step
        self._last_epoch = t

    def utc(self):
        """GNSS time of the last RMC sentence as a datetime, or None."""
        try:
            d, t = self.utc_date, self.utc_time
            whole, _, frac = t.partition(".")
            stamp = datetime.strptime(d + whole, "%d%m%y%H%M%S")
            micro = int((frac + "000000")[:6]) if frac else 0
            return stamp.replace(microsecond=micro, tzinfo=timezone.utc)
        except (ValueError, TypeError):
            return None

    def snapshot(self, now, heading_offset=0.0):
        """Values for the display, the log and the telemetry record."""
        with self.lock:
            quiet = (now - self.t_gga) > QUIET_S
            fix = 0 if quiet else self.fix
            have_solution = (now - self.t_solution) <= HEADING_HOLD_S
            locked = (now - self.t_locked) <= HEADING_HOLD_S
            hdt_fresh = self.heading is not None and (now - self.t_hdt) <= QUIET_S
            if not hdt_fresh:
                state, raw = "NONE", None
            elif locked:
                state, raw = "LOCKED", self.heading
            elif have_solution or self.expect_solution:
                state, raw = "NOT LOCKED", None     # float or no solution: the number is not usable
            else:
                state, raw = "UNVERIFIED", self.heading   # UNIHEADINGA is not enabled
            moving = fix and self.sog_kn is not None and self.sog_kn >= MIN_SPEED_KN
            utc = None if quiet else self.utc()     # a stale time would read as growing telemetry delay
            return {
                "connected": self.connected,
                "port": self.port,
                "fix": fix,
                "sats": 0 if quiet else self.sats,
                "hdop": None if quiet else self.hdop,
                "lat": self.lat if fix else None,
                "lon": self.lon if fix else None,
                "alt_m": self.alt_m if fix else None,
                "sog_kn": self.sog_kn if fix else None,
                "cog_deg": self.cog_deg if moving else None,
                "acc_m": self.acc_m if fix and (now - self.t_gst) <= QUIET_S else None,
                "hdg_state": state,
                "hdg_raw_deg": raw,
                "hdg_deg": None if raw is None else (raw + heading_offset) % 360.0,
                "baseline_m": self.baseline_m if locked else None,
                "pitch_deg": self.pitch_deg if locked else None,
                "hdg_sd_deg": self.heading_sd if locked else None,
                "solution": self.solution if have_solution else "",
                "utc": utc,
                "ttff_s": None if self.t_first_fix is None or self.t_open is None
                          else self.t_first_fix - self.t_open,
                "tth_s": None if self.t_first_heading is None or self.t_open is None
                         else self.t_first_heading - self.t_open,
                "rate_hz": self.rate_hz,
                "lines": self.lines,
                "bad": self.bad,
                "power_cycles": self.power_cycles,
            }


class RawLog:
    """Receiver lines exactly as received, one per line, each with a PC timestamp."""

    def __init__(self, path):
        self.path = path
        self.lock = threading.Lock()
        self.fh = open(path, "a", encoding="utf-8")

    @staticmethod
    def stamp(now):
        return datetime.fromtimestamp(now).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3]

    def write(self, now, text):
        with self.lock:
            self.fh.write(f"{self.stamp(now)}\t{text}\n")

    def flush(self):
        with self.lock:
            self.fh.flush()

    def close(self):
        with self.lock:
            self.fh.close()


VESC_USB_ID = (0x0483, 0x5740)      # a motor controller's own USB port. Never the receiver, which is a serial adapter


def usb_serial_ports():
    """Serial ports that belong to USB devices. Bluetooth COM ports are skipped: opening one can hang.
    Motor controllers are skipped too: the receiver search must not hold their ports."""
    if list_ports is None:
        return []
    return [p.device for p in list_ports.comports() if p.vid is not None and (p.vid, p.pid) != VESC_USB_ID]


class SerialSource(threading.Thread):
    """
    Opens the receiver's port, logs every line and feeds the Receiver.

    With port "auto" it takes the first USB serial port that sends NMEA at the
    configured baud rate. If the receiver is unplugged it waits and reopens, so
    one run can hold several power cycles, each with its own time to first fix.
    """

    def __init__(self, receiver, raw_log, port="auto", baud=BAUD, setup=True):
        super().__init__(daemon=True)
        self.receiver = receiver
        self.raw_log = raw_log
        self.port = port
        self.baud = baud
        self.setup = setup
        self.stopping = False
        self.status = "waiting for the receiver"
        self._rejected = {}
        self._present = set()
        self._appeared = {}
        self.skip = set()           # ports that belong to something else (the motor controllers)

    def run(self):
        if serial is None:
            self.status = "pyserial is not installed (pip install pyserial)"
            return
        while not self.stopping:
            ser, name, t_open = self._open()
            if ser is None:
                time.sleep(0.2)
                continue
            self.receiver.port_opened(name, t_open)
            self.raw_log.write(t_open, f"PORT_OPEN {name} {self.baud}")
            self.status = f"{name} open"
            try:
                self._read(ser, t_open)
            except (serial.SerialException, OSError) as exc:
                self.status = f"receiver unplugged ({type(exc).__name__}), waiting"
            finally:
                try:
                    ser.close()
                except Exception:
                    pass
                self.receiver.port_closed()
                self.raw_log.write(time.time(), "PORT_CLOSED")
                self.raw_log.flush()

    def _open(self):
        candidates = [self.port] if self.port != "auto" else [
            p for p in usb_serial_ports() if p not in self.skip and os.path.realpath(p) not in self.skip]
        if self.port == "auto":
            for name in candidates:
                if name not in self._present:
                    self._appeared[name] = time.time()
            self._present = set(candidates)
        for name in candidates:
            if self._rejected.get(name, 0) > time.time():
                continue
            try:
                ser = serial.Serial(name, baudrate=self.baud, timeout=0.2, **EXCLUSIVE)
            except (serial.SerialException, OSError) as exc:
                if "exclusively lock" in str(exc):
                    self.status = f"{name} is held by another program. Is a second hub running?"
                continue
            t_open = self._appeared.get(name, time.time()) if self.port == "auto" else time.time()
            try:
                ser.set_buffer_size(rx_size=1 << 16)     # Windows only
            except Exception:
                pass
            if self.port != "auto":
                return ser, name, t_open
            # auto: keep the port only if it talks like the receiver
            deadline = time.time() + 2.5
            seen = b""
            try:
                while time.time() < deadline and not self.stopping:
                    seen += ser.read(256)
                    if b"$G" in seen or b"#UNI" in seen:
                        ser.reset_input_buffer()
                        return ser, name, t_open
            except (serial.SerialException, OSError):
                pass
            ser.close()
            self._rejected[name] = time.time() + 10.0
            self.status = f"{name} is not sending NMEA at {self.baud} baud"
        return None, None, None

    def _read(self, ser, t_open):
        pending = list(SETUP_COMMANDS) if self.setup else []
        self.receiver.expect_solution = self.setup
        next_send = None
        buf = b""
        last_flush = time.time()
        while not self.stopping:
            chunk = ser.read(4096)
            now = time.time()
            if chunk:
                buf += chunk
                while b"\n" in buf:
                    raw, buf = buf.split(b"\n", 1)
                    line = raw.decode("ascii", errors="replace").strip()
                    if line:
                        self.raw_log.write(now, line)
                        self.receiver.feed(line, now)
                self._log_events(now)
            first = self.receiver.t_first_line
            if pending and next_send is None:
                # wait until the receiver is talking, or ask anyway after 4 s of silence
                if (first and now - first > 1.0) or (first is None and now - t_open > 4.0):
                    next_send = now
            if pending and next_send is not None and now >= next_send:
                command = pending.pop(0)
                ser.write((command + "\r\n").encode("ascii"))
                self.raw_log.write(now, f"SENT {command}")
                next_send = now + 0.3
            if now - last_flush > 1.0:
                self.raw_log.flush()
                last_flush = now

    def _log_events(self, now):
        with self.receiver.lock:
            events, self.receiver.events = self.receiver.events, []
        for name, value in events:
            self.raw_log.write(now, f"{name} {value}")


class ReplaySource(threading.Thread):
    """Plays a saved log back through the Receiver, for bench work without the hardware."""

    def __init__(self, receiver, raw_log, path, speed=1.0):
        super().__init__(daemon=True)
        self.receiver = receiver
        self.raw_log = raw_log
        self.path = path
        self.speed = max(speed, 0.01)
        self.stopping = False
        self.status = f"replaying {os.path.basename(path)}"
        self.finished = False

    def run(self):
        t_log0 = None
        t_wall0 = time.time()
        self.receiver.port_opened("replay", t_wall0)
        self.raw_log.write(t_wall0, f"PORT_OPEN replay:{os.path.basename(self.path)} 0")
        with open(self.path, "r", encoding="utf-8", errors="replace") as fh:
            for row in fh:
                if self.stopping:
                    break
                row = row.rstrip("\r\n")
                stamp, tab, line = row.partition("\t")
                if not tab:
                    stamp, line = "", row          # a plain NMEA file with no timestamps
                if stamp:
                    try:
                        t_log = datetime.strptime(stamp, "%Y-%m-%dT%H:%M:%S.%f").timestamp()
                    except ValueError:
                        t_log = None
                    if t_log is not None:
                        if t_log0 is None:
                            t_log0 = t_log
                        wait = t_wall0 + (t_log - t_log0) / self.speed - time.time()
                        if wait > 0:
                            time.sleep(wait)
                else:
                    time.sleep(0.008 / self.speed)
                if not line.startswith(("$", "#")):
                    continue
                now = time.time()
                self.raw_log.write(now, line)
                self.receiver.feed(line, now)
                with self.receiver.lock:
                    events, self.receiver.events = self.receiver.events, []
                for name, value in events:
                    self.raw_log.write(now, f"{name} {value}")
        self.finished = True
        self.status = "replay finished"
        self.receiver.port_closed()
