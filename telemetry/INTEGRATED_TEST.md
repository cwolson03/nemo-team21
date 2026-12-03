# Integrated test run sheet, Tue Nov 24

Everything on the cart at once: solar charging, both batteries on the bus, both motors in the tote, the
battery powering the Pi, GPS, Starlink, and the map at home base. One run of about 75 minutes.

The 4:00 PM room has no sky, so the recordings from this run are the demonstration. Section 5 is the
shot list.

Today's layout, set at 11:10 AM:

- The cart Pi is on Starlink by Ethernet. It sends GPS, link and power status to the laptop through
  Starlink and Tailscale.
- Evan's Pi (the motor computer) is on Evan's phone hotspot. It cannot reach the cart Pi.
- The home-base laptop joins Evan's hotspot. The motor watcher sends its report straight to the laptop
  over the hotspot. It does not go through the hub or Starlink.
- One USB cable runs from a motor controller to Evan's Pi, so the watcher reads that controller's
  measured current, voltage, power and temperature.

What this run can close, if it goes clean:

| Requirement | What closes it | Where the number comes from |
|---|---|---|
| ER12, position through Starlink at least hourly | Hub running 60 min or more with no gap over 3,600 s | Report, "Telemetry at home base" |
| ER17, speed, direction and status logged at both ends | Power status present in the home-base records | Report, "Fields present" |
| ER9, regulated rails | 12 V rail 11.4 to 12.6 V, 5 V rail 4.75 to 5.25 V on the meter with both motors running. Pi under-voltage flag clear | Multimeter. Report, "Cart computer" |
| ER20, both motors one hour in water | Both motors at one current for 60 min, no fault, no shutdown | Report, "Motors, by command", plus the video |
| ER10, batteries share the current | Each battery carries 40 to 60% | Epoch app, both batteries, during the run |
| ER11, both batteries charge through the MPPT | Both batteries take charge with the motors off | Epoch app plus the charger readout |
| ER2, solar power | Measured W, panels flat on the cart. State the number against the requirement | Report, "Power" |
| ER16, first fix under 60 s | Timed start 3 of 5 | Hub screen, "First fix" |
| ER15, latency under 10 s | Repeat of Nov 23 on the real cart | Report |

It does not close ER13 (charge level within 5%): with solar on and about 2 A per motor the bank barely
moves. It does not close ER7 or ER14: the menu has two setpoints, 1.90 A and 2.25 A.

## 1. Before anything is powered

1. Dry ground. A sheet between the tote and the shelves. Wheels chocked, both mast pins in, busbar covers on.
2. One person commands the motors. One person stands at the battery power buttons as the stop.
3. Batteries connected to the charger before the solar string. String disconnected first at the end.
4. Laptop and phone clocks on network time.
5. The GPS receiver stays unplugged until step 8. Write down when it was last unplugged.

## 2. Setup, in this order

| # | Where | Command | Expect |
|---|---|---|---|
| 1 | Laptop | Join Evan's hotspot. Then `ipconfig` | Under the Wi-Fi adapter, the IPv4 address. That is the address the watcher sends to. Not the 100.x one |
| 2 | Laptop, PowerShell in `Telemetry` | `python pi_tool.py send` | "Copied". The Pi is remembered from yesterday |
| 3 | Laptop | `python home_base.py`, open http://localhost:8080, press Ctrl+F5 | The page shows a Motors tile under Power |
| 4 | Laptop | `tailscale ip -4` | The laptop's Tailscale address |
| 5 | Cart Pi, once | `python3 -m venv --system-site-packages ~/nemo-env` then `~/nemo-env/bin/pip install victron_ble aiobmsble` | Installs without errors. Needs Starlink up |
| 6 | Cart Pi | `tmux ls`. If anything is listed, `tmux kill-server` | No old hub left running |
| 7 | Cart Pi | `cd ~/nemo` then `~/nemo-env/bin/python nemo_power.py --save KEY` | "CHARGER OK   solar ... W   bus ... V". KEY is the 32 characters from Leah |
| 8 | Cart Pi | `python3 pi_check.py --host <Tailscale address>`, then `tmux new -s hub`, then `~/nemo-env/bin/python nemo_hub.py --host <Tailscale address> --name I2`, and only then plug the receiver in | GO. Then the first fix time on the GPS block and solar watts on the POWER block |
| 9 | Laptop | `scp nemo_motors.py <user>@<motor Pi address>:` | The watcher is on Evan's Pi |
| 10 | Motor Pi | USB cable from one controller, motors at neutral, VESC Tool closed. Then `python3 nemo_motors.py --list` | One port marked "looks like a VESC", usually /dev/ttyACM0 |
| 11 | Motor Pi, its own terminal | `python3 nemo_motors.py --hub <address from step 1>:5005 --vesc-left /dev/ttyACM0` | One line a second. The map's Motors tile comes alive |
| 12 | Motor Pi, other terminal | The motor menu, as usual | The watcher line and the Motors tile change to "neutral" |

Notes on the steps:

