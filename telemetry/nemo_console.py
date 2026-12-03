"""
Terminal display for the hub.

Full-screen panel when run in a terminal, one line per second otherwise
(--plain, or when the output is piped to a file). The panel is redrawn in
place, and the line under it stays free for typing a label.
"""

import os
import shutil
import sys

WIDTH = 68
FIX_TEXT = {0: "NO FIX", 1: "GPS", 2: "DGPS", 4: "RTK FIXED", 5: "RTK FLOAT", 6: "DEAD RECKONING"}
KN_TO_MPH = 1.15078


def enable_ansi():
    """Windows consoles need virtual-terminal mode switched on before cursor codes work."""
    if os.name != "nt":
        return True
    try:
        import ctypes
        kernel32 = ctypes.windll.kernel32
        handle = kernel32.GetStdHandle(-11)
        mode = ctypes.c_uint32()
        if not kernel32.GetConsoleMode(handle, ctypes.byref(mode)):
            return False
        return bool(kernel32.SetConsoleMode(handle, mode.value | 0x0004))
    except Exception:
        return False


def leave(code=0):
    """
    End the program now. Call it only after everything is saved and closed.

    The keyboard thread is still waiting for a typed line at this point. On
    Linux (the Pi) a normal exit waits for that thread, so the program would
    sit there until Enter was pressed once more.
    """
    sys.stdout.flush()
    sys.stderr.flush()
    os._exit(code)


def clock(seconds):
    seconds = int(max(seconds, 0))
    return f"{seconds // 3600:02d}:{seconds % 3600 // 60:02d}:{seconds % 60:02d}"


def num(value, digits=1, unit=""):
    return "--" if value is None else f"{value:.{digits}f}{unit}"


def gps_rows(g, source_status, offset):
    if not g["connected"] and g["lines"] == 0:
        return [("Fix", source_status), ("Position", "--"), ("Speed", "--"),
                ("Heading", "--"), ("First fix", "--"), ("Receiver", "not connected")]
    if g["fix"]:
        fix = (f"{FIX_TEXT.get(g['fix'], 'Q%d' % g['fix'])}   {g['sats']} satellites   "
               f"HDOP {num(g['hdop'])}   error {num(g['acc_m'], 1, ' m')}")
        ns = "N" if g["lat"] >= 0 else "S"
        ew = "E" if g["lon"] >= 0 else "W"
        position = f"{abs(g['lat']):.6f} {ns}   {abs(g['lon']):.6f} {ew}"
        sog = g["sog_kn"] or 0.0
        course = "--" if g["cog_deg"] is None else f"{g['cog_deg']:.0f} deg"
        speed = f"{sog:.1f} kn  ({sog * KN_TO_MPH:.1f} mph)   course {course}"
    else:
        fix, position, speed = "NO FIX   searching for satellites", "--", "--"

    state = g["hdg_state"]
    if state == "LOCKED":
        heading = (f"{g['hdg_deg']:.1f} deg   LOCKED   baseline {num(g['baseline_m'], 3, ' m')}"
                   f"   sd {num(g['hdg_sd_deg'], 1)}")
        if offset:
            heading += f"   ({offset:+.0f})"
    elif state == "UNVERIFIED":
        heading = f"{g['hdg_deg']:.1f} deg   lock state unknown (UNIHEADINGA is off)"
    elif state == "NOT LOCKED":
        heading = f"NOT LOCKED ({g['solution'] or 'no solution'})   keep both antennas still"
    else:
        heading = "no heading output from the receiver"

    if g["ttff_s"] is None:
        first = "waiting"
    else:
        first = f"{g['ttff_s']:.1f} s after power-on"
        if g["tth_s"] is not None:
            first += f"   heading locked at {g['tth_s']:.1f} s"
    receiver = (f"{g['port'] or '--'}   {num(g['rate_hz'], 1, ' Hz')}   "
                f"{g['lines']:,} lines   {g['bad']} bad")
    if not g["connected"]:
        receiver += "   UNPLUGGED"
    return [("Fix", fix), ("Position", position), ("Speed", speed),
            ("Heading", heading), ("First fix", first), ("Receiver", receiver)]


def link_rows(link, base, now):
    if link["online"] is None:
        internet = "checking"
    elif link["online"]:
        internet = (f"CONNECTED   {num(link['rtt_ms'], 0, ' ms')}   "
                    f"availability {num(link['availability'], 1, '%')}")
    else:
        internet = f"DISCONNECTED for {clock(now - link['since'])}"
    if link["dish"] is None:
        dish = "checking"
    elif link["dish"]:
        dish = "reachable: this network is Starlink"
    else:
        dish = "not reachable: this network is not Starlink"
    home = f"{base['address']}   sent {base['sent']:,}"
    if base["rtt_ms"] is not None and now - base["heard"] < 15:
        home += f"   round trip {base['rtt_ms']:.0f} ms"
    elif base["heard"]:
        home += f"   no reply for {clock(now - base['heard'])}"
    else:
        home += "   no reply yet"
    return [("Internet", internet), ("Dish", dish), ("Home base", home)]


def power_rows(power, status, typed_at=None):
    if not power:
        return [("Solar", status), ("Bus", "--")]
    solar = (f"{num(power['solar_w'], 0, ' W')}   {power['charge_state'] or '--'}   "
             f"charging {num(power['charge_a'], 1, ' A')}   {num(power['yield_wh'], 0, ' Wh')} today")
    bus = num(power["v_bus"], 2, " V")
    if power.get("soc_pct") is not None:
        bus += f"   battery {power['soc_pct']:.0f}%"
        if typed_at:
            bus += f" (typed {typed_at})"
    if power.get("i_bus_a") is not None:
        bus += f"   {abs(power['i_bus_a']):.1f} A {'out' if power['i_bus_a'] > 0 else 'in'}"
    return [("Solar", solar), ("Bus", bus)]


