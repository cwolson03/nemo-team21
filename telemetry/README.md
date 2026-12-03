# N.E.M.O. telemetry

Cart computer to home base, over Starlink and Tailscale. `TELEMETRY_SCHEMA.md` is the data contract.

Dec 2026 layout: one Raspberry Pi on the cart does everything (the Pi 3 B+ "nemo-pi" for the Dec 3 test;
a Pi 4 or 5 works the same way).

```
CART PI (tmux session "nemo", started by: bash cart.sh start NAME)       HOME BASE (laptop, another network)

UM982 receiver --USB-------------+
Starlink router --Ethernet-------+--> nemo_hub.py --UDP 5005 (Tailscale)--> home_base.py --> map page
Victron charger --Bluetooth------+      |   ^                                  |
motor_menu.sh --PWM GPIO12/19--> VESC   |   +------ commands (ping, rate, mark)+
        |                         |     +--> logs/run_<time>_<name>/
        +--read only by the hub   +--USB (read only)--> nemo_hub.py
logs/motor_menu_<time>.csv

The operator drives the menu over SSH, through Tailscale and Starlink: bash cart.sh attach, then Ctrl+B 1.
```

The Nov 24 layout, with the menu on a second Pi, still works: run `nemo_motors.py --hub <cart Pi>` there.

`INTEGRATED_TEST.md` is the run sheet for the full cart test: setup order, what to write down, what the logs hold.

`nemo_hub.py` replaces `gps_display.py`, `PiGPS.py` and `nav_logger.py` for cart runs. The screen layout is
the one from `gps_display.py`, now showing real data.

`START_HERE.md` is the step-by-step order for a test day. `gps_check.py` tests the receiver by itself.

## Install

Laptop (Windows):

```
pip install pyserial matplotlib
pip install victron_ble          only if the charge controller readout is used
```

Raspberry Pi, once (safe to repeat):

```
cd ~/nemo && bash setup_pi.sh --home <laptop Tailscale address>
```

It installs `python3-serial`, `python3-venv` and `tmux`, makes `~/nemo-env` with `victron_ble` and
`aiobmsble`, adds you to `dialout`, sets the time zone, unblocks Bluetooth, stops ModemManager, checks the
motor PWM, and stores the home-base address and the controllers' USB ports in `nemo_config.json`. Each step
says what it changed. On a Pi without the PWM overlay it offers to add
`dtoverlay=pwm-2chan,pin=12,func=4,pin2=19,func2=2` to `config.txt`, and on a Pi 2, 3 or 4 to turn analog
audio off (it uses the same PWM hardware). Both need a reboot.

The motor menu drives the same two pins on every board: GPIO12 (pin 32) left, GPIO19 (pin 35) right. A
Pi 5 drives them from PWM0 channels 0 and 3; a Pi 3 or 4 from PWM0 and PWM1, channels 0 and 1. The menu,
the hub and the scripts pick the right ones from the board.

Copy the cart programs to the Pi from PowerShell, in this folder: `python pi_tool.py send pi@<pi address>`.
They land in `~/nemo`. `python pi_tool.py fetch` brings the Pi's run folders back and runs the report.

Every day on the Pi:

```
bash cart.sh check          go or no-go: computer, receiver, motors, charger, Starlink, home base
bash cart.sh start NAME     hub (window 0), motor menu (window 1), shell (window 2), in tmux
bash cart.sh attach         back into the session after Ctrl+B D or a dropped SSH window
bash cart.sh neutral        both motors to neutral now, from any SSH window
bash cart.sh stop           motors neutral, menu ended, hub run ended and saved
bash cart.sh status         the hub panel and the menu, without attaching
```

## Run

The receiver by itself (the navigation tests G1 to G4):

```
python gps_check.py --name G123 --tape 19in      start it BEFORE plugging the receiver in
```

One screen: what the receiver reports, five checks that turn to PASS by themselves, and the test that is
running. Type a test name from the plan (`ref`, `b1` to `b4`, `c1` to `c4`, `lap1` to `lap3`) and it
times the hold, beeps, marks the log and shows the result. `python gps_check.py --help` lists the rest.
It writes the same run folder as the hub, so `nemo_report.py` reads it.

Everything on one laptop (bench, or a shakedown before the cart run):

```
python home_base.py                       terminal 1, then open http://localhost:8080
python nemo_hub.py --name G1              terminal 2, start it BEFORE plugging the receiver in
```

Cart and home base on different networks:

