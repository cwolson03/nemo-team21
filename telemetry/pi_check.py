#!/usr/bin/env python3
"""
Go or no-go check for the cart computer (the Raspberry Pi). Run it on the Pi
before a link run, and again after it. It changes nothing.

    python3 pi_check.py --host 100.x.y.z      home base's Tailscale address
    python3 pi_check.py                       computer, receiver and network only

It answers six questions:
    Is the Pi ready (Python, pyserial, clock, 5 V supply, disk)?
    Does the receiver talk at 230400 baud, if it is plugged in?
    Is the motor menu's PWM set up, and are the motor controllers on USB and stored?
    Can the Pi hear the charge controller (Bluetooth, library, key)?
    Does the internet leave through Starlink, and only through Starlink?
    Does home_base.py answer from the other end, and by which path?

Each line is PASS, FAIL or a note. Any FAIL makes the result NO-GO. The same
text is saved in logs/pi_check_<time>.txt as the record of the setup.
"""

import argparse
import glob
import ipaddress
import json
import os
import platform
import re
import shutil
import socket
import statistics
import subprocess
import sys
import time
from datetime import datetime, timezone

HERE = os.path.dirname(os.path.abspath(__file__))
BAUD = 230400
VESC_USB_ID = (0x0483, 0x5740)          # a motor controller's own USB port
# The PWM controller behind the header pins the motor menu drives, by board, and what pinctrl shows on
# GPIO12 (left) and GPIO19 (right) when they are on it: (controller, pins as (pin, function pattern, mode)).
HEADER_PWM = {
    "pi5": ("1f00098000.pwm", ((12, "PWM0_CHAN0", "a0"), (19, "PWM0_CHAN3", "a3"))),
    "bcm": ("20c000.pwm", ((12, "PWM0", "a0"), (19, "PWM1|PWM0_1", "a5"))),      # Pi 2, 3 and 4
}
PUBLIC = (("1.1.1.1", 443), ("8.8.8.8", 443))
DISH = ("192.168.100.1", 9200)
WIDTH = 68

lines = []
fails = 0


def say(text=""):
    print(text, flush=True)
    lines.append(text)


def result(level, text):
    """level is PASS, FAIL or note. Long text wraps under itself."""
    global fails
    if level == "FAIL":
        fails += 1
    tag = {"PASS": "PASS", "FAIL": "FAIL"}.get(level, "----")
    words, row, first = text.split(), "", True
    for word in words:
        if len(row) + len(word) + 1 > WIDTH - 9:
            say(f"   {tag if first else '    '}  {row}")
            row, first = word, False
        else:
            row = f"{row} {word}".strip()
    say(f"   {tag if first else '    '}  {row}")


def run(command, timeout=6.0):
    """Output of a command, or None if it is missing, fails or takes too long."""
    try:
        done = subprocess.run(command, capture_output=True, text=True, timeout=timeout)
    except (OSError, subprocess.SubprocessError):
        return None
    return done.stdout if done.returncode == 0 else None


def read_text(path):
    try:
        with open(path, encoding="utf-8", errors="replace") as fh:
            return fh.read().strip("\x00\n ")
    except OSError:
        return ""


def handshake_ms(address, timeout):
    start = time.perf_counter()
    with socket.create_connection(address, timeout=timeout):
        return (time.perf_counter() - start) * 1000.0


# ------------------------------------------------------------------ the computer

