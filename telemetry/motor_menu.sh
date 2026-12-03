#!/usr/bin/env bash
# N.E.M.O. motor menu for the cart Pi. Evan's menu, kept as a file.
#
#     bash motor_menu.sh          (asks for sudo by itself)
#
# Drives each VESC's PPM input with hardware PWM: left = GPIO12 (pin 32), right = GPIO19 (pin 35),
# 20 ms period, 1500 us neutral. The pulse widths, pins and keys are the same as the pasted version.
# What is different from the pasted version, and nothing else:
#   1. Runs on a Raspberry Pi 3 or 4 as well as a Pi 5. The pins are the same; only the PWM controller and
#      the channel numbers differ (Pi 5: 1f00098000.pwm, channels 0 and 3. Pi 3 and 4: the SoC's PWM,
#      channels 0 and 1, which needs dtoverlay=pwm-2chan,pin=12,func=4,pin2=19,func2=2 in config.txt).
#   2. Restarts itself with sudo when it is not run as root.
#   3. Takes over an output that an earlier run left exported (it used to stop on "Device or resource busy").
#   4. Writes every command with its time to logs/motor_menu_<time>.csv, a record that does not need the hub.
#   5. Says how to fix a pin that is not set to PWM.
# Run it inside tmux (bash cart.sh start does): if the SSH window drops, the motors keep their command.
# Outside tmux a dropped SSH window ends the menu, and the motors go to neutral.
set -eu

script=$(readlink -f "$0")
here=$(dirname "$script")
logdir="$here/logs"
if [[ $EUID -ne 0 ]]; then
  mkdir -p "$logdir"          # made as the user, so the hub can still write its run folders here
  exec sudo bash "$script" "$@"
fi

# Which PWM controller and channels sit behind the two pins, by board.
model=$( { tr -d '\0' < /proc/device-tree/model; } 2>/dev/null || true)
if [[ "$model" == *"Raspberry Pi 5"* ]]; then
  controller=1f00098000.pwm; left=0; right=3
  left_fn='PWM0_CHAN0'; right_fn='PWM0_CHAN3'; left_mode=a0; right_mode=a3
else
  # Raspberry Pi 2, 3 and 4: PWM0 on GPIO12 (alt 0) and PWM1 on GPIO19 (alt 5), channels 0 and 1
  controller=20c000.pwm; left=0; right=1
  left_fn='PWM0'; right_fn='PWM1|PWM0_1'; left_mode=a0; right_mode=a5
fi

# Check that both GPIO pins are configured for hardware PWM.
pinctrl get 12 | grep -Eq "$left_fn" || { echo "Left GPIO12 setup missing. Stopping. Fix: sudo pinctrl set 12 $left_mode (bash cart.sh start does this)"; exit 1; }
pinctrl get 19 | grep -Eq "$right_fn" || { echo "Right GPIO19 setup missing. Stopping. Fix: sudo pinctrl set 19 $right_mode (bash cart.sh start does this)"; exit 1; }