```
python home_base.py                                        on the home-base laptop
python nemo_hub.py --host <home-base Tailscale address> --name I1      on the cart
```

`tailscale ip -4` prints a machine's Tailscale address. Both machines have to be logged in to the same
Tailscale account. A machine shared from another account can answer a connection but cannot start one,
and the hub starts every connection.
On the Pi, start the hub inside `tmux` so it keeps running if the SSH session drops.

While the hub runs, type a label and press Enter to mark the log. Type `move` before moving or turning
the cart and the position name once it is at rest again. `q` ends the run and prints a summary.

No hardware at hand: `python nemo_hub.py --port logs/<run>/receiver.log --replay-speed 5` plays a saved log back.

## After a run

```
python nemo_report.py logs/run_<time>_<name>
```

prints the numbers and writes `report/report.txt` and PNG figures into the run folder. Options:

| Option | Use |
|---|---|
| `--ref LAT,LON` | Known coordinates of the point the master antenna stood over (mark it `ref`) |
| `--bearings N=12.5,E=102.5` | True bearing the cart pointed along at each mark |
| `--heading-offset D` | Degrees added to the receiver heading to get the cart's forward direction |
| `--route route.csv` | Planned route, one `lat,lon` per line. The same file next to `home_base.py` shows on the map |
| `--home rx_*.jsonl --cmd cmd_*.jsonl` | Home-base logs, when they were written on another computer |
| `--motors motors_*.csv` | The watcher's log from the motor computer. Found by itself when it sits in `logs/` |

Motor numbers in the report come from the first place that has them: the hub's own log, a watcher log
(`motors_*.csv`), or the reports the watcher sent straight to home base. Each motor sample is lined up with
the hub's solar power, charge current and bus voltage for the same second.

## Replay, for a room with no sky

```
python replay_run.py logs/rx_2026-11-24.jsonl --from 11:40 --speed 20      then open http://localhost:8090
```

The same map page, fed with the logged records at 20 times real speed. The header shows REPLAY, the date
and the clock time being played. Nothing is logged and nothing is sent to the cart. A home-base log
(`rx_*.jsonl`) holds the cart's records and any motor reports that reached the laptop. A run folder holds
only what the cart sent.

## Settings

Copy `nemo_config.example.json` to `nemo_config.json` for values that stay the same between runs: the
home-base address, the heading offset, and the charge controller's Bluetooth address and key. Keep
`nemo_config.json` out of any shared or public repository, because it holds the charger key.

Charger readout: in VictronConnect open the charger, then the gear icon, the three-dot menu and Product
info. Turn on "Instant readout via Bluetooth", press Show, and copy the encryption key (the MAC address is
optional). Then close VictronConnect: the charger may stop broadcasting while an app is connected.

```
python nemo_power.py --scan            lists the chargers and batteries this computer can hear
python nemo_power.py --save KEY        stores the key in nemo_config.json and prints the first reading
```

On the Pi use `~/nemo-env/bin/python` for both commands and for the hub, because that is where
`victron_ble` is installed. The hub reads the key from `nemo_config.json` by itself.

Battery charge level: type `soc 87` in the hub (or in the Mark box on the map page) to record a level read
off the Epoch app. It shows as "typed". `--battery auto` reads supported batteries over Bluetooth instead,
but the phone app cannot connect to a battery while the hub is reading it. Unproven on the Epoch C48100A.

Motors, one Pi (Dec 2026): the hub reads the menu's PWM outputs by itself whenever the Pi's header PWM
controller is on (`motor_pwm` in `nemo_config.json`: auto, on or off). With USB cables from the
controllers, `python3 nemo_motors.py --find-vesc` stores both ports (stable `/dev/serial/by-id` names) and
the hub reads each controller's measured current, voltage, power, temperature and fault code. Which cable is
which is checked by the hub during turn left and turn right: the motor at neutral must not draw current. If
it does, the hub swaps the readings back, writes it in `events.log` and the panel says "L/R swapped back".
`swap` typed in the hub, or `python3 nemo_motors.py --swap-vesc`, swaps them by hand.

A Pi 5 also measures its own 5 V input. The hub logs it every 2 s (`v5_in`), the map's computer tile shows
it, and the report gives the range with an ER9 line. A Pi 3 has no such reading: its under-voltage flag is
logged, and the rail itself needs the meter.