def check_computer():
    say(" COMPUTER")
    model = read_text("/proc/device-tree/model") or platform.machine()
    system = ""
    for row in read_text("/etc/os-release").splitlines():
        if row.startswith("PRETTY_NAME="):
            system = row.split("=", 1)[1].strip('"')
    version = platform.python_version()
    level = "PASS" if sys.version_info >= (3, 7) else "FAIL"
    result(level, f"{model}, {system or platform.system()}, Python {version}"
           + ("" if level == "PASS" else ". The hub needs Python 3.7 or newer"))

    try:
        import serial
        result("PASS", f"pyserial {serial.__version__} is installed")
    except ImportError:
        result("FAIL", "pyserial is missing: sudo apt install -y python3-serial")

    if shutil.which("tmux"):
        result("PASS", "tmux is installed")
    else:
        result("note", "tmux is missing: sudo apt install -y tmux. It keeps the hub running if the SSH window drops")

    synced = None
    clock = run(["timedatectl", "show"])
    if clock is None:
        result("note", "Could not read the clock state (timedatectl). Check the date by hand: date")
    else:
        values = dict(row.split("=", 1) for row in clock.splitlines() if "=" in row)
        synced = values.get("NTPSynchronized") == "yes"
        zone = values.get("Timezone", "unknown")
        if synced:
            result("PASS", f"Clock is set from the network. Time zone {zone}")
        else:
            result("FAIL", "Clock is not set from the network yet. Wait a minute with the internet up and run this again")
        if zone != "America/New_York":
            result("note", f"Time zone is {zone}, so log times will not match the laptop. "
                           "To match: sudo timedatectl set-timezone America/New_York")

    throttled = run(["vcgencmd", "get_throttled"], timeout=2.0)
    try:
        flags = int(throttled.strip().split("=")[1], 16)
    except (AttributeError, IndexError, ValueError):
        flags = None
    temperature = read_text("/sys/class/thermal/thermal_zone0/temp")
    heat = f", CPU {int(temperature) / 1000.0:.0f} C" if temperature.isdigit() else ""
    if flags is None:
        result("note", "5 V supply flag not available (vcgencmd). Normal on a computer that is not a Pi")
    elif flags & 0x1:
        result("FAIL", f"5 V supply is LOW right now, under 4.63 V{heat}. Use a 5 V 2.5 A supply and a short, thick cable")
    elif flags & 0x10000:
        result("note", f"5 V supply is OK now but dipped since boot{heat}. On the cart rail that counts against G6. "
                       "Reboot to clear the flag before a run that is judged on it")
    else:
        result("PASS", f"5 V supply OK since boot{heat}")
    reading = run(["vcgencmd", "pmic_read_adc", "EXT5V_V"], timeout=2.0) or ""
    match = re.search(r"EXT5V_V\s+volt\(\d+\)=([0-9.]+)V", reading)
    if match:
        volts = float(match.group(1))
        result("PASS" if 4.75 <= volts <= 5.25 else "FAIL",
               f"5 V input reads {volts:.2f} V on the Pi's own meter (pass band 4.75 to 5.25 V). "
               "The hub logs it every 2 s")
        limit = run(["vcgencmd", "get_config", "usb_max_current_enable"], timeout=2.0) or ""
        if limit.strip().endswith("=0"):
            result("note", "The Pi 5 did not detect a 5 A supply, so its USB ports share 600 mA. The receiver and "
                           "the controllers' data links should fit. If the receiver drops out, suspect this first")

    free = shutil.disk_usage(HERE).free / 1e9
    if free >= 1.0:
        result("PASS", f"Disk: {free:.1f} GB free")
    else:
        result("FAIL" if free < 0.2 else "note", f"Disk: only {free:.2f} GB free. A 60 min run writes about 30 MB")
    return synced


# ------------------------------------------------------------------ the receiver

def hub_running():
    out = run(["pgrep", "-f", "nemo_hub.py|gps_check.py"], timeout=2.0)
    return [p for p in (out or "").split() if p != str(os.getpid())]


