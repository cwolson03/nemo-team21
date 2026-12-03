# N.E.M.O. Home Base — System Structure, Ownership, and UI Plan

Team 21, Power & Communications. Drafted Sep 29, 2026 by Cody Olson ahead of the telemetry/remote-control planning meeting with Joby Pace. Companion to `TELEMETRY_SCHEMA.md` (the telemetry contract) in this folder.

Decisions this document assumes (from Cody, Sep 29): Team 21 runs its own Raspberry Pi as the boat-side computer; the Jetson stays the Autonomy team's box. "Remote control" means full remote operation — e-stop, manual throttle/steering, sending the capsule coordinates, and Starlink/system commands. Home base runs on Cody's laptop for now. The core has to work within two weeks; testing runs over the weeks after.

## 1. The one-paragraph version

Two channels, two owners, one shared envelope. **Telemetry** goes boat → home base over UDP 5005 through Tailscale; Cody owns the contract, the nav sender, the receiver and the display. **Commands** go home base → boat on a separate port and protocol; Joby owns that channel end to end, plus the Starlink link, the boat network and the Pi's boot/services. Nicholas, Joby and (later) Evan each run their own small sender on the Pi that publishes their own message type using Cody's `telemetry_common.py`. Nobody edits anyone else's program; the schema documents are the interfaces.

## 2. Boxes and links

```
BOAT — Starlink router LAN (192.168.1.x); the Pi is also on the tailnet
                                                                      
  UM982 GNSS ──USB (230400)──┐     ┌── UM982 2nd port ──► Jetson (Autonomy's raw feed, if the port is there)
  em-trak B921 AIS ──USB (38400)──┤
                                  ▼
  ┌──────────────── Team 21 boat Pi ────────────────────────────┐
  │  nav_logger.py     (Cody)      → nav 1 Hz, ais 5 s          │
  │  power_reader.py   (Nicholas)  → pwr                         │──UDP 5005 unicast──► Tailscale ──► home base
  │  link_monitor.py   (Joby)      → link 5 s, sys 10 s          │
  │  cmd_agent.py      (Joby)      ◄ cmd / ack ►   HTTP 5006     │◄─────────────────── Tailscale ◄── home base
  │  duty_cycle.py     (Joby, later) Starlink on/off schedule    │
  │  GPIO: e-stop relay on motor power (Joby/Evan)               │
  └──────────┬───────────────────────────────┬───────────────────┘
             │ same datagrams, LAN multicast  │ mode / waypoint / drive
             ▼                               ▼
  Autonomy Jetson: reads nav + ais      Autonomy controller ──► VESCs (Evan)
  from the LAN bus (or raw UM982)

  Starlink dish + router (Joby) ── powered from the 48 V bus (Nicholas)

HOME BASE — Cody's laptop on the tailnet (for now)
  home_base.py   (Cody)  UDP 5005 in → logs/rx_*.jsonl → HTTP :8080  /api/latest  /api/track → index.html
  cmd_console.py (Joby)  HTTP 5006 out → ack → logs/cmd_*.jsonl → HTTP :8081 /cmd ← Controls panel in index.html
```

Rules that make this work:

1. **One process owns each serial port.** `nav_logger.py` owns the UM982 and B921 USB ports on the Pi. Autonomy gets nav either from the UM982's second serial port wired straight to the Jetson (preferred — no software dependency between teams, and they can run 10 Hz on their port while we run 5 Hz on ours; Cody verifies the second port exists on the Holybro board and configures it in UPrecise) or from the LAN bus below. AIS targets always come from the LAN bus, decoded — one AIS parser on the boat, not two.
2. **Every telemetry sender emits each datagram twice:** unicast to the home-base Tailscale IP (crosses Starlink) and multicast on the boat LAN (for the Jetson, the duty-cycle controller, anything local). Tailscale does not carry multicast, which is why both are needed. `telemetry_common.send()` takes a destination list so senders don't care.
3. **Link health and fix health are separate.** Senders keep sending at their rate no matter what the GPS is doing (`nav.fix = 0`, `lat`/`lon` null). LIVE/STALE/LOST on the UI is about the link only. This is the main thing the earlier `PiGPS.py`/`TelemetryScreen.py` pair got wrong: it sent nothing when the fix dropped, so "connection lost" was ambiguous.
4. **Telemetry and commands never share a port, a protocol, or an owner.** Telemetry is fire-and-forget UDP; commands need delivery confirmation, ordering and logging, so they are request/response. Nothing Joby does to the command channel can break telemetry, and vice versa.
5. **Both sides log everything** (boat `tx_*.jsonl` + `nmea_*.log`, home base `rx_*.jsonl`, commands `cmd_*.jsonl` on both ends). That is the evidence for ER5 (hourly check-in), ER6 (command latency), ER7/ER17 (logging), ER12 (update rate).