- Step 7 with the address as well: `--save AA:BB:CC:DD:EE:FF@KEY`. Without it any charger the key opens
  is accepted, which is fine with one charger. `nemo_power.py --scan` lists what the Pi can hear. If it
  says "NO CHARGER READING" it prints the reason: usually VictronConnect still open on a phone, instant
  readout off, or a typo in the key.
- Step 8 has to use `~/nemo-env/bin/python` for the hub. With plain `python3` the Solar line says the
  library is not installed. Everything else still works.
- Step 11: `--vesc-right` if the cable is on the right controller. Left is the motor on GPIO12 in the
  menu, right is GPIO19. If `python3 -c "import serial"` fails first: `sudo apt install -y python3-serial`.
- Step 11, check the controller reading before trusting it. It has never been run on a real controller:
  1. Its voltage matches the bus voltage on the hub's POWER block within about half a volt.
  2. At neutral it reads 0.00 A and a temperature near the air temperature.
  If either is off, stop the watcher with Ctrl+C, start it again without `--vesc-left`, and take the
  measured numbers from VESC Tool.
- The Motors tile stays grey 10 s after step 11: Windows Firewall is blocking Python on a Public network
  (allow it), or the hotspot keeps its clients apart. The watcher still logs everything on Evan's Pi to
  `logs/motors_<time>.csv`. Type `high`, `low`, `left`, `right`, `neutral` in the Mark box as Evan presses
  the keys, and copy the log over afterwards (section 6).
- The watcher only reads. It cannot move a motor. Stopping or restarting it does not touch the menu.
- Heading arrow: the real cart has no measured mounting offset yet. Leave `--heading-offset` out and say
  the arrow shows the antenna bar, or roll the cart 20 m straight first and use the report's offset.

## 3. The run

Leave the hub running the whole time. Marks go in the Mark box on the map page or on the hub's keyboard.

| Minute | Motors (Evan) | Type | Everyone else |
|---|---|---|---|
| 0 to 5 | Neutral | `baseline` | Nicholas: screenshot both batteries in the Epoch app (percent, Ah, amps, volts), then type `soc NN`. Leah: sky and panel state. Air temperature. Meter on the 12 V and 5 V rails |
| 5 to 65 | Forward high, key 2, both motors at 2.25 A. Do not change it for the full hour | nothing, the watcher reports it | At minutes 5, 35 and 65: rails on the meter, current in each battery from the app |
| 20 | no change | | Home base: press Ping 20 times, then Every 10 s, wait a minute, Report every 1 s, then one Mark |
| 65 to 68 | Forward low, key 1 | | |
| 68 to 72 | Turn left, key 3, then turn right, key 4, about 2 min each | | Video and screen recording, section 5 |
| 72 to 75 | Neutral, key 0 | `shade` | Leah covers one panel fully for 2 min, then uncovers it |
| End | Key 5, end program | `soc NN` | Epoch screenshots again. `q` in the hub. Ctrl+C in the watcher |

After `q`: switch the Pi off and on once from the cart rail, and check it boots and Tailscale comes back.
That is the power cycle for ER9.

The report looks for the longest stretch with both motors at one unchanged command. A key press in the
middle of the hour splits it. Short on time: the 60 minutes are the part that matters. Drop the shade
step, keep the turns.

## 4. What to write down by hand

The hub logs solar, bus voltage, charge current, GPS and link once a second. The watcher logs the motor
command and one controller's readings. These are the numbers neither can see:

| Reading | Who | When | Pass line |
|---|---|---|---|
| 12 V rail and 5 V rail on the meter | Nicholas | Minutes 5, 35, 65, motors running | 11.4 to 12.6 V and 4.75 to 5.25 V |
| Current in battery 1 and battery 2 | Nicholas | Baseline (charging), minutes 5, 35, 65 | Each battery 40 to 60% of the total |
| Percent and Ah, each battery | Nicholas | Start and end, screenshots | For the record. Type `soc NN` each time |
| Did both props turn the whole hour | Evan | Minutes 5, 35, 65, and at any stop | Only one controller is read. The other motor rests on this and the video |
| Sky, panels flat or tilted, anything shading them | Leah | Start, and when it changes | For the record |
| Air temperature | Anyone | Start | At or below 32 F it counts toward the cold side of ER4 |
| Time the receiver was last unplugged, time it was plugged in | Cody | Step 8 | Off 30 min or more for a timed start |

## 5. Recordings. These are the demonstration

1. Screen recording of the map page, three short clips. On Windows: Win+Shift+R (Snipping Tool) or
   Win+Alt+R with the browser in front (Game Bar). Record these moments:
   - Evan presses key 2: the Motors tile goes from neutral to forward high and the measured amps rise.
   - The turns at minute 68: left motor drops to zero, then the right one.
   - The shade step: Solar input falls and comes back.
2. One continuous phone take, 60 to 90 s: batteries on, meter on the 5 V rail, both props turning in the
   tote, pan up the cart past the panels and antennas, end on the laptop with the map page and the hub
   screen. One take ties the screen to the hardware.
