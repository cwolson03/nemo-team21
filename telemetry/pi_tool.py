#!/usr/bin/env python3
"""
Laptop side of the Pi: copy the cart programs to it, and bring its logs back.

    python pi_tool.py send pi@100.x.y.z     copy the programs to ~/nemo on the Pi
    python pi_tool.py fetch                 bring the Pi's run folders into logs\\ and run the report

Give the Pi as user@address the first time. It is remembered in pi_target.txt,
so later commands need no address. Each command asks for the Pi's password once
(scp does the copying). Nothing on the Pi is deleted.

What "send" copies: the hub and the files it imports, the GPS check, the report
tool, pi_check.py, the motor menu and the two Pi scripts (setup_pi.sh, cart.sh).
Logs, the map page and old versions stay on the laptop. Line endings of the
scripts are set to Linux ones on the way, so a file saved on Windows still runs.
nemo_config.json is not copied: the Pi keeps its own (charger key, controller ports).
"""

import argparse
import os
import shutil
import subprocess
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
REMOTE = "nemo"
TARGET_FILE = os.path.join(HERE, "pi_target.txt")
FILES = ["nemo_hub.py", "nemo_gnss.py", "nemo_link.py", "nemo_console.py", "nemo_power.py", "nemo_motors.py",
         "nemo_report.py", "gps_check.py", "pi_check.py", "nemo_config.example.json",
         "motor_menu.sh", "setup_pi.sh", "cart.sh"]


def target_from(text):
    if text:
        if "@" not in text:
            sys.exit(f'Give the Pi as user@address, for example pi@100.64.1.2. Got "{text}".')
        with open(TARGET_FILE, "w", encoding="utf-8") as fh:
            fh.write(text.strip() + "\n")
        return text.strip()
    try:
        with open(TARGET_FILE, encoding="utf-8") as fh:
            return fh.read().strip()
    except OSError:
        sys.exit("Which Pi? Give it once as user@address:  python pi_tool.py send pi@100.x.y.z")


def need(program):
    if not shutil.which(program):
        sys.exit(f"{program} was not found. On Windows: Settings, System, Optional features, add OpenSSH Client.")


def tailscale_address():
    try:
        out = subprocess.run(["tailscale", "ip", "-4"], capture_output=True, text=True, timeout=5).stdout.split()
        return out[0] if out else ""
    except (OSError, subprocess.SubprocessError):
        return ""


def send(target):
    need("scp")
    missing = [name for name in FILES if not os.path.isfile(os.path.join(HERE, name))]
    if missing:
        sys.exit("Missing from this folder: " + ", ".join(missing))
    staging = tempfile.mkdtemp(prefix="nemo_send_")
    try:
        bundle = os.path.join(staging, REMOTE)
        os.makedirs(bundle)
        for name in FILES:
            with open(os.path.join(HERE, name), "rb") as fh:
                data = fh.read()
            with open(os.path.join(bundle, name), "wb") as fh:
                fh.write(data.replace(b"\r\n", b"\n"))       # Windows line endings break bash scripts
        print(f"Copying {len(FILES)} files to {target}:{REMOTE}/ ...")
        code = subprocess.call(["scp", "-r", REMOTE, f"{target}:"], cwd=staging)
    finally:
        shutil.rmtree(staging, ignore_errors=True)
    if code != 0:
        sys.exit(f"\nThe copy failed (scp exit code {code}). Check that  ssh {target}  logs in from this laptop.")
    home = tailscale_address() or "100.x.y.z"
    print("\nCopied. Next, in this order:")
    print("  This laptop, window 1:   python home_base.py        then open http://localhost:8080")
    print(f"  This laptop, window 2:   ssh {target}")
    print(f"  On the Pi:               cd {REMOTE}")
    print(f"                           bash setup_pi.sh --home {home}     (first time on this Pi; safe to repeat)")
    print("                           bash cart.sh check")
    print("                           bash cart.sh start NAME")
    if home.startswith("100.x"):
        print("\n  Replace 100.x.y.z with this laptop's Tailscale address:  tailscale ip -4")
    else:
        print(f"\n  {home} is this laptop's Tailscale address right now.")


def run_folders():
    folder = os.path.join(HERE, "logs")
    try:
        return {name for name in os.listdir(folder)
                if name.startswith("run_") and os.path.isdir(os.path.join(folder, name))}
    except OSError:
        return set()


def fetch(target, report):
    need("scp")
    os.makedirs(os.path.join(HERE, "logs"), exist_ok=True)
    before = run_folders()
    print(f"Bringing {target}:{REMOTE}/logs/ into logs ...")
    code = subprocess.call(["scp", "-r", f"{target}:{REMOTE}/logs/*", "logs"], cwd=HERE)
    if code != 0:
        sys.exit(f"\nThe copy failed (scp exit code {code}). Has the hub written a run yet?  ssh {target} ls {REMOTE}/logs")
    new = sorted(run_folders() - before)
    hub_runs = [name for name in new if os.path.isfile(os.path.join(HERE, "logs", name, "tx.jsonl"))]
    if not new:
        print("\nNo new run folders. Everything on the Pi was already here (files were refreshed).")
        return
    print("\nNew run folders: " + ", ".join(new))
    if not report:
        return
    for name in hub_runs:
        print(f"\n{'=' * 68}\nReport for {name}\n{'=' * 68}")
        subprocess.call([sys.executable, os.path.join(HERE, "nemo_report.py"), os.path.join("logs", name)], cwd=HERE)


def main():
    ap = argparse.ArgumentParser(description="Copy programs to the Pi and bring its logs back", epilog=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("action", choices=["send", "fetch"])
    ap.add_argument("pi", nargs="?", default="", help="user@address of the Pi (remembered after the first time)")
    ap.add_argument("--no-report", action="store_true", help="fetch only, do not run nemo_report.py")
    args = ap.parse_args()
    target = target_from(args.pi)
    if args.action == "send":
        send(target)
    else:
        fetch(target, not args.no_report)


if __name__ == "__main__":
    main()
