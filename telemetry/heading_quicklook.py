#!/usr/bin/env python3
"""
UM982 dual-antenna (Master + Slave) heading quick look.

Logs every line the receiver sends (with PC timestamps), shows the heading live,
and prints a summary per marked position when you quit.

    pip install pyserial

    python heading_quicklook.py --setup
        Start this FIRST, then plug the receiver in. The script waits for the new COM port,
        so time-to-first-fix and time-to-first-heading are measured from power-on.
        --setup turns on HDT / THS / VTG / UNIHEADINGA on the USB port for this session.
        (If the receiver is already plugged in, name the port:  --port COM4)

    python heading_quicklook.py --setup --save
        Same, and sends SAVECONFIG so the heading output survives a power cycle.

While it runs, type a label and press Enter to mark a position (for example: A, B, C).
Everything logged after a label belongs to that position. Type q and Enter to stop.

Files (in logs/ next to this script):
    heading_YYYYMMDD_HHMMSS.log           raw receiver lines, each with a PC timestamp
    heading_YYYYMMDD_HHMMSS_summary.txt   the summary printed at the end
"""

import argparse
import math
import os
import sys
import threading
import time
from datetime import datetime

try:
    import serial
except ImportError:
    sys.exit("pyserial is not installed. Run:  pip install pyserial")

SETUP_COMMANDS = ["GPHDT 0.2", "GPTHS 0.2", "GPVTG 0.2", "UNIHEADINGA 1"]


def nmea_ok(line):
    """True if a $...*hh sentence has a valid checksum."""
    if not line.startswith("$") or "*" not in line:
        return False
    body, _, cs = line[1:].rpartition("*")
    try:
        want = int(cs[:2], 16)
    except ValueError:
        return False
    got = 0
    for ch in body:
        got ^= ord(ch)
    return got == want


def circ_stats(deg_list):
    """Circular mean and standard deviation (degrees) of a list of headings."""
    n = len(deg_list)
    if n == 0:
        return None, None
    s = sum(math.sin(math.radians(d)) for d in deg_list) / n
    c = sum(math.cos(math.radians(d)) for d in deg_list) / n
    mean = math.degrees(math.atan2(s, c)) % 360.0
    r = min(1.0, math.hypot(s, c))
    std = math.degrees(math.sqrt(max(0.0, -2.0 * math.log(r)))) if r > 0 else 180.0
    return mean, std


def ang_diff(a, b):
    """Signed smallest difference a - b in degrees (-180..180]."""
    return (a - b + 180.0) % 360.0 - 180.0


class Segment:
    def __init__(self, label):
        self.label = label
        self.t_start = time.time()
        self.t_end = None
        self.hdt = []          # NMEA HDT / THS headings
        self.uni_hdg = []      # UNIHEADINGA heading, fixed (NARROW_INT) solutions only
        self.uni_len = []      # UNIHEADINGA baseline length (m), fixed solutions only
        self.uni_pitch = []
        self.uni_std = []
        self.uni_total = 0     # all UNIHEADINGA messages seen
        self.uni_fixed = 0     # ... with SOL_COMPUTED + NARROW_INT
        self.hdt_unlocked = 0  # HDT/THS sentences ignored because the heading was not locked


class State:
    def __init__(self):
        self.lock = threading.Lock()
        self.t0 = None               # when the port opened (about power-on if plugged in after start)
        self.first_line = None
        self.first_fix = None
        self.first_heading = None
        self.fix = 0
        self.sats = 0
        self.hdt = None
        self.hdt_src = ""
        self.uni = None              # (sol, typ, length, heading, pitch, hdgstd, nsat)
        self.lines = 0
        self.bad = 0
        self.responses = []
        self.segments = [Segment("(before first label)")]
        self.stop = False
        self.warned = False
        self.locked_at = 0.0         # time of the last UNIHEADINGA with a locked (NARROW_INT) solution
        self.lock_hint = False

    @property
    def seg(self):
        return self.segments[-1]


