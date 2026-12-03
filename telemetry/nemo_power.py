"""
Power status over Bluetooth.

Charge controller: a Victron SmartSolar broadcasts solar power, battery
voltage, charge current and charge stage once "Instant readout via Bluetooth"
is turned on in VictronConnect (gear icon, three-dot menu, Product info).
Listening needs the encryption key shown on that page. Nothing is ever
written to the charger. Close VictronConnect afterwards: the charger may stop
broadcasting while an app is connected to it.

Batteries: optional, and not yet proven on the Epoch C48100A. A battery
accepts one Bluetooth connection at a time, so the phone app cannot connect
to a battery while this program is reading it.

    pip install victron_ble        charge controller
    pip install aiobmsble          batteries (optional)

    python nemo_power.py --scan                 list the chargers and batteries in range
    python nemo_power.py --save KEY             store the charger key in nemo_config.json, then test it
    python nemo_power.py --save MAC@KEY         the same, tied to one charger
    python nemo_power.py                        print live readings with the stored key
    python nemo_power.py --battery auto         also read every supported battery in range
"""

import argparse
import asyncio
import json
import os
import re
import sys
import threading
import time

HERE = os.path.dirname(os.path.abspath(__file__))
CONFIG = os.path.join(HERE, "nemo_config.json")
VICTRON_ID = 0x02E1     # Bluetooth company identifier in the charger's broadcast
STALE_S = 45.0          # charger readings older than this are shown as missing
BATTERY_TIMEOUT_S = 25.0


def clean_key(text):
    """The 32 hex characters of a Victron encryption key, or None."""
    text = (text or "").strip()
    if not re.fullmatch(r"[0-9a-fA-F\s:\-]+", text):
        return None
    key = re.sub(r"[^0-9a-fA-F]", "", text)
    return key.lower() if len(key) == 32 else None


def clean_address(text):
    """aa:bb:cc:dd:ee:ff, or None for a blank or the placeholder from the example file."""
    text = (text or "").strip()
    if not re.fullmatch(r"[0-9a-fA-F\s:\-]+", text):
        return None
    digits = re.sub(r"[^0-9a-fA-F]", "", text).lower()
    if len(digits) != 12 or digits == "aabbccddeeff":
        return None
    return ":".join(digits[i:i + 2] for i in range(0, 12, 2))


def decode_charger(data, key):
    """One Victron broadcast to a dict of readings. Raises on a wrong key."""
    from victron_ble.devices import detect_device_type
    device = detect_device_type(data)
    if device is None:
        raise ValueError("not a recognised Victron device")
    parsed = device(key).parse(data)
    if not hasattr(parsed, "get_solar_power"):
        raise ValueError(f"{parsed.get_model_name()} is not a solar charger")
    state = parsed.get_charge_state()
    error = parsed.get_charger_error()
    return {
        "model": parsed.get_model_name(),
        "solar_w": parsed.get_solar_power(),
        "v_bus": parsed.get_battery_voltage(),
        "charge_a": parsed.get_battery_charging_current(),
        "charge_state": state.name.lower() if state is not None else None,
        "yield_wh": parsed.get_yield_today(),
        "error": None if error is None or error.value == 0 else error.name.lower(),
    }