3. Stills: the whole cart, the antennas with the tape measure across them, the panels deployed, the tote
   with both motors, the open electronics, the Starlink dish, the hub screen, the map page with the
   Power and Motors tiles filled. Deck slides 37 and 42 still need the first two.
4. For the room, the logged run can also be played back on the map page:
   `python replay_run.py logs\rx_2026-11-24.jsonl --from 11:40 --speed 20`, then http://localhost:8090.
   Use the laptop-clock time the run started. The header says REPLAY with the date and the time being
   played. `--from` at the minute of the turns with `--speed 5` shows the motor steps slowly.

## 6. After the run

On the laptop, in `Telemetry`:

```
python pi_tool.py fetch
```

It brings the run folder into `logs\` and prints the report. The sections to read:

- "Time to first fix": the timed start.
- "Power": solar lowest, mean, highest, energy, bus voltage range, charge current.
- "Batteries": the typed charge levels with their times.
- "Motors, by command": time in each command, measured amps and watts for the controller that was read,
  and the mean solar power, charge current and bus voltage during that command. Under it: the longest
  stretch with both motors at one unchanged command, the measured current over it, the controller
  temperature range and any fault codes.
- "Telemetry at home base": records sent and received, longest gap, delay, and which fields were present.
- "Checks": ER12, ER15, ER17, ER20, ER21. ER20 gets a PASS only when both controllers were read for the
  hour. With one cable it prints the facts and leaves the verdict blank.

The motor numbers come from the watcher's reports in the laptop's own log. If the Motors tile never came
alive, copy the watcher's log from Evan's Pi into `logs\` and run the report again. It finds the file:

```
scp <user>@<motor Pi address>:logs/motors_*.csv logs\
python nemo_report.py logs\run_<time>_I2
```

## 7. Sentences for the talk, to fill in from the report

1. "On Nov 24 every subsystem ran together on the cart for __ minutes: solar charging, both batteries on
   the bus, both motors in water, GPS, Starlink and the map at home base."
2. "Flat on the cart under a __ sky the panels gave __ W on average and __ W at best, __ Wh over the run."
3. "With both motors running the bus stayed between __ and __ V and the charger was still putting __ A
   into it."
4. "The 12 V rail read __ V and the 5 V rail __ V with every load on. The Pi's under-voltage flag stayed
   clear for all __ seconds."
5. "Battery 1 carried __% of the current and battery 2 __%."
6. "Both motors were commanded at 2.25 A for __ minutes without a break. The left controller measured
   __ A and __ W in over that time with no fault code, and its temperature went from __ to __ C."
7. "Position reached home base through Starlink for __ minutes. __ of __ records arrived and the longest
   gap was __ s. The limit is 3,600 s."
8. "Each record through Starlink carried speed, heading, fix, link, solar power and bus voltage."
9. "First fix came __ s after power-on, the third of five timed starts."
10. "The motor computer read the command it was sending and the controller's own current, and the map
    showed both next to the solar and battery readings. Today those motor readings reached the laptop
    over a phone hotspot, because the motor computer is not on the cart's network yet."

## 8. What not to claim

- Motor data through Starlink. Today it came over the hotspot.
- A measured current for the motor whose controller was not read. That one is commanded, plus what was
  seen and filmed.
- A battery charge level measured by the system. `soc NN` is a reading from the Epoch app, typed in. The
  map labels it that way.
- Motors controlled from home base. Home base shows the command. It does not send it.
- ER13, ER7 or ER14 from this run.
- ER2 met against 300 W or 500 W if the flat reading is under it. Give the number and the sun angle
  (about 31 degrees at noon on Nov 24 in Lexington).

## 9. Other ways to wire it, not for today

- Controller into the cart Pi: `--vesc-left /dev/ttyACM0` on `nemo_hub.py` puts the measured motor values
  in the cart's own record, through Starlink. Not chosen today because the reader has never run on a real
  controller and the hub has to stay clean for the hour.
- Motor computer on the cart's network (the Starlink router's Wi-Fi or an Ethernet port):
  `python3 nemo_motors.py --hub <cart Pi address>` with no port number. The motor report then rides in the
  cart's record. This is the layout to aim for.
- Batteries over Bluetooth: `~/nemo-env/bin/python nemo_power.py --scan` on the cart Pi with the Epoch
  app closed. If it prints a "Battery" line, the hub can read it with `--battery auto`. The app cannot
  connect to a battery while the hub reads it, so agree with Nicholas first.

## 10. Proven before today, and not

- Run on this laptop's copy of the Nov 23 log and on a made-up 67 minute run in today's layout, with a
  simulated charger broadcast, a simulated PWM controller stepped through the menu's five commands and a
  simulated VESC: the hub, the map page's data, the watcher sending straight to home base, the report
  with its motor section and its 60 minute checks, the replay, the charger setup and every failure message.
- Not yet run on the real charger, on the Pi's Bluetooth, on Evan's Pi, or on a real VESC.
- The one-program-per-port lock is new. If the hub's GPS line says the port is held by another program,
  a second hub or `gps_check.py` is running: `tmux ls`, then close the old one.