def handle_line(st, line, now):
    with st.lock:
        st.lines += 1
        if st.first_line is None:
            st.first_line = now
        if line.startswith("$command") or line.lower().startswith("$config"):
            st.responses.append(line)
            return
        if line.startswith("#UNIHEADINGA"):
            try:
                body = line.split(";", 1)[1].split("*")[0]
                f = body.split(",")
                sol, typ = f[0], f[1]
                length, heading, pitch = float(f[2]), float(f[3]), float(f[4])
                hdgstd = float(f[6])
                nsat = int(f[10])
            except (IndexError, ValueError):
                st.bad += 1
                return
            st.uni = (sol, typ, length, heading, pitch, hdgstd, nsat)
            st.seg.uni_total += 1
            if sol == "SOL_COMPUTED" and typ == "NARROW_INT":
                st.locked_at = now
                st.seg.uni_fixed += 1
                st.seg.uni_hdg.append(heading)
                st.seg.uni_len.append(length)
                st.seg.uni_pitch.append(pitch)
                st.seg.uni_std.append(hdgstd)
                if st.first_heading is None:
                    st.first_heading = now
            return
        if not line.startswith("$"):
            return
        if not nmea_ok(line):
            st.bad += 1
            return
        f = line.split("*")[0].split(",")
        kind = f[0][3:]
        try:
            if kind == "GGA":
                st.fix = int(f[6] or 0)
                st.sats = int(f[7] or 0)
                if st.fix > 0 and st.first_fix is None:
                    st.first_fix = now
            elif kind in ("HDT", "THS") and f[1]:
                if kind == "THS" and (len(f) < 3 or f[2] != "A"):
                    return
                if kind == "THS" and st.hdt_src == "HDT":
                    return                      # HDT is arriving too: do not count the same epoch twice
                st.hdt, st.hdt_src = float(f[1]), kind
                if now - st.locked_at <= 1.6:   # UNIHEADINGA (1 Hz) said NARROW_INT within the last epoch
                    st.seg.hdt.append(st.hdt)
                else:
                    st.seg.hdt_unlocked += 1
        except (IndexError, ValueError):
            st.bad += 1


def reader(ser, st, log, args):
    pending = []            # setup commands still to send
    next_send = None
    buf = b""
    while not st.stop:
        try:
            chunk = ser.read(4096)
        except serial.SerialException as exc:
            print(f"\n[serial error: {exc}]")
            st.stop = True
            break
        now = time.time()
        stamp = datetime.fromtimestamp(now).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3]
        if chunk:
            buf += chunk
            while b"\n" in buf:
                raw, buf = buf.split(b"\n", 1)
                line = raw.decode("ascii", errors="replace").strip()
                if not line:
                    continue
                log.write(f"{stamp}\t{line}\n")
                handle_line(st, line, now)
        # send the setup commands one at a time, 0.3 s apart, once the receiver is talking
        talking = st.first_line and now - st.first_line > 1.0
        silent = st.first_line is None and now - st.t0 > 4.0      # no output configured: ask anyway
        if args.setup and next_send is None and (talking or silent):
            pending = SETUP_COMMANDS + (["SAVECONFIG"] if args.save else [])
            next_send = now
        if st.first_line is None and not st.warned and now - st.t0 > 10.0:
            st.warned = True
            print("   No data from the receiver yet. Check the cable (must be a data cable) and --baud (230400).")
        if pending and now >= next_send:
            cmd = pending.pop(0)
            ser.write((cmd + "\r\n").encode("ascii"))
            log.write(f"{stamp}\tSENT {cmd}\n")
            next_send = now + 0.3
        log.flush()


