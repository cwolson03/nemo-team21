# Start here

Three programs do the work. Everything else in this folder supports them.

| Program | Runs on | Use it for |
|---|---|---|
| `gps_check.py` | Laptop, receiver on USB | Testing the GPS by itself: G1 to G4 |
| `nemo_hub.py` | Cart computer (a laptop today, the Pi after) | The whole cart: GPS, Starlink link, charger, logging, telemetry |
| `home_base.py` | Home-base laptop | The map page at http://localhost:8080 and commands to the cart |

`nemo_report.py <run folder>` turns any run into the numbers and figures for the slides.

## 0. Dec 3 final test: one Pi does everything (the Pi 3, nemo-pi)

The run sheet with the timeline, what to write down and the shot list is kept with the team's test notes.

The commands, in order:

| Where | Command | What it does |
|---|---|---|
| Laptop | `python pi_tool.py send` | Copies the programs, the motor menu and the two Pi scripts to `~/nemo` on pi@<cart Pi Tailscale address> |
| Laptop | `python home_base.py`, then http://localhost:8080 and Ctrl+F5 | Map page |
| Laptop | `ssh pi@<cart Pi Tailscale address>`, then `cd nemo` | Every command after this crosses Starlink |
| Pi, once | `bash setup_pi.sh --home <laptop Tailscale address>` | Installs and checks everything. Answer y to the PWM line and to audio off, then `sudo reboot` and run it again |
| Pi, once | `~/nemo-env/bin/python nemo_power.py --save KEY` | Charger key from VictronConnect |
| Pi, once | `python3 nemo_motors.py --find-vesc` | Stores both controllers' USB ports. VESC Tool closed |
| Pi | `bash cart.sh check` | Go or no-go, with the receiver still unplugged |
| Pi | `bash cart.sh start final`, then plug the receiver in | Hub in window 0, motor menu in window 1 (type DEMO) |
| Pi | `bash cart.sh neutral` / `bash cart.sh stop` | Both motors to neutral / end the menu and save the run |
| Laptop | `python pi_tool.py fetch` | Brings the run back and prints the report |

Ctrl+B then 0, 1 or 2 changes tmux window. Ctrl+B then D leaves it all running; `bash cart.sh attach` goes back.

Where it stands, by the logs in this folder: `gps_check.py` ran on the real receiver on Nov 23 (run
`G123bar`), and the hub ran on the Pi 3 with the real receiver through Starlink the same evening (run
`link2`). The one-Pi layout (motor menu, both controllers over USB, the side check, and a Pi 5's own 5 V
reading) was tested on Dec 2 on simulated Pi 3 and Pi 5 PWM with simulated controllers only. The charger readout and
the controller reader have no log here from real hardware yet. Dec 3 is the run that closes those.

## 1. Tonight, no hardware (10 minutes)

1. Open PowerShell in this folder:
   `cd "$HOME\OneDrive\Desktop\Fall Semester 2026\Senior Design\Telemetry"`
2. `python --version` should say 3.8 or newer. Then `pip install pyserial matplotlib`.
3. GPS check on the saved log. It plays 7 minutes of Nov 11 in 45 seconds:
   `python gps_check.py --port logs\heading_20261111_233350.log --replay-speed 10`
   Within 10 seconds the heading reads LOCKED and the checks turn to PASS. About 15 seconds in, type
   `b1 10s` and press Enter. It counts down, beeps and adds a result row. Then type `q`.
4. Hub and map on the saved log, in two PowerShell windows:
   `python home_base.py` (allow it through the firewall when Windows asks), then open http://localhost:8080
   `python nemo_hub.py --port logs\heading_20261111_233350.log --replay-speed 5`
   The map shows the Nov 11 position and heading. `q` ends the hub.
5. If a screen comes out garbled, add `--plain`. If anything errors, copy the text for the new chat.

## 2. Monday 9:00, setup

1. Antennas on the mount. Tape the spacing center to center, photograph the tape, and note which side
   the Master antenna is on.
2. Laptop clock: Settings, Time and language, Sync now.
3. Close UPrecise. It holds the COM port.
4. Have the reference point's coordinates and the painted line's bearing from aerial imagery, with the
   source and its stated accuracy.

## 3. GPS tests with gps_check.py (9:45 to 10:55)

Start the program first and plug the receiver in second, so the fix time counts from power-on.

```
python gps_check.py --name G123 --tape 19in --ref LAT,LON
```

Give `--tape` the spacing you measured. Leave `--ref` out if the coordinates are not ready. The report
takes them later.

| Test | Type | What happens | Pass line |
|---|---|---|---|
| G1 | nothing | Plug in. The row "start 1" shows the time to first fix and to heading lock | Fix under 60 s |
| G2 | `ref` | 15 minute countdown, then a beep. Master antenna over the point, hands off | 2DRMS about the point at or under 5 m |
| G3 | `b1`, turn, `b2`, turn, `b3`, turn, `b4` | 2 minutes each, then a beep. The log is marked "move" for you while you turn | Scatter at or under 0.5 degrees, quarter turns 90 within 2, locked 95% of the time, spacing within 1 cm of the tape |
| End | `q` | Summary on screen and in `summary.txt` in the run folder | |

G4 is its own run:

```
python gps_check.py --name G4
```

`c1` (30 seconds, beep), roll to the next corner, `c2`, `c3`, `c4`. Then `lap1`, `lap2`, `lap3` at the
start of each lap, `stop` after the last, and `q`. Each lap row shows "offset", which is course minus
receiver heading. Laps within 2 degrees of each other is the pass line. Put that offset in
`nemo_config.json` as `heading_offset_deg`. The corner rows give the coordinates for `route.csv`: one
`lat,lon` per line, with the first corner repeated at the end.

