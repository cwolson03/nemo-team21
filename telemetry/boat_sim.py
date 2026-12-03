#!/usr/bin/env python3
"""
Boat simulator — emits schema-v1 telemetry so the home base UI can be built
without hardware. Replaces BoatSimulator.py.

    python boat_sim.py                       # localhost:5005, 1 Hz nav, ais every 5 s
    python boat_sim.py --host 100.x.y.z      # home base Tailscale IP
    python boat_sim.py --dropouts            # inject short GPS outages and a link gap
    python boat_sim.py --no-ais              # nav only (what the UM982 alone produces)

Drives a waypoint loop with a simple heading controller, adds ~1.5 m GPS noise,
and moves three fake AIS targets. Every number has the unit the schema says it has.
"""

import argparse
import math
import random
import time
from datetime import datetime, timezone

from telemetry_common import TelemetrySender, clean_cog, iso_utc

EARTH_R = 6371000.0
KN_TO_MPS = 0.514444


def offset(lat, lon, north_m, east_m):
    dlat = north_m / EARTH_R
    dlon = east_m / (EARTH_R * math.cos(math.radians(lat)))
    return lat + math.degrees(dlat), lon + math.degrees(dlon)


def bearing_dist(lat1, lon1, lat2, lon2):
    """Initial bearing (deg true) and distance (m) from point 1 to point 2."""
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dl = math.radians(lon2 - lon1)
    x = math.sin(dl) * math.cos(p2)
    y = math.cos(p1) * math.sin(p2) - math.sin(p1) * math.cos(p2) * math.cos(dl)
    brg = (math.degrees(math.atan2(x, y)) + 360.0) % 360.0
    a = math.sin((p2 - p1) / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    dist = 2 * EARTH_R * math.asin(math.sqrt(a))
    return brg, dist


def wrap180(d):
    return (d + 180.0) % 360.0 - 180.0


class Boat:
    """Kinematic boat: holds true position, heading, speed. Follows a rectangle of waypoints."""

    def __init__(self, lat, lon, cruise_kn=3.5):
        self.lat, self.lon = lat, lon
        self.hdg = 45.0
        self.sog_kn = 0.0
        self.cruise_kn = cruise_kn
        # 400 m x 250 m loop
        self.waypoints = [
            offset(lat, lon, 0, 0),
            offset(lat, lon, 250, 400),
            offset(lat, lon, 250, 0),
            offset(lat, lon, 0, 400),
        ]
        self.wp_i = 1
        self.rudder_rate = 8.0    # deg/s max turn
        self.accel = 0.25         # kn/s

    def step(self, dt):
        tgt_lat, tgt_lon = self.waypoints[self.wp_i]
        brg, dist = bearing_dist(self.lat, self.lon, tgt_lat, tgt_lon)
        if dist < 8.0:
            self.wp_i = (self.wp_i + 1) % len(self.waypoints)
            return
        err = wrap180(brg - self.hdg)
        turn = max(-self.rudder_rate * dt, min(self.rudder_rate * dt, err))
        self.hdg = (self.hdg + turn) % 360.0
        want = self.cruise_kn if abs(err) < 40 else self.cruise_kn * 0.6
        if self.sog_kn < want:
            self.sog_kn = min(want, self.sog_kn + self.accel * dt)
        else:
            self.sog_kn = max(want, self.sog_kn - self.accel * dt)
        # crab a little: track differs from heading by a small current-induced offset
        track = (self.hdg + 4.0) % 360.0
        d = self.sog_kn * KN_TO_MPS * dt
        self.lat, self.lon = offset(self.lat, self.lon,
                                    d * math.cos(math.radians(track)),
                                    d * math.sin(math.radians(track)))
        self.cog = track


class Target:
    """A fake AIS target on a straight line. Name arrives after `name_delay_s` (static data msg)."""

    def __init__(self, mmsi, name, lat, lon, cog, sog_kn, name_delay_s=60):
        self.mmsi, self._name = mmsi, name
        self.lat, self.lon, self.cog, self.sog_kn = lat, lon, cog, sog_kn
        self.born = time.monotonic()
        self.name_delay_s = name_delay_s
        self.last_report = time.monotonic()

    def step(self, dt):
        d = self.sog_kn * KN_TO_MPS * dt
        self.lat, self.lon = offset(self.lat, self.lon,
                                    d * math.cos(math.radians(self.cog)),
                                    d * math.sin(math.radians(self.cog)))
        # Class A reports every ~10 s at these speeds; Class B every 30 s
        if random.random() < dt / 10.0:
            self.last_report = time.monotonic()

    def record(self):
        aged = time.monotonic() - self.born
        return {
            "mmsi": self.mmsi,
            "name": self._name if aged > self.name_delay_s else None,
            "lat": round(self.lat, 6), "lon": round(self.lon, 6),
            "sog_kn": round(self.sog_kn, 1),
            "cog_deg": clean_cog(self.sog_kn, self.cog),
            "hdg_deg": round(self.cog, 0) % 360,
            "age_s": int(time.monotonic() - self.last_report),
        }


def main():
    ap = argparse.ArgumentParser(description="N.E.M.O. boat telemetry simulator (schema v1)")
    ap.add_argument("--host", default="127.0.0.1", help="home base IP (Tailscale IP in the field)")
    ap.add_argument("--port", type=int, default=5005)
    ap.add_argument("--lat", type=float, default=37.7530, help="start latitude (default: Herrington Lake)")
    ap.add_argument("--lon", type=float, default=-84.7280, help="start longitude")
    ap.add_argument("--nav-hz", type=float, default=1.0)
    ap.add_argument("--ais-period", type=float, default=5.0)
    ap.add_argument("--no-ais", action="store_true", help="emit nav only (no AIS device present)")
    ap.add_argument("--dropouts", action="store_true", help="inject GPS outages and a link gap")
    ap.add_argument("--no-log", action="store_true", help="don't write logs/tx_*.jsonl")
    ap.add_argument("-v", "--verbose", action="store_true")
    args = ap.parse_args()

    tx = TelemetrySender(args.host, args.port, src="sim",
                         log_dir=None if args.no_log else "logs", verbose=args.verbose)
    boat = Boat(args.lat, args.lon)
    targets = [
        Target(367123456, "MV EXAMPLE",   *offset(args.lat, args.lon,  900,  600), cog=250.0, sog_kn=6.5),
        Target(367654321, "TOW BOAT 7",   *offset(args.lat, args.lon, -700, -400), cog=80.0,  sog_kn=4.0),
        Target(338000123, "BASS TRACKER", *offset(args.lat, args.lon,  300, -900), cog=10.0,  sog_kn=12.0, name_delay_s=180),
    ]
    v_bus = 51.0

    print(f"Boat simulator (schema v1) -> {args.host}:{args.port}  nav {args.nav_hz} Hz, "
          f"ais every {args.ais_period} s{' (off)' if args.no_ais else ''}. Ctrl+C to stop.")

    nav_period = 1.0 / args.nav_hz
    last = time.monotonic()
    next_nav = last
    next_ais = last
    t_run = 0.0
    try:
        while True:
            now = time.monotonic()
            dt = now - last
            last = now
            t_run += dt
            boat.step(dt)
            for tg in targets:
                tg.step(dt)
            v_bus = max(48.0, v_bus - 0.00005 * dt * boat.sog_kn)

            # --dropouts: GPS outage 60-75 s and 130-135 s; link gap 200-230 s
            gps_out = args.dropouts and (60 <= t_run % 300 < 75 or 130 <= t_run % 300 < 135)
            link_gap = args.dropouts and (200 <= t_run % 300 < 230)

            if now >= next_nav:
                next_nav += nav_period
                if gps_out:
                    nav = {"fix": 0, "sats": random.randint(0, 3), "hdop": 99.9, "acc_m": None,
                           "lat": None, "lon": None, "sog_kn": 0.0, "cog_deg": None, "hdg_deg": None}
                    t_iso = None
                else:
                    # ~1.5 m position noise, small heading/speed noise
                    nlat, nlon = offset(boat.lat, boat.lon, random.gauss(0, 1.0), random.gauss(0, 1.0))
                    sog = max(0.0, boat.sog_kn + random.gauss(0, 0.08))
                    nav = {
                        "fix": 1,
                        "sats": random.randint(12, 18),
                        "hdop": round(random.uniform(0.7, 1.2), 1),
                        "acc_m": round(random.uniform(1.0, 2.2), 1),
                        "lat": round(nlat, 6), "lon": round(nlon, 6),
                        "sog_kn": round(sog, 1),
                        "cog_deg": clean_cog(sog, boat.cog + random.gauss(0, 1.5)),
                        "hdg_deg": round((boat.hdg + random.gauss(0, 0.4)) % 360.0, 1),
                    }
                    t_iso = iso_utc(datetime.now(timezone.utc))
                pwr = {"v_bus": round(v_bus + random.gauss(0, 0.03), 2),
                       "i_bus_a": round(2.0 + 3.5 * boat.sog_kn / 3.5 + random.gauss(0, 0.2), 1),
                       "soc_pct": int(100 * (v_bus - 48.0) / (51.2 - 48.0)),
                       "solar_w": int(max(0, 280 + random.gauss(0, 25)))}
                link = {"starlink": "offline" if link_gap else "online",
                        "rtt_ms": None if link_gap else random.randint(35, 70)}
                if not link_gap:
                    n = tx.send_nav(t_iso, nav, pwr, link)
                    if not args.verbose:
                        print(f"nav seq={tx.seq['nav'] - 1} fix={nav['fix']} "
                              f"lat={nav['lat']} lon={nav['lon']} sog={nav['sog_kn']} kn "
                              f"hdg={nav['hdg_deg']} ({n} B)", end="\r")
                else:
                    print("link gap: not sending" + " " * 60, end="\r")

            if not args.no_ais and now >= next_ais:
                next_ais += args.ais_period
                if not link_gap:
                    tx.send_ais(iso_utc(), [tg.record() for tg in targets])

            time.sleep(max(0.0, min(next_nav, next_ais if not args.no_ais else next_nav) - time.monotonic()))
    except KeyboardInterrupt:
        print(f"\nstopped. sent={tx.sent} oversize={tx.oversize}")
    finally:
        tx.close()


if __name__ == "__main__":
    main()
