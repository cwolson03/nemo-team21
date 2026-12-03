# N.E.M.O. Navigation Telemetry — Interface Control Document v1

**Owner:** Cody Olson (GPS/AIS). **Consumers:** home base UI (Cody/Joby), Autonomy team (read-only), Nicholas (fills `pwr`), Joby (fills `link`).
**Status:** v1 draft, 2026-09-17. Change the `v` number if a field is renamed or removed. Adding a nullable field is not a version bump.

## 1. Transport

| Item | Rule |
|---|---|
| Protocol | UDP, one JSON object per datagram, UTF-8, no framing. |
| Direction | Boat → home base. Boat is the sender; home base only listens. |
| Address | Home base Tailscale IP, port **5005**. Localhost for bench work. |
| Datagram size | **≤ 1200 bytes.** Tailscale MTU is 1280; anything bigger fragments and gets dropped on a bad link. The sender enforces this by chunking the `ais` message. |
| Loss | Expected. No retries, no acks. Every message carries `seq` so the receiver can count drops. |
| Rates | `nav` at **1 Hz**. `ais` every **5 s** (only when an AIS device is present). |
| Logging | Sender appends every message to a local JSONL file (one per UTC day). Receiver appends every received datagram to its own JSONL file. Both sides log — that is ER17. |

## 2. Envelope (every message)

```json
{ "v": 1, "type": "nav", "t": "2026-09-17T18:03:22.000Z", "seq": 1234, "src": "um982" }
```

| Field | Type | Meaning |
|---|---|---|
| `v` | int | Schema version. Always `1` for this document. |
| `type` | string | `"nav"` or `"ais"`. |
| `t` | string or null | **Boat-side UTC** from the GNSS receiver (RMC date + time), ISO 8601 with milliseconds and `Z`. `null` only when the receiver has no time yet. Never the computer's wall clock. The receiver stamps its own arrival time separately, so latency = arrival − `t`. |
| `seq` | int | Monotonic counter per sender process, per `type`. Restarts at 0 when the sender restarts. |
| `src` | string | Which device produced this: `"um982"`, `"b921"`, or `"sim"`. |

## 3. `nav` message (1 Hz)

```json
{
  "v": 1, "type": "nav", "t": "2026-09-17T18:03:22.000Z", "seq": 1234, "src": "um982",
  "nav": {
    "fix": 1, "sats": 14, "hdop": 0.8, "acc_m": 1.4,
    "lat": 38.040600, "lon": -84.503700,
    "sog_kn": 3.2, "cog_deg": 47.5, "hdg_deg": 45.1
  },
  "pwr":  { "v_bus": 50.4, "i_bus_a": 6.1, "soc_pct": 92, "solar_w": 310 },
  "link": { "starlink": "online", "rtt_ms": 45 }
}
```

| Field | Type | Unit | Source | Notes |
|---|---|---|---|---|
| `nav.fix` | int | — | GGA field 6 | 0 none, 1 GPS, 2 DGPS/SBAS, 4 RTK fixed, 5 RTK float, 6 dead reckoning. If `0`, `lat`/`lon` are `null`. |
| `nav.sats` | int | count | GGA | Satellites used in the solution. |
| `nav.hdop` | float | — | GGA | Horizontal dilution of precision. |
| `nav.acc_m` | float or null | m | GST | Receiver's own 1-sigma horizontal error estimate, `sqrt(σlat² + σlon²)`. `null` if GST not enabled. This is the number the accuracy tests compare against measured CEP. |
| `nav.lat` / `nav.lon` | float or null | decimal degrees, WGS84 | GGA/RMC | 6 decimals (~0.1 m). South/West negative. |
| `nav.sog_kn` | float | **knots** | RMC/VTG | Canonical speed unit is knots because every marine device outputs knots. The UI converts to mph for display. ER14 is written in mph; 1 kn = 1.15078 mph. |
| `nav.cog_deg` | float or null | degrees true, 0–360 | RMC/VTG | Course over ground. **`null` when `sog_kn` < 0.5**, because COG is noise when the boat isn't moving. |
| `nav.hdg_deg` | float or null | degrees true, 0–360 | HDT (UM982 dual antenna) | Where the bow points, independent of motion. `null` if the receiver isn't outputting HDT. This is the field only the UM982 can supply. |
| `pwr` | object or null | | Nicholas | `null` until the battery subsystem publishes. Fields: `v_bus` (V), `i_bus_a` (A, positive = discharge), `soc_pct` (0–100), `solar_w` (W). Any field may be `null`. |
| `link` | object or null | | Joby | `null` until the Starlink subsystem publishes. Fields: `starlink` (`"online"`, `"degraded"`, `"offline"`), `rtt_ms` (ms). |