After each run, for the full numbers and the figures:

```
python nemo_report.py "logs\run_<time>_G123" --ref LAT,LON --bearings b1=..,b2=..,b3=..,b4=..
python nemo_report.py "logs\run_<time>_G4" --route route.csv
```

G1 needs five timed starts over the two days. Unplug the receiver at least 30 minutes before each one.
Either leave the program running through the off time, which logs it, or start the program fresh before
plugging in and write down when you unplugged.

Any other name works too: `north 3` holds a test called north for 3 minutes, `north 45s` for 45 seconds,
and `north` alone runs until `stop`.

## 4. Hub shakedown before 10:55 (5 minutes, on the laptop)

1. `python home_base.py`, then open http://localhost:8080
2. `python nemo_hub.py --name shakedown`
3. Look for three things: the GPS block shows the fix and a LOCKED heading, the map shows the cart, and
   pressing Ping on the page gets an answer.
4. `q`.

## 5. I1 at 11:40, cart to home base through Starlink

1. Cart computer on the Starlink Wi-Fi. Home-base laptop on a phone hotspot.
2. Both logged in to the same Tailscale account (see step 6).
3. Home base: `python home_base.py`, then `tailscale ip -4` to read its 100.x address.
4. Cart: `python nemo_hub.py --host 100.x.y.z --name I1`, then plug the receiver in. That start is G1 run 2.
5. Leave it running for the full 60 minutes. The L2 and L3 steps are in the Starlink section of the plan.

## 6. The Pi and the link test

The full run sheet, with goals, pass lines and every step ("Pi and GPS Link Test, Run Sheet"), is kept
with the team's test notes.

The Pi and the home-base laptop have to be signed in to the same Tailscale account. Sharing the Pi between
accounts is not enough: a shared machine can answer a connection but cannot start one, and the hub starts
every connection (tailscale.com/docs/features/sharing). The quick way is on the laptop: Tailscale icon in
the Windows tray, the account name, Add another account, and sign in with the account the Pi is on.

| Where | Command | What it does |
|---|---|---|
| Laptop | `python pi_tool.py send <user>@<pi address>` | Copies the cart programs to `~/nemo` on the Pi. The address is remembered |
| Laptop | `python home_base.py` | Receives, logs, serves http://localhost:8080. Start it before the check |
| Pi | `python3 pi_check.py --host <laptop Tailscale address>` | Go or no-go: computer, receiver, Starlink, and the path to home base |
| Pi | `tmux new -s hub`, then `python3 nemo_hub.py --host <address> --name link1` | The run. Plug the receiver in after the hub is up |
| Laptop | `python pi_tool.py fetch` | Brings the run folders back into `logs\` and runs the report |

First time on a new Pi: `sudo apt install -y python3-serial tmux`. `pi_check.py` says so if either is missing.
`Ctrl+B` then `D` leaves tmux with the hub still running. `tmux attach -t hub` goes back to it.

G6, the Pi on the cart's 5 V rail for 60 minutes, needs the real cart. On a wall adapter the same run still
counts for the link requirements.

## 7. What the hub reads today

| Data | State | Needs |
|---|---|---|
| Position, speed, course, heading | Built, tested on saved data | Receiver on USB |
| Internet up or down, round-trip time, is this network Starlink | Built, logic tested | Cart computer on the Starlink Wi-Fi |
| Telemetry to home base, commands back (ping, rate, mark) | Built, tested on one machine | Same Tailscale account at both ends |
| Solar watts, bus voltage, charge current, charge stage, energy today | Built, tested on a simulated broadcast. Not yet on the real charger | Instant readout on in VictronConnect, then `nemo_power.py --save KEY` once on the cart computer |
| Battery charge level | Typed in: `soc 87` in the hub or the map's Mark box. Over Bluetooth: experimental, off by default | A trial with `--battery auto`. It blocks the phone app while it reads |
| Motor command (neutral, forward low ...) and commanded current | Built Nov 24, tested on a simulated PWM controller | `nemo_motors.py --hub <cart address>` running on the motor computer |
| Motor current, voltage, power, temperature as measured | Built Nov 24, tested on a simulated controller only | USB cable from a controller, `--vesc-left` / `--vesc-right`, VESC Tool closed |
| Planned route on the map | Built | `route.csv` next to `home_base.py`, one `lat,lon` per line |

The run sheet for the full cart test (solar, batteries, both motors, GPS, Starlink) is `INTEGRATED_TEST.md`.

## 8. If something goes wrong

| Symptom | Fix |
|---|---|
| "pyserial is not installed" | `pip install pyserial` |
| Stays on "Waiting for the receiver" | Use a data cable (a charge-only USB-C cable gives no port). Close UPrecise. Or find the port in Device Manager under Ports and add `--port COM5` |
| "COM5 is not sending NMEA at 230400 baud" | The receiver's USB output is off or at another speed. Turn it on in UPrecise and send SAVECONFIG |
| Heading says NOT LOCKED past 2 minutes | Both antenna cables seated, open sky, antennas rigid and not moving |
| Screen garbled or flickering | Add `--plain` for one line a second |
| Map page is empty | Start `home_base.py` first. Allow Python through the firewall on private and public networks |
| Hub shows "no reply yet" from home base | Run `python3 pi_check.py --host 100.x.y.z` on the Pi. It says which link in the chain is broken |
| "Permission denied" on the port, on the Pi | `sudo usermod -aG dialout $USER`, then log out and back in |

The prompt for a new chat that picks this work up is in `NEW_CHAT_PROMPT.md`.
