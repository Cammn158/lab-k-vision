#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SERVER_DIR="$(cd "${SCRIPT_DIR}/.." && pwd)"
cd "${SERVER_DIR}"

echo "==> [1/4] Checking system packages (python3-venv, build-essential, ffmpeg, bluez, v4l-utils)"
if command -v apt-get >/dev/null 2>&1; then
  sudo apt-get update -qq
  sudo apt-get install -y python3-venv python3-pip python3-dev build-essential ffmpeg v4l-utils bluez pulseaudio-utils 2>/dev/null || true
fi

echo "==> [2/4] Setting up Python virtualenv & dependencies (CPU-only PyTorch + OpenVINO)"
if [ ! -d ".venv" ]; then
  python3 -m venv .venv
fi
.venv/bin/pip install --upgrade pip -q
.venv/bin/pip install --index-url https://download.pytorch.org/whl/cpu torch torchvision
.venv/bin/pip install -r requirements.txt

echo "==> [3/4] Installing udev rule (/dev/m5_door) and user permissions"
sudo cp deploy/99-m5-door.rules /etc/udev/rules.d/
sudo udevadm control --reload-rules
sudo udevadm trigger
sudo usermod -aG dialout,video "${USER}" || true

echo "==> [4/4] Installing systemd user service (lab-k-vision.service)"
mkdir -p "${HOME}/.config/systemd/user"
sed "s|%h/lab-k-vision/nuc-server|${SERVER_DIR}|g" deploy/lab-k-vision.service > "${HOME}/.config/systemd/user/lab-k-vision.service"
sudo loginctl enable-linger "${USER}" || true
systemctl --user daemon-reload
systemctl --user enable lab-k-vision.service
systemctl --user restart lab-k-vision.service

echo ""
echo "==> Camera devices:"
v4l2-ctl --list-devices 2>/dev/null || ls -l /dev/video* 2>/dev/null || echo "No camera found yet"
echo "==> Serial devices:"
ls -l /dev/m5_door /dev/ttyACM* /dev/ttyUSB* 2>/dev/null || echo "Plug M5 #1 into USB-C"
echo ""
echo "==> Next: Remove CR7 from Windows Bluetooth, put Maika in pairing mode, and run:"
echo "    chmod +x scripts/setup_maika_bt.sh && ./scripts/setup_maika_bt.sh E3:B3:E9:06:81:C2"
echo "==> Web UI via Tailscale: http://100.122.150.16:8088"