## 3. Program-by-program ownership

| Program | Runs on | Owner | Produces / consumes | Status (Sep 29) |
|---|---|---|---|---|
| `TELEMETRY_SCHEMA.md` | — | Cody | Telemetry contract (v1 → v1.1, §4) | v1 done |
| `COMMAND_SCHEMA.md` | — | Joby | Command contract + safety rules (§5) | not started |
| `telemetry_common.py` | Pi (imported by every sender) | Cody | Envelope, seq, 1200 B cap, multi-destination send, JSONL log | v1 done; add destination list |
| `nav_logger.py` | Pi | Cody | `nav` 1 Hz, `ais` 5 s; raw NMEA log; file replay | v1 done; not yet deployed on the Pi |
| `power_reader.py` | Pi | Nicholas | `pwr` (bus V, bus A, SOC, solar W — whatever the BMS/shunt exposes) | not started; spec in schema |
| `link_monitor.py` | Pi | Joby | `link` 5 s (Starlink state, pop-ping latency, up/down throughput, obstruction, tailscale peer state, RTT to home base); `sys` 10 s (Pi CPU, temp, disk, uptime) | not started; replaces the spring Flask stub |
| `cmd_agent.py` | Pi | Joby | Consumes `cmd`, returns `ack`; drives the e-stop relay; forwards mode/waypoint/drive to the Jetson; Starlink power/reboot | not started |
| `duty_cycle.py` | Pi | Joby | Reads `nav` + `pwr` off the LAN bus; switches Starlink on a schedule / battery threshold | later ("should" requirement) |
| `boat_sim.py` | any laptop | Cody | Fake `nav` + `ais`; add fake `pwr`/`link`/`sys` so the UI can be finished before the real senders exist | v1 done |
| `home_base.py` | home base | Cody | Receives every type, latest-per-type store, `rx_*.jsonl`, `/api/latest`, `/api/track`, serves the UI | v1 done; make the store generic per type |
| `index.html` + `vendor/` | browser | Cody | Map, track, nav/pwr/link/sys/AIS tiles, counters, Controls panel (calls Joby's :8081) | v1; pwr/link tiles exist but blank |
| `cmd_console.py` | home base | Joby | Sends `cmd`, logs `ack` + latency, exposes HTTP :8081 `/cmd` for the UI panel; CLI for bench use | not started |
| Jetson nav/AIS consumer | Jetson | Autonomy | Raw UM982 on their own port, or `nav`/`ais` from the LAN bus | ICD (b)/(c) pending — they haven't engaged |
| Jetson command handler | Jetson | Autonomy (+ Joby) | Accepts `mode` / `waypoint` / `drive` from `cmd_agent` | ICD (e), new |
| E-stop / motor path | boat wiring | Joby + Evan | Relay or VESC enable line the Pi can drop; manual drive path into the VESCs | ICD (f), new |

Retired by the above: `PiGPS.py`, `TestGPS.py`, `BoatSimulator 1.py`, `TelemetryScreen 1.py`, and the spring Flask dashboard stub. Nothing in them is lost: the UDP/JSON/5005 idea is the transport; the CPU/memory/uptime fields become the `sys` message; `TestGPS.py`'s job is `nav_logger.py --port <saved nmea log>`.

### What is Cody's and what is Joby's, in one table

| | Cody (tracking & display) | Joby (link, network, control) |
|---|---|---|
| Owns | Telemetry contract; nav + AIS senders; receiver; map/UI; logs and replay; accuracy tests | Starlink service + activation; Pi network + tailnet; Pi OS image, boot order and service supervision; `link`/`sys` senders; command channel both ends; e-stop wiring with Evan; duty cycling; latency tests |
| Writes | `TELEMETRY_SCHEMA.md`, `telemetry_common.py`, `nav_logger.py`, `home_base.py`, `index.html`, `boat_sim.py` | `COMMAND_SCHEMA.md`, `link_monitor.py`, `cmd_agent.py`, `cmd_console.py`, `duty_cycle.py`, Pi setup notes |
| Does not touch | Command handling, Starlink config, Pi networking | NMEA parsing, telemetry field definitions, the receiver, the page |
| Needs from the other | Home-base Tailscale IP; `link` fields confirmed; the `/cmd` endpoint for the Controls panel | The envelope library; the `nav` stream on the LAN bus for duty cycling; a tile in the UI for `link`/`sys` |

Joby's "Data Handler" from his spring functional decomposition is real — it is the Pi's network, services and command channel. It is not a hub that all telemetry passes through: a hub is a single point of failure and a single owner for everyone's data. Per-owner senders plus one shared envelope give him the architecture role without that.

## 4. Telemetry contract changes (schema v1 → v1.1, additive, no version bump)

- New message types, same envelope (`v`, `type`, `t`, `seq`, `src`): `pwr` (Nicholas), `link` and `sys` (Joby), `motor` (Evan, later: VESC RPM, current, temperature). Each sender has its own `seq` counter and `src` value (`"pi-pwr"`, `"pi-link"`, `"pi-sys"`, `"vesc"`).
- `nav.pwr` and `nav.link` stay in the `nav` message as nullable fields but are deprecated; `nav_logger.py` keeps sending them as `null`. They go away in v2.
- `t` for senders without GNSS time is the Pi's system UTC. The Pi's clock is disciplined by chrony over Starlink (GPS/PPS later if we care). Home base still records arrival time separately.
- `telemetry_common.send()` takes a list of destinations: home-base unicast plus boat-LAN multicast (`239.21.0.1:5005` proposed; Joby confirms the router passes it, else fall back to a unicast list).
- Home base keeps "latest per type" and shows the age of each independently. A stale `pwr` with a live `nav` means Nicholas's sender died, not the link.

## 5. Command channel (Joby's document to write — this is the shape to agree on)

- Transport: HTTP over Tailscale to the Pi, port 5006, `POST /cmd` with a JSON body, JSON `ack` in the response. Same envelope idea: `{"v":1,"type":"cmd","t":...,"seq":...,"src":"home","cmd":"...","args":{...}}` → `{"v":1,"type":"ack","seq":<cmd seq>,"ok":true,"msg":"...","latency_ms":...}`. HTTP because Joby already knows Flask, request/response is built in, and latency is measured by the requester for free.
- Command set for "like you're on the boat": `ping` (latency measurement, ER6), `estop` / `clear_estop` (latched), `mode` (`AUTO` | `MANUAL` | `STOP`), `drive` (`throttle_pct`, `steer_pct`; MANUAL only), `waypoint` (`lat`, `lon` — the capsule coordinates, forwarded to the Jetson), `starlink` (`on` | `off` | `reboot`), `sys` (`reboot`, `restart <service>`).
- Safety rules to write into `COMMAND_SCHEMA.md` and the CDR:
  1. E-stop is a hardware path (relay on motor power or the VESC enable line, driven by Pi GPIO). It must not depend on the Jetson or its software being alive.
  2. `drive` has a deadman: the console re-sends at ≥ 2 Hz; if the agent sees no `drive` for 2 s in MANUAL, it drops to STOP (or back to AUTO — decide with Autonomy).
  3. Link loss in AUTO does **not** stop the boat. The ocean mission requires it to keep going. Link loss only ends MANUAL.
  4. Every command and ack is logged on both ends with timestamps. 100 `ping` round trips is the ER6 test (< 5 s after the requirements revision).
  5. If Starlink is powered off by the duty cycle, no command can reach the boat; the duty-cycle controller on the Pi must turn it back on by itself on schedule.
- Who does what behind a command: Joby carries it and acks it; Evan owns how `estop`/`drive` physically reach the VESCs; Autonomy owns what `mode`/`waypoint`/`drive` do inside their controller (ICD (e)); Cody's only piece is the Controls panel in the UI that posts to `cmd_console`'s `/cmd` on :8081.

## 6. UI goal

One page at home base, reachable from anywhere on the tailnet, that answers five questions at a glance and logs everything for replay:

1. **Where is it and where has it been** — map, track, heading vs. course, speed, fix quality, satellites, receiver accuracy. (Done in v1.)
2. **Are we talking to it** — LIVE/STALE/LOST, latency, drop counters, Starlink state, RTT, throughput, obstruction. (Badge and counters done; needs Joby's `link`.)
3. **Is it healthy** — bus voltage/current, state of charge, solar input, Pi CPU/temp/disk, later motor temps. (Tiles exist, blank; needs `pwr` and `sys`.)
4. **What is around it** — AIS targets table and arrows. (Done in v1; untested on hardware until the B921 arrives.)
5. **What do I want it to do** — Controls panel: e-stop, mode, drive, waypoint, Starlink, ping. (Not started; blocked on Joby's `/cmd` endpoint.)

Plus: age shown per data type, alerts (link lost > 30 s, SOC below threshold, e-stop latched, geofence), and replay of a run from the rx log. History across `home_base.py` restarts comes from reading `rx_*.jsonl` back on startup.

## 7. Two-week core, then testing

**Week 1 — contract and boat side**
- Cody: schema v1.1 (§4); `telemetry_common.send()` destination list; `home_base.py` generic latest-per-type store and `/api/latest` carrying every type; `index.html` tiles bound to `pwr`/`link`/`sys` with per-type age; `boat_sim.py` emitting fake `pwr`/`link`/`sys`; enable `GPVTG` + `GPHDT` on the UM982 and get the first real logged outdoor fix (`logs/nmea_*.log`); `nav_logger.py` running as a systemd service on the Pi.
- Joby: Pi on the Starlink router LAN and on the tailnet; Starlink activated and confirmed; `link_monitor.py` publishing `link` + `sys` through `telemetry_common`; `COMMAND_SCHEMA.md` with the safety rules; `cmd_agent.py` with `ping` + `estop` (relay stub) + `ack`; `cmd_console.py` CLI.
- Nicholas: `power_reader.py` publishing whatever the BMS exposes today, even if it is only bus voltage. If nothing is measurable yet, say so, and the sim's fake `pwr` stands in.
- Cody + Autonomy: check the UM982 second serial port; settle interface (b) (their port vs. LAN bus) and hand them the `ais` target format for (c).

**Week 2 — end to end**
- `nav_logger` on the Pi → Tailscale → `home_base` on Cody's laptop, with real UM982 data, sim `pwr` if Nicholas isn't there yet.
- `ping` over Tailscale from `cmd_console`, 100 samples logged (first ER6 data).
- E-stop bench test: relay clicks from a `/cmd` post, latched, cleared.
- Controls panel in `index.html` posting to :8081 for `ping`, `estop`, `mode`, `waypoint`.
- Screenshots and logs from this become the CDR Prototype Status Overview.

**Weeks 3+ — testing**
- Accuracy campaign (goal 4 of the subproject plan): cold start, static CEP in open sky, bike route, heading vs. known bearing.
- 24 h logging run for ER12/ER17 (home base needs an always-on machine for this — revisit "Cody's laptop for now").
- Hourly check-in behaviour (ER5) with the duty-cycle controller, once Joby has Starlink power switching.
- Manual drive with the deadman, on the water, with Evan and Autonomy present.
- AIS receive validation at the Ohio River when the B921 arrives.

## 8. Meeting agenda with Joby (30 min)

1. Run `home_base.py` + `boat_sim.py --dropouts` and show the page (5 min). Makes the "the display exists" point without arguing about code.
2. Walk the box diagram in §2; agree the Pi is ours, the Jetson is theirs (5 min).
3. Agree the two contracts: telemetry = schema v1.1 with one sender per owner using `telemetry_common`; commands = his channel, his document (10 min).
4. Hand him his list from §3 and §7 week 1, with the dates (5 min).
5. Retire `PiGPS.py` / `TelemetryScreen.py` / `BoatSimulator.py` / `TestGPS.py`; his useful ideas move into `link_monitor.py` and `cmd_agent.py` (2 min).
6. His open questions to answer: Starlink kit and activation status; does a tailnet exist and what is on it; which Pi and which OS image; router in bypass mode or not; can the Pi reach the dish API at 192.168.100.1 (3 min).

Expected pushback and the answer: "one Data Handler process should collect everything and send it" → single point of failure and one person owning everyone's code; he already owns the network, the Pi's services and the entire command channel, which is the larger and harder half. "Just put the GPS on the Pi UART like my script" → fine if it's wired that way, but the UM982 config and which port goes where is a GPS decision; the logger takes `--port /dev/serial0 --baud 115200` already.

## 9. Open items this creates

- Verify the UM982 second serial port on the Holybro board and configure per-port output (Cody).
- Which Pi (the spring Pi 3 works) and who images it (Joby).
- Starlink kit model and power draw for the duty-cycle math (Joby → Nicholas).
- Interface (e) command handling and (f) e-stop wiring are new ICDs with Autonomy and Evan (Joby leads).
- The 24 h test needs a home-base machine that isn't a laptop that gets closed.