def check_receiver(wanted):
    say(" RECEIVER")
    try:
        import serial
        from serial.tools import list_ports
    except ImportError:
        result("note", "Skipped: pyserial is missing")
        return
    if (run(["systemctl", "is-active", "ModemManager"], timeout=2.0) or "").strip() == "active":
        result("note", "ModemManager is running. It can probe a newly plugged serial port and garble the first "
                       "seconds. Stop it for the test: sudo systemctl stop ModemManager (it returns at the next boot)")
    if wanted:
        ports = [(wanted, wanted)]
    else:
        ports = [(p.device, f"{p.description}, {p.vid:04x}:{p.pid:04x}") for p in list_ports.comports()
                 if p.vid is not None and (p.vid, p.pid) != VESC_USB_ID]
    if not ports:
        result("note", "No USB serial device: the receiver is not plugged in. "
                       "That is right if the next plug-in is a timed start (G1)")
        return
    busy = hub_running()
    if busy:
        result("note", f"The hub or the GPS check is running (process {busy[0]}), so the port is left alone. "
                       f"Found: {', '.join(name for name, _ in ports)}")
        return
    if os.name == "posix":
        import grp
        try:
            if os.geteuid() != 0 and grp.getgrnam("dialout").gr_gid not in os.getgroups():
                result("note", "This user is not in the dialout group. If the port below is refused: "
                               "sudo usermod -aG dialout $USER, then log out and back in")
        except KeyError:
            pass
    for name, about in ports:
        try:
            port = serial.Serial(name, baudrate=BAUD, timeout=0.2)
        except PermissionError:
            result("FAIL", f"{name}: permission denied. sudo usermod -aG dialout $USER, then log out and back in")
            continue
        except (serial.SerialException, OSError) as exc:
            text = str(exc)
            if "ermission" in text:
                result("FAIL", f"{name}: permission denied. sudo usermod -aG dialout $USER, then log out and back in")
            else:
                result("FAIL", f"{name}: cannot open ({text[:60]})")
            continue
        seen, deadline = b"", time.time() + 2.5
        try:
            while time.time() < deadline:
                seen += port.read(4096)
        except (serial.SerialException, OSError):
            pass
        finally:
            port.close()
        kinds, gga = [], 0
        for row in seen.decode("ascii", "replace").splitlines():
            if row.startswith("$") and "*" in row and len(row) > 6:
                kind = row[3:6]
                gga += kind == "GGA"
                if kind not in kinds:
                    kinds.append(kind)
        if kinds:
            result("PASS", f"{name} ({about}) sends NMEA at {BAUD} baud: {' '.join(kinds)}, about {gga / 2.5:.0f} Hz")
            result("note", "The receiver is powered now. For a timed start (G1) it has to be unplugged 30 min first")
        else:
            result("FAIL", f"{name} ({about}) is not sending NMEA at {BAUD} baud. "
                           "Check the cable, then the receiver's USB output in UPrecise")


# ------------------------------------------------------------------ motors

def check_motors(config):
    say(" MOTORS")
    model = read_text("/proc/device-tree/model")
    board = "pi5" if "Raspberry Pi 5" in model else "bcm"
    controller, pins = HEADER_PWM[board]
    chips = [c for c in glob.glob("/sys/class/pwm/pwmchip*") if controller in os.path.realpath(c)]
    if not chips:
        if "Raspberry Pi" in model:
            result("FAIL", "The PWM controller the motor menu drives is not enabled, so the menu cannot start. "
                           "bash setup_pi.sh adds the line to config.txt, then reboot")
        else:
            result("note", f"{model or 'This computer'} is not a Raspberry Pi, so the motor menu cannot run here")
    else:
        name = os.path.basename(os.path.dirname(os.path.dirname(os.path.realpath(chips[0]))))
        result("PASS", f"The PWM controller the motor menu drives is enabled ({name})")
        for pin, want, mode in pins:
            state = (run(["pinctrl", "get", str(pin)], timeout=2.0) or "").strip()
            side = "left" if pin == 12 else "right"
            if re.search(want, state):
                result("PASS", f"GPIO{pin} is on its PWM function ({side} motor): {state.split('= ')[-1]}")
            else:
                result("note", f"GPIO{pin} is not on its PWM function yet ({state or 'pinctrl gave nothing'}). "
                               f"bash cart.sh start sets it (sudo pinctrl set {pin} {mode})")
        running = [name for name in os.listdir(chips[0]) if re.fullmatch(r"pwm\d+", name)]
        result("note", "The motor menu is running now (its outputs are exported)" if running
               else "The motor menu is not running")
        if board == "bcm":
            settings = read_text("/boot/firmware/config.txt") or read_text("/boot/config.txt")
            if re.search(r"^dtparam=audio=on", settings, re.MULTILINE):
                result("note", "Analog audio is on in config.txt and uses the same PWM hardware as the motors. "
                               "bash setup_pi.sh turns it off (then reboot)")
    try:
        from serial.tools import list_ports
    except ImportError:
        result("note", "Motor controllers not checked: pyserial is missing")
        return
    by_id = {os.path.realpath(link): link for link in glob.glob("/dev/serial/by-id/*")}
    found = [by_id.get(os.path.realpath(p.device), p.device) for p in list_ports.comports()
             if (p.vid, p.pid) == VESC_USB_ID]
    if not found:
        result("note", "No motor controller on USB. The record then holds the commanded current only, "
                       "not measured values. Plug the USB cable into each controller and close VESC Tool")
    else:
        result("PASS", f"{len(found)} motor controller(s) on USB")
    for side in ("left", "right"):
        port = config.get(f"vesc_{side}", "")
        if not port:
            if found:
                result("note", f"No {side} controller port stored: python3 nemo_motors.py --find-vesc")
            continue
        if os.path.exists(port):
            result("PASS", f"{side.capitalize()} controller port stored and present: {os.path.basename(port)[-48:]}")
        else:
            result("FAIL", f"The stored {side} controller port is not there ({port[-48:]}). Cable out, or a "
                           "different controller: python3 nemo_motors.py --find-vesc")


