#!/usr/bin/env bash
# One-time setup of the cart Pi (3, 4 or 5) for the N.E.M.O. hub and the motor menu. Safe to run again.
#
#     cd ~/nemo && bash setup_pi.sh
#
# Each step checks first and only changes what is missing:
#   1. python3-serial, python3-venv and tmux from apt (needs the internet, so Starlink up first)
#   2. ~/nemo-env with victron_ble and aiobmsble, the charger and battery readers
#   3. you in the dialout group, for the serial ports (log out and back in after)
#   4. time zone America/New_York, so the logs match the laptop
#   5. Bluetooth unblocked
#   6. ModemManager stopped and disabled: it probes the motor controllers' USB ports
#   7. the motor menu's PWM: GPIO12 and GPIO19. If the controller is off it offers the config.txt line,
#      and on a Pi 2, 3 or 4 it offers to turn analog audio off, because audio uses the same PWM hardware
#   8. the home-base laptop's Tailscale address in nemo_config.json
#   9. the motor controllers' USB ports in nemo_config.json (nemo_motors.py --find-vesc)
#  10. the charger key in nemo_config.json (nemo_power.py --save KEY)
# It never turns Wi-Fi off and never changes Tailscale.
set -u
cd "$(dirname "$(readlink -f "$0")")" || exit 1
here=$(pwd)
venv="$HOME/nemo-env"
problems=0

ok()   { printf '  ok    %s\n' "$*"; }
did()  { printf '  DONE  %s\n' "$*"; }
warn() { printf '  ----  %s\n' "$*"; }
bad()  { printf '  FIX   %s\n' "$*"; problems=$((problems + 1)); }
step() { printf '\n%s\n' "$*"; }
ask()  { local reply; read -r -p "  $1 [y/N] " reply; [[ "$reply" == [yY]* ]]; }

model=$( { tr -d '\0' < /proc/device-tree/model; } 2>/dev/null || echo "unknown computer")
user=${USER:-$(id -un)}
echo "N.E.M.O. cart Pi setup   $(date '+%a %Y-%m-%d %H:%M')"
echo "$model, in $here"
[[ "$model" == *"Raspberry Pi"* ]] || warn "This is not a Raspberry Pi. Everything but the motor menu still works here."

step "1. Packages"
missing=()
for pkg in python3-serial python3-venv tmux; do
  dpkg -s "$pkg" >/dev/null 2>&1 || missing+=("$pkg")