Typical size: ~330 bytes.

## 4. `ais` message (every 5 s, chunked)

```json
{
  "v": 1, "type": "ais", "t": "2026-09-17T18:03:25.000Z", "seq": 247, "src": "b921",
  "chunk": 1, "chunks": 2, "total": 11,
  "targets": [
    { "mmsi": 367123456, "name": "MV EXAMPLE", "lat": 38.2512, "lon": -85.7630,
      "sog_kn": 6.4, "cog_deg": 271.0, "hdg_deg": 270.0, "age_s": 8 }
  ]
}
```

| Field | Type | Notes |
|---|---|---|
| `chunk` / `chunks` | int | 1-based chunk index and total chunk count for this `seq`. At most **8 targets per chunk** keeps the datagram under 1200 bytes. |
| `total` | int | Total targets currently tracked (across all chunks). |
| `targets[].mmsi` | int | 9-digit Maritime Mobile Service Identity. The key for merging position reports (msg 1/2/3/18) with static data (msg 5/24). |
| `targets[].name` | string or null | From static data messages; `null` until one is received (can take up to 6 min). |
| `targets[].lat` / `lon` | float | Decimal degrees. |
| `targets[].sog_kn` / `cog_deg` / `hdg_deg` | float or null | As in `nav`. AIS reports `511` for unknown heading; the sender maps that to `null`. |
| `targets[].age_s` | int | Seconds since the last position report from this target. Targets older than **600 s** are dropped. |

## 5. Receiver behaviour (home base)

| Condition | Status shown |
|---|---|
| `nav` received within the last 5 s | **LIVE** |
| 5–30 s since last `nav` | **STALE** |
| > 30 s | **LOST** |

The receiver keeps the last 3600 `nav` points in memory for the track line and the current AIS target table, merges chunks by `seq`, and writes every datagram to `logs/rx_YYYY-MM-DD.jsonl`.

## 6. Open items

1. Autonomy team: do they read the UM982 serial port directly (CLDP), or will they consume this stream / a shared reader? One process owns the port. Decide before wiring the Jetson.
2. UM982 config: enable `GPVTG` and `GPHDT` output in UPrecise and re-run `SAVECONFIG`. Spring config had GGA/GSA/RMC/GST/GSV only. HDT needs the dual-antenna heading mode.
3. B921: confirm USB serial output includes `!AIVDM`/`!AIVDO` at 38400 baud in proAIS2. Own-ship AIS position (`!AIVDO`) is available as a fallback `nav` source.
4. `pwr` and `link` field lists are placeholders until Nicholas and Joby confirm what they can actually measure.

## 7. Additions in v1.1 (2026-11-22)

Every change is an added, nullable field or a new message type, so `v` stays 1. A v1 sender still works.

### 7.1 `nav` message: new fields

| Field | Type | Meaning |
|---|---|---|
| `nav.hdg_state` | string | `LOCKED` (fixed dual-antenna solution), `NOT LOCKED`, `UNVERIFIED` (UNIHEADINGA not enabled) or `NONE`. `nav.hdg_deg` is null unless the state is `LOCKED` or `UNVERIFIED`. |
| `nav.baseline_m` | float or null | Antenna spacing measured by the receiver, while locked. |
| `pwr.charge_a` | float or null | Charge controller output current into the bus, A. |
| `pwr.charge_state` | string or null | `off`, `bulk`, `absorption`, `float`. |
| `pwr.yield_wh` | float or null | Energy harvested today, Wh, from the charge controller. |
| `link.dish` | bool or null | True when the Starlink dish answers on the cart's local network. |
| `link.avail_pct` | float or null | Share of internet checks that succeeded this run. |
| `link.base_rtt_ms` | float or null | Last round trip from the cart to home base and back. |
| `sys` | object or null | `host`, `cpu_c`, `undervolt` (5 V supply low now), `undervolt_seen` (low since boot), `mark` (current test label), `rate_s` (seconds between records). |