# ------------------------------------------------------------------ charger

def check_charger(config):
    say(" CHARGER (Bluetooth)")
    if not glob.glob("/sys/class/bluetooth/hci*"):
        result("FAIL", "No Bluetooth adapter found. The charger readout needs it")
        return
    blocked = run(["rfkill", "list", "bluetooth"], timeout=2.0) or ""
    if "Soft blocked: yes" in blocked or "Hard blocked: yes" in blocked:
        result("FAIL", "Bluetooth is blocked: sudo rfkill unblock bluetooth")
    else:
        result("PASS", "Bluetooth adapter present and not blocked")
    venv = os.path.expanduser("~/nemo-env/bin/python")
    try:
        import victron_ble  # noqa: F401
        result("PASS", "victron_ble is installed in this Python")
    except ImportError:
        if os.path.exists(venv) and run([venv, "-c", "import victron_ble"], timeout=20.0) is not None:
            result("PASS", "victron_ble is installed in ~/nemo-env. Start the hub with ~/nemo-env/bin/python "
                           "(bash cart.sh start does)")
        else:
            result("FAIL", "victron_ble is not installed. bash setup_pi.sh installs it in ~/nemo-env")
    key = re.sub(r"[^0-9a-fA-F]", "", str(config.get("victron_key", "")))
    if len(key) == 32:
        result("PASS", f"Charger key stored (ends ...{key[-4:].lower()})")
    else:
        result("FAIL", "No charger key stored, so the record has no power status and ER17 cannot pass. "
                       "~/nemo-env/bin/python nemo_power.py --save KEY (32 characters from VictronConnect)")


# ------------------------------------------------------------------ the network

def wifi_off(name):
    """The command that turns Wi-Fi off. The nmcli form ends at the next reboot, so the Pi cannot be locked out."""
    if shutil.which("nmcli"):
        return f"sudo nmcli device disconnect {name} (Wi-Fi comes back at the next reboot)"
    return "sudo rfkill block wifi (it stays off, even after a reboot, until sudo rfkill unblock wifi)"


def check_network():
    say(" NETWORK")
    rtt = None
    for address in PUBLIC:
        try:
            rtt = handshake_ms(address, 3.0)
            break
        except OSError:
            continue
    if rtt is None:
        result("FAIL", "No internet. Check the Ethernet cable and that Starlink is online")
    else:
        result("PASS", f"Internet reachable, {rtt:.0f} ms")
    try:
        handshake_ms(DISH, 1.5)
        result("PASS", f"Starlink dish answers at {DISH[0]}: this network is Starlink")
    except OSError:
        result("FAIL", f"No Starlink dish at {DISH[0]}: this network is not Starlink. "
                       "Plug the Pi's Ethernet into the Starlink router")

    route = run(["ip", "-4", "route", "get", "1.1.1.1"], timeout=2.0) or ""
    words = route.split()
    device = words[words.index("dev") + 1] if "dev" in words else ""
    source = words[words.index("src") + 1] if "src" in words else ""
    if not device:
        result("note", "Could not read which interface carries the internet (ip route)")
    elif device.startswith("wl"):
        result("FAIL", f"Internet leaves by Wi-Fi ({device}, {source}), not Ethernet. Turn Wi-Fi off: {wifi_off(device)}")
    else:
        result("PASS", f"Internet leaves by {device} ({source})")

    wifi = []
    for row in (run(["ip", "-4", "-o", "addr", "show"], timeout=2.0) or "").splitlines():
        parts = row.split()
        if len(parts) > 3 and parts[1].startswith("wl") and parts[2] == "inet":
            wifi.append(f"{parts[1]} {parts[3].split('/')[0]}")
    if wifi:
        result("FAIL", f"Wi-Fi is connected as well ({', '.join(wifi)}). Tailscale could use it and skip Starlink. "
                       f"Turn it off: {wifi_off(wifi[0].split()[0])}. The SSH window can freeze for up to 30 s "
                       "while Tailscale moves to the Ethernet")
    elif device:
        result("PASS", "Wi-Fi is not connected")