def status_printer(st):
    while not st.stop:
        time.sleep(1.0)
        with st.lock:
            while st.responses:
                print("   receiver: " + st.responses.pop(0))
            hdt = f"{st.hdt_src} {st.hdt:7.2f}" if st.hdt is not None else "HDT    ---"
            if st.uni:
                sol, typ, length, heading, pitch, hdgstd, nsat = st.uni
                if sol != "SOL_COMPUTED":
                    uni = "NO HEADING YET (waiting for satellites on both antennas)"
                elif typ == "NARROW_INT":
                    uni = (f"LOCKED  spacing {length:6.3f} m  hdg {heading:7.2f}  "
                           f"pitch {pitch:6.2f}  sd {hdgstd:5.2f}  sats {nsat}")
                else:
                    uni = (f"NOT LOCKED ({typ}), ignore the numbers:  spacing {length:6.3f} m  "
                           f"hdg {heading:7.2f}  sats {nsat}")
            else:
                uni = "no UNIHEADINGA yet"
            if (not st.lock_hint and st.first_heading is None and st.first_fix
                    and time.time() - st.first_fix > 120.0):
                st.lock_hint = True
                print("   Not locked 2 minutes after the position fix. Check: both antennas upright and fixed to the")
                print("   board, open sky all around, nobody standing over them, nothing moving.")
            label = st.seg.label
            fix, sats = st.fix, st.sats
        clock = datetime.now().strftime("%H:%M:%S")
        print(f"{clock} [{label}] fix {fix} sats {sats:2d} | {hdt} | {uni}")


def summarize(st):
    out = []
    out.append("UM982 dual-antenna heading quick look")
    out.append(f"Started (port open): {datetime.fromtimestamp(st.t0).strftime('%Y-%m-%d %H:%M:%S')}")
    if st.first_fix:
        out.append(f"Time to first position fix after port open: {st.first_fix - st.t0:.1f} s")
    else:
        out.append("No position fix seen.")
    if st.first_heading:
        out.append(f"Time to first LOCKED heading after port open: {st.first_heading - st.t0:.1f} s")
    else:
        out.append("The heading never locked (no NARROW_INT solution). Nothing below is a usable heading.")
    out.append(f"Lines received: {st.lines}   bad/corrupt: {st.bad}")
    out.append("")
    hdr = (f"{'position':<22}{'secs':>6}{'HDT n':>7}{'HDT mean':>10}{'HDT sd':>8}"
           f"{'UNI n':>7}{'locked %':>9}{'UNI mean':>10}{'UNI sd':>8}{'spacing m':>12}{'spac sd mm':>12}{'pitch':>8}")
    out.append(hdr)
    means = []
    for seg in st.segments:
        dur = (seg.t_end or time.time()) - seg.t_start
        hm, hs = circ_stats(seg.hdt)
        um, us = circ_stats(seg.uni_hdg)
        if seg.uni_len:
            lm = sum(seg.uni_len) / len(seg.uni_len)
            ls = (sum((x - lm) ** 2 for x in seg.uni_len) / len(seg.uni_len)) ** 0.5 * 1000.0
            pm = sum(seg.uni_pitch) / len(seg.uni_pitch)
        else:
            lm = ls = pm = None
        pct = 100.0 * seg.uni_fixed / seg.uni_total if seg.uni_total else 0.0
        fmt = lambda v, w, p: (f"{v:>{w}.{p}f}" if v is not None else f"{'---':>{w}}")
        out.append(f"{seg.label[:21]:<22}{dur:>6.0f}{len(seg.hdt):>7}{fmt(hm, 10, 2)}{fmt(hs, 8, 2)}"
                   f"{seg.uni_total:>7}{pct:>9.0f}{fmt(um, 10, 2)}{fmt(us, 8, 2)}{fmt(lm, 12, 4)}{fmt(ls, 12, 1)}{fmt(pm, 8, 2)}")
        best = hm if hm is not None else um
        means.append((seg.label, best))
    out.append("")
    out.append("Change in mean heading between consecutive positions:")
    prev = None
    for label, m in means:
        if m is None:
            continue
        if prev is not None:
            out.append(f"  {prev[0]} -> {label}: {ang_diff(m, prev[1]):+.2f} deg")
        prev = (label, m)
    out.append("")
    ignored = sum(seg.hdt_unlocked for seg in st.segments)
    out.append(f"Only LOCKED (NARROW_INT) headings are counted. Unlocked heading sentences ignored: {ignored}")
    out.append("HDT = NMEA heading sentence (HDT or THS).  UNI = UNIHEADINGA.  spacing = antenna spacing the receiver measured.")
    out.append("Heading is the direction from the Master antenna to the Slave antenna, clockwise from true north.")
    return "\n".join(out)


