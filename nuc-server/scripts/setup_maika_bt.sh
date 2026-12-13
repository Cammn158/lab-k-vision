#!/usr/bin/env bash
set -euo pipefail

MAIKA_MAC="${1:-E3:B3:E9:06:81:C2}"
TEST_WAV="${2:-$(dirname "$0")/../assets/audio/circle_k.wav}"

echo "==> [1/3] Enabling BlueZ AutoEnable & resetting user audio daemon cleanly"
sudo rfkill unblock bluetooth 2>/dev/null || true
if [ -f /etc/bluetooth/main.conf ]; then
  sudo sed -i 's/^#\?AutoEnable=.*/AutoEnable=true/' /etc/bluetooth/main.conf
fi
sudo systemctl enable --now bluetooth

# Remove custom PulseAudio override if it previously disrupted BlueZ module loading
rm -f "${HOME}/.config/pulse/default.pa"

if systemctl --user list-unit-files | grep -q pipewire-pulse.service; then
  systemctl --user restart pipewire pipewire-pulse wireplumber 2>/dev/null || true
else
  systemctl --user restart pulseaudio.service 2>/dev/null || pulseaudio --start 2>/dev/null || true
fi

sleep 3

echo "==> [2/3] Connecting paired Maika CR7 (${MAIKA_MAC})"
if ! bluetoothctl info "${MAIKA_MAC}" | grep -q "Paired: yes"; then
  echo "    Not paired yet — running pairing sequence (ensure blue LED is spinning)..."
  {
    echo "power on"
    echo "agent NoInputNoOutput"
    echo "default-agent"
    echo "scan on"
    sleep 8
    echo "scan off"
    echo "pair ${MAIKA_MAC}"
    sleep 4
    echo "trust ${MAIKA_MAC}"
    echo "quit"
  } | bluetoothctl
fi

bluetoothctl trust "${MAIKA_MAC}" >/dev/null 2>&1 || true
bluetoothctl connect "${MAIKA_MAC}"
sleep 3

echo "==> [3/3] Binding A2DP sink at 90% volume & testing audio"
SINK_PATTERN="${MAIKA_MAC//:/_}"
pactl list short sinks || true

SINK=$(pactl list short sinks | awk -v pat="${SINK_PATTERN}" 'tolower($2) ~ tolower(pat) {print $2; exit}')
if [ -n "${SINK:-}" ]; then
  pactl set-default-sink "${SINK}"
  pactl set-sink-volume "${SINK}" 90%
  echo "==> Active Bluetooth sink: ${SINK} (90%)"
  if [ -f "${TEST_WAV}" ] && command -v paplay >/dev/null 2>&1; then
    paplay --device="${SINK}" "${TEST_WAV}" || true
  fi
else
  echo "WARN: Sink matching ${SINK_PATTERN} not found. PulseAudio BT modules:"
  pactl list short modules | grep -i blue || true
fi