# ------------------------------------------------------------------ home base

def tailscale_peer(status, host):
    for peer in (status.get("Peer") or {}).values():
        names = {str(peer.get("HostName", "")).lower(), str(peer.get("DNSName", "")).lower().rstrip("."),
                 str(peer.get("DNSName", "")).lower().split(".")[0]}
        if host in (peer.get("TailscaleIPs") or []) or host.lower() in names:
            return peer
    return None


def check_tailscale(host):
    """Returns True when Tailscale itself can reach home base."""
    raw = run(["tailscale", "status", "--json"])
    if raw is None:
        result("FAIL", "Tailscale is not answering. Is it installed and up? sudo tailscale up")
        return False
    try:
        status = json.loads(raw)
    except ValueError:
        result("note", "Could not read the Tailscale status")
        return False
    me = status.get("Self") or {}
    tailnet = (status.get("CurrentTailnet") or {}).get("Name", "")
    if status.get("BackendState") != "Running":
        result("FAIL", f"Tailscale is {status.get('BackendState', 'not running')}: sudo tailscale up")
        return False
    address = next(iter(me.get("TailscaleIPs") or []), "?")
    result("PASS", f"Tailscale is up. This Pi is {address} ({me.get('HostName', '?')})"
           + (f" on {tailnet}" if tailnet else ""))

    peer = tailscale_peer(status, host)
    if peer is None:
        result("FAIL", f"{host} is not on this Pi's Tailscale account. Sign the laptop in to the same account: "
                       "Tailscale icon in the Windows tray, the account name, Add another account")
        return False
    name = peer.get("HostName", host)
    if peer.get("ShareeNode"):
        result("FAIL", f"{name} only sees this Pi as a shared machine. A shared machine cannot start a connection "
                       "and the hub starts every one. Sign the laptop in to this Pi's account instead")
        return False
    if not peer.get("Online"):
        result("FAIL", f"{name} is on this account but offline. Start Tailscale on the laptop and pick this account")
        return False
    result("PASS", f"Home base is {name}, on this account and online")

    out = None
    try:
        done = subprocess.run(["tailscale", "ping", "--c", "4", "--timeout", "3s", host],
                              capture_output=True, text=True, timeout=20.0)
        out = done.stdout + done.stderr
    except (OSError, subprocess.SubprocessError):
        pass
    pongs = [row for row in (out or "").splitlines() if row.startswith("pong from")]
    if not pongs:
        result("FAIL", f"Tailscale cannot reach {name}: {(out or 'no answer').strip().splitlines()[-1][:70]}")
        return False
    last = pongs[-1]
    via = last.split(" via ", 1)[1].split(" in ")[0] if " via " in last else ""
    took = last.rsplit(" in ", 1)[1] if " in " in last else ""
    if via.startswith("DERP"):
        result("PASS", f"Path to home base: Tailscale relay {via}, {took}. Not the local network")
    else:
        try:
            far = ipaddress.ip_address(via.rsplit(":", 1)[0].strip("[]"))
            local = far.is_private or far.is_link_local
        except ValueError:
            far, local = via, False
        if local:
            result("FAIL", f"Path to home base is the local network ({far}): the Pi and the laptop are on the same "
                           "network, so the run would not cross the satellite. The Pi has to be on Starlink Ethernet "
                           "with its Wi-Fi off, and the laptop on any network except the Starlink Wi-Fi")
        else:
            result("PASS", f"Path to home base: direct to {far}, {took}. Not the local network")
    return True