done
if ((${#missing[@]} == 0)); then
  ok "python3-serial, python3-venv and tmux are installed"
elif sudo apt-get update -qq && sudo apt-get install -y -qq "${missing[@]}"; then
  did "installed ${missing[*]}"
else
  bad "apt could not install ${missing[*]}. Is the internet up? ping -c 2 1.1.1.1"
fi

step "2. Charger and battery readers (~/nemo-env)"
if [[ -x "$venv/bin/python" ]] && "$venv/bin/python" -c "import victron_ble, aiobmsble" 2>/dev/null; then
  ok "victron_ble and aiobmsble are installed in ~/nemo-env"
else
  [[ -x "$venv/bin/python" ]] || python3 -m venv --system-site-packages "$venv"
  if "$venv/bin/pip" install -q victron_ble aiobmsble; then
    did "installed victron_ble and aiobmsble in ~/nemo-env"
  else
    bad "pip could not install victron_ble. Is the internet up?"
  fi
fi

step "3. Serial port access"
if id -nG "$user" | tr ' ' '\n' | grep -qx dialout; then
  ok "$user is in the dialout group"
else
  sudo usermod -aG dialout "$user" && did "added $user to dialout. Log out and back in (or reboot) before the hub runs"
fi

step "4. Time zone"
zone=$(timedatectl show -p Timezone --value 2>/dev/null || echo unknown)
if [[ "$zone" == America/New_York ]]; then
  ok "time zone is America/New_York"
else
  sudo timedatectl set-timezone America/New_York && did "time zone changed from $zone to America/New_York"
fi
if [[ "$(timedatectl show -p NTPSynchronized --value 2>/dev/null)" == yes ]]; then
  ok "clock is set from the network"
else
  warn "clock is not set from the network yet. It sets itself a minute after the internet is up"
fi

step "5. Bluetooth"
if ! compgen -G "/sys/class/bluetooth/hci*" >/dev/null; then
  bad "no Bluetooth adapter found"
elif rfkill list bluetooth 2>/dev/null | grep -q "blocked: yes"; then
  sudo rfkill unblock bluetooth && did "Bluetooth unblocked"
else
  ok "Bluetooth adapter present and not blocked"
fi

step "6. ModemManager"
if systemctl is-active --quiet ModemManager 2>/dev/null || systemctl is-enabled --quiet ModemManager 2>/dev/null; then
  sudo systemctl disable --now ModemManager >/dev/null 2>&1 && did "ModemManager stopped and disabled (undo: sudo systemctl enable --now ModemManager)"
else
  ok "ModemManager is not running"
fi

step "7. Motor PWM (GPIO12 left, GPIO19 right)"
if [[ "$model" == *"Raspberry Pi 5"* ]]; then
  controller=1f00098000.pwm; pairs=("12 a0 PWM0_CHAN0" "19 a3 PWM0_CHAN3"); audio_shared=0
  channels="PWM0 channels 0 and 3"
else
  controller=20c000.pwm; pairs=("12 a0 PWM0" "19 a5 PWM1|PWM0_1"); audio_shared=1
  channels="PWM0 and PWM1, channels 0 and 1"
fi
chip=""
for candidate in /sys/class/pwm/pwmchip*; do
  [[ "$(readlink -f "$candidate")" == *"$controller"/* ]] && chip=$candidate
done
overlay="dtoverlay=pwm-2chan,pin=12,func=4,pin2=19,func2=2"
config_txt=/boot/firmware/config.txt
[[ -e "$config_txt" ]] || config_txt=/boot/config.txt
if [[ "$model" == *"Raspberry Pi"* ]] && ! command -v pinctrl >/dev/null; then
  if sudo apt-get install -y -qq raspi-utils >/dev/null 2>&1; then did "installed pinctrl (raspi-utils)"; else bad "pinctrl is missing: sudo apt install raspi-utils"; fi
fi
if [[ -n "$chip" ]]; then
  ok "the PWM controller the motor menu drives is enabled ($channels)"
  for pair in "${pairs[@]}"; do
    read -r pin mode want <<< "$pair"
    if pinctrl get "$pin" | grep -Eq "$want"; then
      ok "GPIO$pin is on its PWM function ($(pinctrl get "$pin" | sed 's/.*= //'))"
    elif sudo pinctrl set "$pin" "$mode"; then
      did "GPIO$pin set to PWM (sudo pinctrl set $pin $mode). This lasts until a reboot; bash cart.sh start sets it every time"
    else
      bad "could not set GPIO$pin to PWM"
    fi
  done
elif [[ "$model" != *"Raspberry Pi"* ]]; then
  warn "skipped: the motor menu needs a Raspberry Pi"
elif grep -q "^dtoverlay=pwm" "$config_txt" 2>/dev/null; then
  bad "a PWM overlay is in $config_txt but the controller is not up. Reboot, then run this again. Line found: $(grep '^dtoverlay=pwm' "$config_txt" | head -1)"
else
  bad "the PWM controller is not enabled, so the motor menu cannot start"
  echo "      The line for GPIO12 (left) and GPIO19 (right), $channels on this board, is: $overlay"
  if ask "Add it to the end of $config_txt (a copy is kept as $config_txt.nemo-backup)? A reboot follows."; then
    { [[ -e "$config_txt.nemo-backup" ]] || sudo cp "$config_txt" "$config_txt.nemo-backup"; } &&
      printf '\n[all]\n# N.E.M.O. motor menu: GPIO12 = left motor, GPIO19 = right motor\n%s\n' "$overlay" | sudo tee -a "$config_txt" >/dev/null &&
      did "added. Reboot (sudo reboot) when this script ends, then run it again"
  fi
fi
if ((audio_shared)) && [[ "$model" == *"Raspberry Pi"* ]] && grep -q "^dtparam=audio=on" "$config_txt" 2>/dev/null; then
  warn "analog audio is on in $config_txt. On this board it uses the same PWM hardware as the motors"
  if ask "Turn it off (dtparam=audio=off)? The Pi has no speaker on the cart. Takes effect after a reboot."; then
    { [[ -e "$config_txt.nemo-backup" ]] || sudo cp "$config_txt" "$config_txt.nemo-backup"; } &&
      sudo sed -i 's/^dtparam=audio=on/dtparam=audio=off/' "$config_txt" &&
      did "analog audio off. Reboot (sudo reboot) when this script ends"
  fi
elif ((audio_shared)) && [[ "$model" == *"Raspberry Pi"* ]]; then
  ok "analog audio is not turned on in $config_txt"
fi

step "8. Home-base address"
saved=$(python3 - <<'PY'
import json
try:
    print(json.load(open("nemo_config.json")).get("home_base", ""))
except Exception:
    print("")
PY
)
if [[ -n "$saved" && "$saved" != *x* ]]; then
  ok "home base is $saved (nemo_config.json). To change it: bash setup_pi.sh --home 100.a.b.c"
fi
new_home=""
if [[ "${1:-}" == --home && -n "${2:-}" ]]; then
  new_home=$2
elif [[ -z "$saved" || "$saved" == *x* ]]; then
  read -r -p "  The laptop's Tailscale address (on the laptop: tailscale ip -4), Enter to skip: " new_home
fi
if [[ -n "$new_home" ]]; then
  NEW_HOME="$new_home" python3 - <<'PY'
import json, os
path = "nemo_config.json"
try:
    config = json.load(open(path))
except FileNotFoundError:
    config = {}
config["home_base"] = os.environ["NEW_HOME"].strip()
with open(path, "w") as fh:
    json.dump(config, fh, indent=2)
    fh.write("\n")
PY
  did "home base set to $new_home in nemo_config.json"
elif [[ -z "$saved" || "$saved" == *x* ]]; then
  bad "no home-base address stored. bash setup_pi.sh --home 100.a.b.c"
fi

step "9. Motor controllers on USB"
python3 nemo_motors.py --find-vesc || warn "with the USB cables in and VESC Tool closed, run: python3 nemo_motors.py --find-vesc"

step "10. Charger key"
if python3 -c "import json,re,sys; k=re.sub('[^0-9a-fA-F]','',str(json.load(open('nemo_config.json')).get('victron_key',''))); sys.exit(0 if len(k)==32 else 1)" 2>/dev/null; then
  ok "charger key stored. Test it: ~/nemo-env/bin/python nemo_power.py"
else
  warn "no charger key stored. With VictronConnect closed on every phone:"
  echo "      ~/nemo-env/bin/python nemo_power.py --save KEY      (the 32 characters from Product info)"
fi

step "Tailscale and network (checked, not changed)"
if command -v tailscale >/dev/null && tailscale ip -4 >/dev/null 2>&1; then
  ok "Tailscale is up: this Pi is $(tailscale ip -4 | head -1)"
else
  bad "Tailscale is not up: sudo tailscale up (on the same account as the laptop)"
fi
if ip -4 -o addr show 2>/dev/null | awk '{print $2}' | grep -q '^wl'; then
  warn "Wi-Fi is connected. For the run the Pi has to use Starlink Ethernet only. pi_check.py says how"
fi

echo
if ((problems)); then
  echo "Setup finished with $problems item(s) marked FIX above."
else
  echo "Setup finished. Next: python3 pi_check.py   then   bash cart.sh start NAME"
fi