class PowerMonitor(threading.Thread):
    def __init__(self, victron_address=None, victron_key=None, battery=None, battery_period=60.0):
        super().__init__(daemon=True)
        self.victron_address = clean_address(victron_address)
        self.victron_key = clean_key(victron_key)
        self.key_problem = bool(victron_key) and self.victron_key is None
        self.wanted = {name.strip().lower() for name in (battery or "").split(",") if name.strip()}
        self.battery_period = battery_period
        self.stopping = False
        self.status = "starting"
        self.battery_status = ""
        self.charger_readings = 0
        self.charger_seen = {}      # address -> True when its instant readout is on
        self._charger = None
        self._batteries = {}        # address -> latest reading
        self._seen = {}

    def run(self):
        try:
            asyncio.run(self._main())
        except ImportError as exc:
            self.status = f"{exc.name} is not installed in this Python. Start with ~/nemo-env/bin/python"
        except Exception as exc:
            self.status = f"Bluetooth unavailable ({type(exc).__name__}: {exc})"

    async def _main(self):
        from bleak import BleakScanner
        scanner = BleakScanner(detection_callback=self._heard)
        await scanner.start()
        if self.key_problem:
            self.status = "the charger key is not 32 hex characters"
        elif not self.victron_key:
            self.status = "no charger key set"
        else:
            self.status = "listening, no Victron broadcast heard yet"
        next_battery = time.time() + 8.0
        try:
            while not self.stopping:
                await asyncio.sleep(0.5)
                if self.wanted and time.time() >= next_battery:
                    await scanner.stop()
                    try:
                        await self._read_batteries()
                    finally:
                        await scanner.start()
                    next_battery = time.time() + self.battery_period
        finally:
            await scanner.stop()

    def _heard(self, device, advertisement):
        self._seen[device.address] = (device, advertisement)
        data = advertisement.manufacturer_data.get(VICTRON_ID)
        if not data:
            return
        address = device.address.lower()
        readout = data.startswith(b"\x10")
        self.charger_seen[address] = readout
        if not self.victron_key:
            return
        if self.victron_address and address != self.victron_address:
            if self._charger is None:
                self.status = f"a Victron device is in range ({address}), but not the address that was set"
            return
        if not readout:
            if self._charger is None:
                self.status = "charger heard, but instant readout is off in VictronConnect"
            return
        try:
            reading = decode_charger(data, self.victron_key)
        except Exception as exc:
            if self._charger is None or time.time() - self._charger["t"] > STALE_S:
                mismatch = "mismatch" in str(exc).lower() or "Mismatch" in type(exc).__name__
                self.status = "charger heard, but the key does not match" if mismatch else f"charger: {exc}"
            return
        reading["t"] = time.time()
        reading["address"] = address
        self._charger = reading
        self.charger_readings += 1
        self.status = "charger reporting"

    def _wanted(self, device):
        return ("auto" in self.wanted or device.address.lower() in self.wanted
                or (device.name or "").strip().lower() in self.wanted)

    async def _read_batteries(self):
        try:
            from aiobmsble.utils import bms_identify
        except ImportError:
            self.battery_status = "aiobmsble is not installed"
            return
        notes = []
        for address, (device, advertisement) in list(self._seen.items()):
            if self.stopping:
                return
            if not self._wanted(device):
                continue
            bms_class = await bms_identify(advertisement, address)
            if bms_class is None:
                if "auto" not in self.wanted:
                    notes.append(f"{device.name or address}: not a supported battery")
                continue
            try:
                sample = await asyncio.wait_for(self._read_one(bms_class, device), timeout=BATTERY_TIMEOUT_S)
            except Exception as exc:
                notes.append(f"{device.name or address}: {type(exc).__name__}")
                continue
            self._batteries[address] = {
                "name": device.name or address,
                "soc_pct": sample.get("battery_level"),
                "volts": sample.get("voltage"),
                "amps": sample.get("current"),          # the library's convention: positive while charging
                "temp_c": sample.get("temperature"),
                "t": time.time(),
            }
        fresh = self._fresh_batteries(time.time())
        if fresh:
            notes.insert(0, f"{len(fresh)} reporting")
        self.battery_status = ", ".join(notes) if notes else "no supported battery in range (is the phone app connected to it?)"

    @staticmethod
    async def _read_one(bms_class, device):
        async with bms_class(ble_device=device) as bms:
            return await bms.async_update()

    def _fresh_batteries(self, now):
        limit = 2.5 * self.battery_period + BATTERY_TIMEOUT_S
        return [b for _, b in sorted(self._batteries.items()) if now - b["t"] <= limit]

    def snapshot(self):
        """Readings for the telemetry record, or None when nothing fresh has been heard."""
        now = time.time()
        charger = self._charger if self._charger and now - self._charger["t"] <= STALE_S else None
        batteries = self._fresh_batteries(now)
        if not charger and not batteries:
            return None
        out = {"v_bus": None, "i_bus_a": None, "soc_pct": None, "solar_w": None,
               "charge_a": None, "charge_state": None, "yield_wh": None}
        if charger:
            for key in ("v_bus", "solar_w", "charge_a", "charge_state", "yield_wh"):
                out[key] = charger[key]
        if batteries:
            levels = [b["soc_pct"] for b in batteries if b["soc_pct"] is not None]
            amps = [b["amps"] for b in batteries if b["amps"] is not None]
            volts = [b["volts"] for b in batteries if b["volts"] is not None]
            if levels:
                out["soc_pct"] = round(sum(levels) / len(levels), 1)
                out["soc_src"] = "bms"
            if amps:
                out["i_bus_a"] = round(-sum(amps), 2)   # telemetry convention: positive is discharge
            if out["v_bus"] is None and volts:
                out["v_bus"] = round(sum(volts) / len(volts), 2)
            out["bat"] = [{"n": b["name"][-10:], "soc": b["soc_pct"], "v": b["volts"],
                           "a": None if b["amps"] is None else round(-b["amps"], 2)} for b in batteries[:4]]
        return out