def check_home_base(host, port, tailscale_ok, synced):
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.settimeout(0.2)
    sent, trips, offsets, clockless = {}, [], [], False
    try:
        for number in range(5):
            message = {"v": 1, "type": "ping", "t": None, "seq": number, "src": "check", "id": number}
            sent[number] = (time.perf_counter(), time.time())
            try:
                sock.sendto(json.dumps(message, separators=(",", ":")).encode("utf-8"), (host, port))
            except OSError:
                pass
            deadline = time.time() + (2.5 if number == 4 else 0.3)
            while time.time() < deadline:
                try:
                    raw, _ = sock.recvfrom(4096)
                except socket.timeout:
                    continue
                except OSError:
                    break
                arrived = time.perf_counter()
                try:
                    reply = json.loads(raw.decode("utf-8"))
                except (ValueError, UnicodeDecodeError):
                    continue
                if reply.get("type") != "pong" or reply.get("id") not in sent:
                    continue
                started, wall = sent.pop(reply["id"])
                trip = arrived - started
                trips.append(trip * 1000.0)
                try:
                    theirs = datetime.strptime(reply["t"], "%Y-%m-%dT%H:%M:%S.%fZ").replace(tzinfo=timezone.utc)
                    offsets.append(theirs.timestamp() - (wall + trip / 2.0))
                except (KeyError, TypeError, ValueError):
                    clockless = True
    finally:
        sock.close()

    if not trips:
        if tailscale_ok:
            why = ("Tailscale reaches the laptop, so either home_base.py is not running there or Windows Firewall "
                   "is blocking Python. Allow Python on private and public networks")
        else:
            why = "Fix the Tailscale lines above first"
        result("FAIL", f"No answer from home_base.py at {host}:{port}. {why}")
        return
    result("PASS", f"home_base.py answers: {len(trips)} of 5, round trip {statistics.median(trips):.0f} ms")
    if clockless or not offsets:
        result("note", "The laptop's home_base.py is an older copy with no clock in its reply. "
                       "Sync the laptop clock by hand: Settings, Time and language, Date and time, Sync now")
    elif synced is False:
        result("note", "Home-base clock not compared: this Pi's own clock is not set from the network yet")
    else:
        offset = statistics.median(offsets)
        side = "ahead of" if offset > 0 else "behind"
        ours = "network time" if synced else "this computer's clock"
        if abs(offset) <= 0.5:
            result("PASS", f"Home-base clock is within {abs(offset):.1f} s of {ours}")
        else:
            result("FAIL" if abs(offset) > 1.5 else "note",
                   f"Home-base clock is {abs(offset):.1f} s {side} {ours}, so the telemetry delay would read "
                   f"{abs(offset):.1f} s {'high' if offset > 0 else 'low'}. Sync it: Settings, Time and language, "
                   "Date and time, Sync now")


# ------------------------------------------------------------------ main

def main():
    config = {}
    try:
        with open(os.path.join(HERE, "nemo_config.json"), encoding="utf-8") as fh:
            config = json.load(fh)
    except (OSError, ValueError):
        pass
    saved = config.get("home_base", "")
    ap = argparse.ArgumentParser(description="Go or no-go check for the cart computer", epilog=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--host", default=saved if saved and "x" not in saved else "",
                    help="home base's Tailscale address")
    ap.add_argument("--udp-port", type=int, default=config.get("udp_port", 5005))
    ap.add_argument("--port", default="", help="receiver serial port, when it is not found by itself")
    ap.add_argument("--name", default="final", help="run name shown in the start command at the end")
    args = ap.parse_args()

    bar = "=" * WIDTH
    stamp = datetime.now()
    say(f" N.E.M.O. PI CHECK{stamp.strftime('%a %Y-%m-%d %H:%M:%S'):>{WIDTH - 18}}")
    say(bar)
    synced = check_computer()
    check_receiver(args.port)
    check_motors(config)
    check_charger(config)
    check_network()
    if args.host:
        say(f" HOME BASE  {args.host}")
        reachable = check_tailscale(args.host)
        check_home_base(args.host, args.udp_port, reachable, synced)
    else:
        say(" HOME BASE")
        result("note", "Not checked. Give the laptop's Tailscale address: python3 pi_check.py --host 100.x.y.z")
    say(bar)
    if fails:
        say(f" NO-GO: {fails} line{'s' if fails != 1 else ''} marked FAIL. Fix {'them' if fails != 1 else 'it'}"
            " and run this again.")
    elif not args.host:
        say(" Computer and network are ready. Run it again with --host before the link run.")
    else:
        say(" GO. Start the hub and the motor menu, then plug the receiver in:")
        say(f"     bash cart.sh start {args.name}")

    folder = os.path.join(HERE, "logs")
    try:
        os.makedirs(folder, exist_ok=True)
        path = os.path.join(folder, f"pi_check_{stamp.strftime('%Y%m%d_%H%M%S')}.txt")
        with open(path, "w", encoding="utf-8") as fh:
            fh.write("\n".join(lines) + "\n")
        print(f" Saved: {path}")
    except OSError:
        pass
    sys.exit(1 if fails else 0)


if __name__ == "__main__":
    main()