Motors, two computers (Nov 24 layout): on the computer that runs the motor menu, `python3 nemo_motors.py --hub <cart computer address>`.
It reads the PWM outputs once a second and reports the command. It never writes to them. With a USB cable
from a controller, `--vesc-left PORT` and `--vesc-right PORT` add the measured current, voltage and power
(on the motor computer, or on the hub with the same two options). `python3 nemo_motors.py --list` shows
what is connected. VESC Tool cannot be connected to the same controller at the same time. A port that
belongs to a USB serial adapter (the GPS receiver is one) is refused.

When the motor computer cannot reach the cart computer but can reach the home-base laptop (both on one
phone hotspot, say), send the report straight to the map: `--hub <laptop Wi-Fi address>:5005`. It then
shows on the Motors tile and is logged at home base, but it is not in the cart's record and does not
cross Starlink.

Heading offset: the receiver reports the direction from the Master antenna to the Slave antenna. With the
antennas across the cart that is 90 degrees off the direction of travel. Roll the cart straight ahead
for 20 m, run the report, and use the "implied offset" it prints.

## Things that bite

1. Windows asks to allow Python through the firewall the first time `home_base.py` runs. Allow it on
   private and public networks, or nothing arrives.
2. Set the home-base laptop's clock to network time (Settings, Time and language, Sync now). The
   telemetry delay figure is the laptop clock minus GNSS time.
3. The Pi has no clock battery. Bring Starlink up before starting a run so its clock is set.
4. Time to first fix is counted from the moment the receiver's port appears. Start the hub first, then
   plug the receiver in. Leave the receiver unplugged at least 30 minutes before each timed start.
5. A heading is only shown while the receiver reports a fixed solution. "NOT LOCKED" means keep both
   antennas still under open sky. It normally locks within a minute of the first fix.
6. Motor currents on the map are the commanded values from the motor menu unless a controller is read
   over USB (`--vesc-left`, `--vesc-right`). The map says which. One program per controller: VESC Tool
   or the reader, not both.
7. One hub per computer. A second hub is refused the receiver's port and says so on its GPS line.
8. Run the motor menu inside tmux (`bash cart.sh start` does). In tmux a dropped SSH window leaves the
   motors on their command. Outside tmux a dropped SSH window ends the menu and the motors go to neutral.
9. Stop the menu with key 0 or 5, Ctrl+C, or `bash cart.sh neutral`. Never `kill -9` it: that skips its
   cleanup and leaves the last pulse width running. The battery switch is the stop that always works.

## Files

| File | Runs on | Purpose |
|---|---|---|
| `START_HERE.md` | | The order of work for a test day, with the commands |
| `gps_check.py` | laptop | The receiver by itself: live checks and the timed navigation tests |
| `nemo_hub.py` | cart | Main program: reads, displays, logs, sends, answers commands |
| `nemo_gnss.py` | cart | UM982 serial port, NMEA and UNIHEADINGA parsing |
| `nemo_link.py` | cart | Internet and Starlink reachability check |
| `nemo_power.py` | cart | Victron charge controller broadcast, key setup, and an experimental battery reader |
| `nemo_motors.py` | motor computer, cart | Read-only motor watcher (PWM outputs, optional VESC over USB), the hub's listener, `--find-vesc`, `--swap-vesc` |
| `motor_menu.sh` | cart Pi | Evan's motor menu as a file, for a Pi 3, 4 or 5: keys 0 to 5, logs each command to `logs/motor_menu_<time>.csv` |
| `setup_pi.sh` | cart Pi | One-time setup, safe to repeat |
| `cart.sh` | cart Pi | Starts, shows and stops the hub and the menu in one tmux session |
| `INTEGRATED_TEST.md` | | Run sheet for the full cart test |
| `replay_run.py` | laptop | Plays a logged run back on the map page, labeled as a replay |
| `nemo_console.py` | cart | The terminal panel |
| `nemo_report.py` | anywhere | Turns a run folder into numbers and figures |
| `pi_check.py` | cart | Go or no-go before a link run: computer, receiver, Starlink, path to home base |
| `pi_tool.py` | laptop | Copies the cart programs to the Pi, brings its logs back |
| `home_base.py` | home base | UDP receiver, logs, map page, command sender |
| `index.html`, `vendor/` | browser | Map, track, tiles for navigation, power, link and commands |
| `TELEMETRY_SCHEMA.md` | | The record format |
| `heading_quicklook.py`, `nav_logger.py`, `boat_sim.py` | | Earlier tools, still working, not needed for cart runs |