# ---------------------------------------------------------------- settings file

def load_config():
    try:
        with open(CONFIG, encoding="utf-8") as fh:
            return json.load(fh)
    except FileNotFoundError:
        return {}
    except ValueError as exc:
        sys.exit(f"{CONFIG} is not valid JSON: {exc}")


def save_key(text):
    """Store MAC@KEY (or just KEY) in nemo_config.json and return (address, key)."""
    left, at, right = text.strip().partition("@")
    address_text, key_text = (left, right) if at else ("", left)
    key = clean_key(key_text)
    if key is None:
        sys.exit("The encryption key has to be 32 hex characters (0-9, a-f), as VictronConnect shows it. "
                 f"Got {len(re.sub(r'[^0-9a-fA-F]', '', key_text))}.")
    address = clean_address(address_text)
    if address_text.strip() and address is None:
        sys.exit(f'"{address_text}" is not a Bluetooth address like AA:BB:CC:DD:EE:FF. Leave it out to accept any charger.')
    config = load_config()
    config["victron_key"] = key
    if address:
        config["victron_address"] = address.upper()
    else:
        config.pop("victron_address", None)
    with open(CONFIG, "w", encoding="utf-8") as fh:
        json.dump(config, fh, indent=2)
        fh.write("\n")
    print(f"Saved to {CONFIG}: key ending ...{key[-4:]}" + (f", charger {address.upper()}" if address else ", any charger in range"))
    return address, key


def reading_line(reading):
    if not reading:
        return "no reading"
    parts = []
    if reading.get("solar_w") is not None:
        parts.append(f"solar {reading['solar_w']:.0f} W")
    if reading.get("v_bus") is not None:
        parts.append(f"bus {reading['v_bus']:.2f} V")
    if reading.get("charge_a") is not None:
        parts.append(f"charging {reading['charge_a']:.1f} A")
    if reading.get("charge_state"):
        parts.append(reading["charge_state"])
    if reading.get("yield_wh") is not None:
        parts.append(f"{reading['yield_wh']:.0f} Wh today")
    if reading.get("soc_pct") is not None:
        parts.append(f"battery {reading['soc_pct']:.0f}%")
    if reading.get("i_bus_a") is not None:
        amps = reading["i_bus_a"]
        parts.append(f"battery {abs(amps):.1f} A {'out' if amps > 0 else 'in'}")
    for b in reading.get("bat") or []:
        parts.append(f"[{b['n']}: {b['soc']}%  {b['v']} V  {b['a']} A]")
    return "   ".join(parts)


def check(address, key, battery, seconds):
    """Listen until the charger decodes or the time runs out. True when it did."""
    try:
        import victron_ble  # noqa: F401
    except ImportError:
        print("victron_ble is not installed in this Python. On the Pi:\n"
              "    python3 -m venv --system-site-packages ~/nemo-env\n"
              "    ~/nemo-env/bin/pip install victron_ble\n"
              "then run this with ~/nemo-env/bin/python instead of python3.")
        return False
    monitor = PowerMonitor(address, key, battery=battery, battery_period=20.0)
    monitor.start()
    print(f"Listening for up to {seconds:.0f} s ...")
    deadline = time.time() + seconds
    last = ""
    while time.time() < deadline:
        time.sleep(1.0)
        if monitor.status != last:
            last = monitor.status
            print(f"  {last}")
        if monitor.charger_readings and not (battery and not monitor.battery_status):
            break
        if monitor.status.startswith("Bluetooth unavailable") or "not installed" in monitor.status:
            break
    reading = monitor.snapshot()
    monitor.stopping = True
    if monitor.charger_readings:
        print(f"\nCHARGER OK   {reading_line(reading)}")
        if battery:
            print(f"Batteries: {monitor.battery_status or 'not read yet'}")
        print("The hub will pick this up by itself the next time it starts.")
        return True
    print("\nNO CHARGER READING.")
    if "not installed" in monitor.status:
        print("  " + monitor.status)
    elif monitor.status.startswith("Bluetooth unavailable"):
        print("  This computer's Bluetooth is not usable: " + monitor.status)
        print("  On the Pi: rfkill list bluetooth   (sudo rfkill unblock bluetooth)   bluetoothctl power on")
    elif not monitor.charger_seen:
        print("  No Victron device was heard at all. Move closer, close VictronConnect on every phone,")
        print("  and check that Instant readout via Bluetooth is on (gear icon, three dots, Product info).")
    elif "key does not match" in monitor.status:
        print("  The charger was heard, but the key is not its key. Copy it again from Product info, Show.")
    else:
        print("  " + monitor.status)
        for seen, readout in sorted(monitor.charger_seen.items()):
            print(f"  heard {seen.upper()}: instant readout {'on' if readout else 'OFF'}")
    return False