def main():
    ap = argparse.ArgumentParser(description="UM982 dual-antenna heading quick look")
    ap.add_argument("--port", default=None, help="serial port, e.g. COM4. Leave it off to use whichever port appears when you plug in")
    ap.add_argument("--baud", type=int, default=230400)
    ap.add_argument("--setup", action="store_true",
                    help="turn on HDT, THS, VTG and UNIHEADINGA on this port for the session")
    ap.add_argument("--save", action="store_true", help="with --setup: also send SAVECONFIG")
    ap.add_argument("--log-dir", default=os.path.join(os.path.dirname(os.path.abspath(__file__)), "logs"))
    args = ap.parse_args()

    os.makedirs(args.log_dir, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    log_path = os.path.join(args.log_dir, f"heading_{stamp}.log")
    sum_path = os.path.join(args.log_dir, f"heading_{stamp}_summary.txt")

    port = args.port
    if not port:
        from serial.tools import list_ports
        before = {p.device for p in list_ports.comports()}
        print("No --port given. Plug the receiver in now and I will use the new COM port (Ctrl+C to cancel).")
        print(f"Ports already present: {', '.join(sorted(before)) or 'none'}")
        while not port:
            time.sleep(0.2)
            new = {p.device for p in list_ports.comports()} - before
            if new:
                port = sorted(new)[0]
    else:
        print(f"Waiting for {port} ... plug the receiver in now (Ctrl+C to cancel).")
    args.port = port
    ser = None
    while ser is None:
        try:
            ser = serial.Serial(port, baudrate=args.baud, timeout=0.2)
        except serial.SerialException:
            time.sleep(0.2)
    try:
        ser.set_buffer_size(rx_size=1 << 16)      # Windows only; ignore elsewhere
    except Exception:
        pass
    st = State()
    st.t0 = time.time()
    print(f"{args.port} open at {args.baud}. Logging to {log_path}")
    print("Type a label + Enter to mark a position (A, B, C ...). Type q + Enter to stop.\n")

    with open(log_path, "w", encoding="utf-8") as log:
        log.write(f"{datetime.fromtimestamp(st.t0).strftime('%Y-%m-%dT%H:%M:%S.%f')[:-3]}\tPORT_OPEN {args.port} {args.baud}\n")
        t_read = threading.Thread(target=reader, args=(ser, st, log, args), daemon=True)
        t_stat = threading.Thread(target=status_printer, args=(st,), daemon=True)
        t_read.start()
        t_stat.start()
        try:
            while not st.stop:
                label = input().strip()
                if not label:
                    continue
                if label.lower() in ("q", "quit", "exit"):
                    break
                now = time.time()
                with st.lock:
                    st.seg.t_end = now
                    st.segments.append(Segment(label))
                    log.write(f"{datetime.fromtimestamp(now).strftime('%Y-%m-%dT%H:%M:%S.%f')[:-3]}\tMARK {label}\n")
                print(f"   --- marked position '{label}' ---")
        except (KeyboardInterrupt, EOFError):
            pass
        st.stop = True
        time.sleep(0.5)
        with st.lock:
            st.seg.t_end = time.time()
            text = summarize(st)
            log.write(f"{datetime.now().strftime('%Y-%m-%dT%H:%M:%S.%f')[:-3]}\tEND\n")
    try:
        ser.close()
    except Exception:
        pass
    with open(sum_path, "w", encoding="utf-8") as fh:
        fh.write(text + "\n")
    print("\n" + text)
    print(f"\nSaved: {log_path}\n       {sum_path}")


if __name__ == "__main__":
    main()