def motor_text(prop, status):
    """One line: the command, then each motor. Measured values when a controller is read, else the commanded ones."""
    if not prop:
        return status
    if prop.get("state") == "no report" and not (prop.get("l") or prop.get("r")):
        return f"no report for {clock(prop.get('age_s') or 0)}"
    parts = [prop.get("state") or "controllers only"]
    measured = False
    for key in ("l", "r"):
        block = prop.get(key)
        if not block:
            continue
        if block.get("a") is not None:
            measured = True
            text = f"{block['a']:.2f} A"
            if block.get("w") is not None:
                text += f" {block['w']:.0f} W"
        elif block.get("cmd_a") is not None:
            text = f"{block['cmd_a']:.2f} A"
        elif block.get("us") is not None:
            text = f"{block['us']:.0f} us"
        else:
            continue
        parts.append(f"{key.upper()} {text}")
        if block.get("fault"):
            parts.append(f"FAULT {block['fault']}")
    if len(parts) > 1:
        parts.append("measured" if measured else "commanded")
    if prop.get("sides") == "corrected":
        parts.append("L/R swapped back")
    return "   ".join(parts)


def system_row(system):
    if system["cpu_c"] is None and system["undervolt"] is None:
        return [("Computer", system["host"])]
    text = f"{system['host']}   {num(system['cpu_c'], 1, ' C')}"
    if system["undervolt"] is not None:
        if system["undervolt"]:
            text += "   5 V SUPPLY LOW NOW"
        elif system["undervolt_seen"]:
            text += "   5 V supply dipped since boot"
        else:
            text += "   5 V supply OK"
    if system.get("v5_in") is not None:
        text += f" ({system['v5_in']:.2f} V in)"
    return [("Computer", text)]


def panel(view):
    bar, rule = "=" * WIDTH, "-" * WIDTH
    lines = [bar,
             f" N.E.M.O. CART HUB{view['clock']:>{WIDTH - 19}}",
             f" run {view['run']}   elapsed {clock(view['elapsed'])}   report every {view['rate']:g} s",
             f" mark: {view['mark'] or '(none)'}",
             bar]

    def block(title, rows):
        for i, (label, text) in enumerate(rows):
            lines.append(f" {title if i == 0 else '':<9}{label:<11}{text}"[:79])

    block("GPS", gps_rows(view["gnss"], view["source_status"], view["offset"]))
    lines.append(rule)
    block("STARLINK", link_rows(view["link"], view["base"], view["now"]))
    lines.append(rule)
    block("POWER", power_rows(view["power"], view["power_status"], view.get("soc_typed_at")))
    lines.append(rule)
    block("MOTORS", [("Command", motor_text(view.get("motors"), view.get("motor_status") or "not listening"))])
    lines.append(rule)
    block("SYSTEM", system_row(view["sys"]))
    lines.append(bar)
    lines.append(" Label + Enter marks the log.  rate N: report interval.  soc N: battery %.  q")
    return lines


def one_line(view):
    g, link, power = view["gnss"], view["link"], view["power"]
    position = "no fix" if not g["fix"] else f"{g['lat']:.6f} {g['lon']:.6f} {g['sats']} sats"
    heading = "hdg --" if g["hdg_deg"] is None else f"hdg {g['hdg_deg']:.1f} {g['hdg_state']}"
    net = "link ?" if link["online"] is None else ("link UP %s" % num(link["rtt_ms"], 0, " ms") if link["online"] else "link DOWN")
    solar = "" if not power else f" | {num(power['solar_w'], 0, ' W')} {num(power['v_bus'], 1, ' V')}"
    mark = f" [{view['mark']}]" if view["mark"] else ""
    motors = f" | {motor_text(view['motors'], '')}" if view.get("motors") else ""
    return f"{view['clock'][-8:]}{mark} {position} | {num(g['sog_kn'], 1, ' kn')} | {heading} | {net}{solar}{motors}"


class Console:
    def __init__(self, plain=False):
        size = shutil.get_terminal_size((80, 24))
        roomy = size.columns >= 80 and size.lines >= 26
        self.full = (not plain) and sys.stdout.isatty() and roomy and enable_ansi()
        self.rows = 0
        if not plain and sys.stdout.isatty() and not roomy:
            print("Terminal is smaller than 80 x 26: showing one line per second. Enlarge the window for the panel.")

    def start(self, view):
        if self.full:
            sys.stdout.write("\x1b[2J\x1b[H")
            self.rows = len(panel(view))
            self.draw(view)
            self.prompt()

    def draw(self, view):
        if not self.full:
            print(one_line(view), flush=True)
            return
        lines = panel(view)
        sys.stdout.write("\x1b7\x1b[H" + "\x1b[K\n".join(lines) + "\x1b[K\x1b8")
        sys.stdout.flush()

    def prompt(self):
        """Put the cursor back on the input line under the panel."""
        if self.full:
            sys.stdout.write(f"\x1b[{self.rows + 1};1H\x1b[J > ")
            sys.stdout.flush()

    def finish(self):
        if self.full:
            sys.stdout.write(f"\x1b[{self.rows + 2};1H\n")
            sys.stdout.flush()