async def scan(seconds):
    from bleak import BleakScanner
    found = {}

    def heard(device, advertisement):
        found[device.address] = (device, advertisement)

    scanner = BleakScanner(detection_callback=heard)
    await scanner.start()
    await asyncio.sleep(seconds)
    await scanner.stop()

    print(f"{len(found)} Bluetooth devices heard in {seconds:.0f} s\n")
    chargers = 0
    for address, (device, advertisement) in sorted(found.items()):
        data = advertisement.manufacturer_data.get(VICTRON_ID)
        if data and data.startswith(b"\x10"):
            chargers += 1
            print(f"Victron  {address}  {device.name}  (instant readout is on)")
        elif data:
            print(f"Victron  {address}  {device.name}  (instant readout is OFF: turn it on in VictronConnect)")
    if not chargers:
        print("No Victron instant-readout broadcast heard. Close VictronConnect on every phone and scan again.")
    try:
        from aiobmsble.utils import bms_identify
    except ImportError:
        print("\naiobmsble is not installed: battery check skipped.")
        bms_identify = None
    batteries = 0
    if bms_identify:
        print()
        for address, (device, advertisement) in sorted(found.items()):
            bms_class = await bms_identify(advertisement, address)
            if bms_class is not None:
                batteries += 1
                info = getattr(bms_class, "INFO", {})
                print(f"Battery  {address}  {device.name}  matches {info.get('manufacturer', '?')} {info.get('model', '')}")
        if not batteries:
            print("No supported battery BMS heard. If the Epoch app is connected, close it and scan again.")
    named = sorted({(device.name or "").strip() for device, _ in found.values()} - {""})
    if named:
        print("\nEvery named device heard (a battery shows up here even when it is not supported):")
        print("  " + ",  ".join(named[:40]))


def main():
    ap = argparse.ArgumentParser(description="Bluetooth power readings for the N.E.M.O. hub", epilog=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--scan", action="store_true", help="list Victron chargers and supported batteries in range")
    ap.add_argument("--save", metavar="[MAC@]KEY", help="store the charger key (and address) in nemo_config.json, then test it")
    ap.add_argument("--victron", metavar="[MAC@]KEY", help="charger key for this run only, nothing stored")
    ap.add_argument("--battery", metavar="NAME", help="auto, or battery Bluetooth names or addresses separated by commas")
    ap.add_argument("--seconds", type=float, default=0.0, help="how long to scan or to wait for the charger")
    args = ap.parse_args()

    if args.save:
        address, key = save_key(args.save)
        sys.exit(0 if check(address, key, args.battery, args.seconds or 40.0) else 1)

    config = load_config()
    address, key = config.get("victron_address"), config.get("victron_key")
    if args.victron:
        left, at, right = args.victron.partition("@")
        address, key = (left, right) if at else (None, left)
    battery = args.battery or config.get("battery")
    if args.scan or not (clean_key(key) or battery):
        if not args.scan:
            print("No charger key stored yet (python nemo_power.py --save KEY). Scanning instead.\n")
        asyncio.run(scan(args.seconds or 12.0))
        return

    monitor = PowerMonitor(address, key, battery=battery, battery_period=20.0)
    monitor.start()
    print("Live readings every 2 s. Ctrl+C stops.")
    try:
        while True:
            time.sleep(2.0)
            print(time.strftime("%H:%M:%S"), f"[{monitor.status}]",
                  f"[batteries: {monitor.battery_status}]" if battery else "", reading_line(monitor.snapshot()))
    except KeyboardInterrupt:
        monitor.stopping = True


if __name__ == "__main__":
    main()