`pwr.v_bus` and `pwr.solar_w` come from the Victron charge controller's Bluetooth broadcast. `pwr.soc_pct`
and `pwr.i_bus_a` stay null unless a battery BMS is being read.

### 7.2 Round-trip check and commands

All on the same UDP path. Home base answers to the address the cart's records arrive from.

| Message | Direction | Body | Purpose |
|---|---|---|---|
| `ping` | cart to home base, every 5 s | `id` | Home base returns `pong` with the same `id`. The cart times the round trip on its own clock. |
| `pong` | home base to cart | `id` | |
| `cmd` | home base to cart | `id`, `cmd`, `arg` | `ping` (answer only), `rate` (seconds between records, 0.2 to 3600), `mark` (label written into the cart log). |
| `ack` | cart to home base | `id`, `cmd`, `ok`, `detail` | Sent for every command. Home base times send to acknowledgement on its own clock. |

Neither round-trip figure depends on the two computers' clocks agreeing.

## 8. Additions in v1.2 (2026-11-24)

Added, nullable fields only, so `v` stays 1.

| Field | Type | Meaning |
|---|---|---|
| `pwr.soc_src` | string or absent | `typed` when the charge level was read off the phone app and typed in, `bms` when read from the batteries. |
| `pwr.bat` | list or absent | One entry per battery read over Bluetooth: `n` (name), `soc` (%), `v` (V), `a` (A, positive is discharge). |
| `prop` | object or null | Motor status. `null` until the motor watcher or a controller has been heard. |
| `prop.state` | string or null | The command in the motor menu's words: `neutral`, `forward low`, `forward high`, `turn left`, `turn right`, `motor program not running`, or `no report` when the watcher has been silent for 5 s. |
| `prop.src` | string | `pwm`: values are what the motor computer commands. `pwm+vesc` or `vesc`: a controller's measured values are included. |
| `prop.age_s` | float or null | Age of the watcher's last report when the record was built. |
| `prop.l`, `prop.r` | object or null | Left and right motor. `us` pulse width in microseconds, `on` output enabled, `cmd_a` commanded motor current (A) when the pulse is one of the menu's setpoints. With a controller read over USB: `a` motor current (A), `in_a` battery-side current (A), `v` input voltage (V), `w` input power (W), `erpm`, `duty`, `fet_c` controller temperature (C), `fault` code. |

The motor watcher (`nemo_motors.py`) sends a `prop` message, `{"v":1,"type":"prop","seq":..,"t":<unix time>,"host":..}`
plus the fields above, to the hub on UDP 5006 once a second. Sent to home base on 5005 instead, it shows on
the map without the hub.

## 9. Additions in v1.3 (2026-12-02)

Added, nullable fields only, so `v` stays 1.

| Field | Type | Meaning |
|---|---|---|
| `sys.v5` | float or null | The Pi 5's own reading of its 5 V input (`vcgencmd pmic_read_adc EXT5V_V`), in volts, refreshed every 2 s. `null` on other computers. `status.csv` has it as `v5_in`. |
| `prop.sides` | string or absent | Result of the hub's check that the two controller cables are on the right sides: `ok`, or `corrected` when they were crossed and the hub swapped the readings back (the time is in `events.log`). Absent until a turn command has been run with a controller read. |

When the motor menu runs on the cart computer itself (Dec 2026 layout, one Raspberry Pi), the hub reads
the PWM outputs directly. `prop.src` is then `pwm` or `pwm+vesc` as before and `prop.age_s` is 0.