chip=""
for candidate in /sys/class/pwm/pwmchip*; do
  case "$(readlink -f "$candidate")" in
    *"$controller"/*) chip=$candidate; break ;;
  esac
done
[[ -n "$chip" ]] || { echo "PWM controller missing. Stopping. bash setup_pi.sh enables it (then reboot)."; exit 1; }
cd "$chip"

# Open the keyboard separately, so the menu also works when this file is piped or pasted in.
exec 3</dev/tty

# Pulse widths in nanoseconds, using the same VESC settings as the video test.
neutral=1500000
lower=1844167   # 1.90 A target per motor
higher=1893750  # 2.25 A target per motor
owned=()

# One line per command: time, key, command, left and right pulse widths.
mkdir -p "$logdir"
log="$logdir/motor_menu_$(date +%Y%m%d_%H%M%S).csv"
echo "time_local,time_unix,key,command,left_ns,right_ns" > "$log"
if [[ -n "${SUDO_USER:-}" ]]; then chown "$SUDO_USER:" "$logdir" "$log" 2>/dev/null || true; fi
note() {
  printf '%s,%s,%s,%s,%s,%s\n' "$(date '+%Y-%m-%d %H:%M:%S')" "$(date +%s.%N | cut -c1-14)" "$1" "$2" "$3" "$4" >> "$log"
}

cleanup() {
  set +e
  for ch in "${owned[@]}"; do
    echo "$neutral" > "pwm$ch/duty_cycle"
  done
  sleep 0.2
  for ch in "${owned[@]}"; do
    echo 0 > "pwm$ch/enable"
    echo "$ch" > ./unexport
  done
  note "" "menu ended, outputs off" "" ""
}
trap cleanup EXIT
trap 'exit 1' HUP INT TERM

# Left = GPIO12, physical pin 32. Right = GPIO19, physical pin 35.
for ch in "$left" "$right"; do
  if [[ -d "pwm$ch" ]]; then
    echo "Output $ch was left exported by an earlier run. Taking it over at neutral."
    if [[ "$(cat "pwm$ch/enable")" == 1 ]]; then
      echo "$neutral" > "pwm$ch/duty_cycle" 2>/dev/null || true
      sleep 0.05
      echo 0 > "pwm$ch/enable"
    fi
  else
    echo "$ch" > ./export
    for _ in 1 2 3 4 5 6 7 8 9 10; do [[ -e "pwm$ch/period" ]] && break; sleep 0.05; done
  fi
  owned+=("$ch")
  echo 0 > "pwm$ch/duty_cycle" 2>/dev/null || true
  echo normal > "pwm$ch/polarity"
  echo 20000000 > "pwm$ch/period"
  echo "$neutral" > "pwm$ch/duty_cycle"
  echo 1 > "pwm$ch/enable"
done

set_motors() {
  echo "$1" > "pwm$left/duty_cycle"
  echo "$2" > "pwm$right/duty_cycle"
}

echo "PWM controller $(basename "$(dirname "$(dirname "$(readlink -f "$chip")")")"): left channel $left (GPIO12), right channel $right (GPIO19)."
echo "Both motors are at neutral. Check that both props are stationary."
note "" "neutral (start)" "$neutral" "$neutral"
sleep 3
read -r -u 3 -p "With both props clear, type DEMO and press Enter to begin: " answer
[[ "$answer" == DEMO ]] || { echo "Canceled."; exit 0; }

status="Neutral"
while true; do
  printf '\nCurrent command: %s   (since %s)\n' "$status" "$(date +%H:%M:%S)"
  printf '%s\n' \
    "0  Neutral" \
    "1  Forward low   | Both motors at 1.90 A" \
    "2  Forward high  | Both motors at 2.25 A" \
    "3  Turn left     | Right motor at 2.25 A" \
    "4  Turn right    | Left motor at 2.25 A" \
    "5  End program"
  printf 'Press 0-5: '

  if ! IFS= read -r -s -n 1 -u 3 key; then
    printf '\nTerminal input closed. Ending demo.\n'
    exit 1
  fi
  printf '%s\n' "$key"

  case "$key" in
    0)
      set_motors "$neutral" "$neutral"
      status="Neutral"
      note 0 "neutral" "$neutral" "$neutral"
      ;;
    1)
      set_motors "$lower" "$lower"
      status="Forward low | Both motors at 1.90 A"
      note 1 "forward low" "$lower" "$lower"
      ;;
    2)
      set_motors "$higher" "$higher"
      status="Forward high | Both motors at 2.25 A"
      note 2 "forward high" "$higher" "$higher"
      ;;
    3)
      set_motors "$neutral" "$higher"
      status="Turn left | Left neutral, right at 2.25 A"
      note 3 "turn left" "$neutral" "$higher"
      ;;
    4)
      set_motors "$higher" "$neutral"
      status="Turn right | Left at 2.25 A, right neutral"
      note 4 "turn right" "$higher" "$neutral"
      ;;
    5)
      set_motors "$neutral" "$neutral"
      note 5 "neutral (end)" "$neutral" "$neutral"
      echo "Both motors commanded to neutral. Ending demo."
      exit 0
      ;;
    '')
      # Ignore Enter if pressed after a number.
      ;;
    *)
      set_motors "$neutral" "$neutral"
      status="Neutral"
      note "?" "neutral (unrecognized key)" "$neutral" "$neutral"
      echo "Unrecognized key. Both motors commanded to neutral."
      ;;
  esac
done
