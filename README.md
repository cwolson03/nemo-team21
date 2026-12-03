# N.E.M.O. (Team 21): cart telemetry, GPS and test code

Code and drawings for the Power and Communication team's final integration cart, University of Kentucky
EE 490/491 Senior Design, 2026. This repository is the code appendix of our Final Design Report
(Section 11.6).

The cart carries the whole power and communication system: two 48 V batteries, four solar panels, both
motors over a water tote, a Starlink dish, a Holybro H-RTK UM982 GPS receiver with two antennas, and one
Raspberry Pi that runs the GPS, the telemetry and the motor control. The Pi sends one telemetry record a
second through Starlink and a Tailscale tunnel to a home-base laptop, which logs it and shows it on a map.

## What is here

| Path | What it is |
|---|---|
| `telemetry/START_HERE.md` | Read first: how to run the tests and the cart, in order |
| `telemetry/README.md` | Every program and option in detail |
| `telemetry/TELEMETRY_SCHEMA.md` | The telemetry interface document (v1.3): UDP port 5005, one JSON object per datagram, at most 1,200 bytes, every field with its unit and source, the commands |
| `telemetry/nemo_hub.py` | The cart hub. Reads the UM982, checks the link, reads the charge controller and the motors, logs everything, sends one record a second, answers commands from home base |
| `telemetry/nemo_gnss.py`, `nemo_link.py`, `nemo_power.py`, `nemo_motors.py`, `nemo_console.py` | The hub's parts: NMEA and UNIHEADINGA parsing, link checks, Victron Bluetooth readout, VESC and PWM readout, the screen |
| `telemetry/home_base.py`, `index.html`, `vendor/` | Home base: receives and logs the records, serves the map at http://localhost:8080, sends commands (ping, rate, mark) |
| `telemetry/motor_menu.sh` | The propulsion subsystem's motor menu: hardware PWM to both VESC PPM inputs on GPIO12 (pin 32) and GPIO19 (pin 35), 50 Hz, 1,500 us neutral |
| `telemetry/cart.sh`, `setup_pi.sh`, `pi_check.py`, `pi_tool.py` | One-time Pi setup, go/no-go check, start and stop the hub and the motor menu in tmux, copy files and fetch runs |
| `telemetry/gps_check.py` | GPS tests G1 to G4: time to first fix, position against a known point, heading, moving loop |
| `telemetry/nemo_report.py` | Turns any run folder into the numbers and figures used in the report |
| `telemetry/heading_quicklook.py`, `replay_run.py` | Quick heading check; play a logged run back on the map |
| `telemetry/boat_sim.py`, `telemetry_common.py`, `nav_logger.py` | Simulator and the September versions, kept for reference |
| `telemetry/ARCHITECTURE.md`, `INTEGRATED_TEST.md` | The September design notes and the November integrated test run sheet |
| `drawings/NEMO_Cart_Drawings_RevD.pdf` | Five-sheet drawing set of the cart (Rev D, Oct 13). As built it differs: no AIS antenna or transponder, no printed electronics boxes, batteries crosswise at each end of the bottom shelf, GPS antennas 22.5 in apart |
| `results/2026-11-23_bar_test/` | Report and figures from the November 23 GPS bar test (G1 to G3) |

## Quick start

On a laptop with Python 3.8 or newer:

```
pip install pyserial matplotlib
python telemetry/home_base.py          # then open http://localhost:8080
python telemetry/nemo_hub.py           # with the UM982 on a USB port
```

The Pi setup, the motor menu and the full test procedures are in `telemetry/START_HERE.md`.

## Not included

Passwords, keys, network addresses and the raw test logs are not in this repository. Access to the cart
Pi and the Tailscale network is handed over separately. `nemo_config.example.json` shows the settings file
format; the real one stays on each machine.
