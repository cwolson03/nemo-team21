#!/usr/bin/env bash
# Day-to-day control of the cart Pi. Everything runs in one tmux session called "nemo":
#   window 0 "hub"     nemo_hub.py: GPS, Starlink link, charger, motor command and controllers, logging
#   window 1 "motors"  motor_menu.sh: Evan's menu (type DEMO, then keys 0 to 5)
#   window 2 "shell"   a spare prompt in ~/nemo
#
#     bash cart.sh start NAME     start all three and open the session. NAME labels the run folder
#     bash cart.sh attach         open the session again (after Ctrl+B D, or after the SSH window dropped)
#     bash cart.sh neutral        both motors to neutral now (key 0 in the menu)
#     bash cart.sh stop           motors to neutral, menu ended, then the hub run ended and saved
#     bash cart.sh status         what is running, and the last lines of the hub and the menu
#     bash cart.sh check          pi_check.py, with the home-base address from nemo_config.json
#
# In the session: Ctrl+B then 0, 1 or 2 changes window. Ctrl+B then D leaves it running.
set -u
cd "$(dirname "$(readlink -f "$0")")" || exit 1
session=nemo
if [[ -x "$HOME/nemo-env/bin/python" ]]; then py="$HOME/nemo-env/bin/python"; else py=python3; fi

running() { tmux has-session -t "$session" 2>/dev/null; }

pwm_pins() {
  # The motor menu needs GPIO12 and GPIO19 on their PWM functions. pinctrl settings last until a reboot.
  local model pair pin mode want pairs
  model=$( { tr -d '\0' < /proc/device-tree/model; } 2>/dev/null || true)
  if [[ "$model" == *"Raspberry Pi 5"* ]]; then
    pairs=("12 a0 PWM0_CHAN0" "19 a3 PWM0_CHAN3")
  else
    pairs=("12 a0 PWM0" "19 a5 PWM1|PWM0_1")      # Raspberry Pi 2, 3 and 4
  fi
  for pair in "${pairs[@]}"; do
    read -r pin mode want <<< "$pair"
    if ! pinctrl get "$pin" 2>/dev/null | grep -Eq "$want"; then
      if sudo pinctrl set "$pin" "$mode"; then
        echo "GPIO$pin set to $want (sudo pinctrl set $pin $mode)"
      else
        echo "Could not set GPIO$pin to $want. The motor menu will stop with 'setup missing'."
      fi
    fi
  done
}

case "${1:-}" in
  start)
    name=${2:-final}
    if running; then
      echo "Already running. bash cart.sh attach   (or bash cart.sh stop first)"
      exit 1
    fi
    command -v tmux >/dev/null || { echo "tmux is missing: bash setup_pi.sh"; exit 1; }
    pwm_pins
    tmux new-session -d -s "$session" -n hub -x 100 -y 32 \
      "$py nemo_hub.py --name '$name'; echo; echo 'The hub run ended. Its summary is above. This window stays open.'; exec bash"
    tmux new-window -t "$session" -n motors \
      "bash motor_menu.sh; echo; echo 'The motor menu ended. Start it again: bash motor_menu.sh'; exec bash"
    tmux new-window -t "$session" -n shell
    tmux select-window -t "$session:hub"
    echo "Started: hub (window 0), motor menu (window 1), shell (window 2). Run name: $name"
    echo "Ctrl+B then 0/1/2 changes window. Ctrl+B then D leaves everything running."
    if [[ -t 0 ]]; then sleep 1; exec tmux attach -t "$session"; fi
    ;;
  attach)
    running || { echo "Nothing is running. bash cart.sh start NAME"; exit 1; }
    exec tmux attach -t "$session"
    ;;
  neutral)
    running || { echo "Nothing is running."; exit 1; }
    tmux send-keys -t "$session:motors" 0
    echo "Sent key 0 (neutral) to the motor menu."
    ;;
  stop)
    running || { echo "Nothing is running."; exit 0; }
    tmux send-keys -t "$session:motors" 0
    sleep 1
    tmux send-keys -t "$session:motors" 5
    echo "Motor menu: neutral, then ended."
    sleep 1
    tmux send-keys -t "$session:hub" q Enter
    echo "Hub: run ended. Waiting for it to save ..."
    sleep 4
    tmux capture-pane -p -t "$session:hub" | grep -v '^\s*$' | tail -25
    echo
    echo "The session stays open so nothing is lost. To close it: tmux kill-session -t $session"
    ;;
  status)
    if ! running; then echo "Nothing is running."; exit 0; fi
    tmux list-windows -t "$session" -F '  window #{window_index} #{window_name}: #{pane_current_command}'
    echo "---- hub ----"
    tmux capture-pane -p -t "$session:hub" | grep -v '^\s*$' | tail -28
    echo "---- motor menu ----"
    tmux capture-pane -p -t "$session:motors" | grep -v '^\s*$' | tail -12
    ;;
  check)
    exec "$py" pi_check.py "${@:2}"
    ;;
  *)
    sed -n '2,16p' "$0"
    exit 1
    ;;
esac
