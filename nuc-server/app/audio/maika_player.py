from __future__ import annotations

import logging
import math
import platform
import shutil
import struct
import subprocess
import threading
import time
import wave
from pathlib import Path

from app.config import AudioConfig

logger = logging.getLogger("labk.audio")

SOUND_FILES = {
    "circle_k": "circle_k.wav",
    "exit_soft": "exit_soft.wav",
    "siren": "siren.wav",
    "test_ping": "test_ping.wav",
}


class MaikaAudioPlayer:
    def __init__(self, cfg: AudioConfig, assets_dir: Path) -> None:
        self.cfg = cfg
        self.assets_dir = assets_dir
        self._is_linux = platform.system().lower() == "linux"
        self._stop = threading.Event()
        self._play_lock = threading.Lock()
        self._bt_lock = threading.Lock()
        self._active_proc: subprocess.Popen | None = None
        self._bt_connected = False
        self._sink_name: str | None = None
        self._last_bt_error: str = ""
        self._last_play_ts: float = 0.0
        self._keepalive_wav = self.assets_dir / ".bt_keepalive.wav"
        self._watchdog_thread: threading.Thread | None = None

    @property
    def is_bt_connected(self) -> bool:
        return self._bt_connected if self.cfg.nuc_audio_enabled else False

    @property
    def sink_name(self) -> str | None:
        return self._sink_name

    @property
    def last_bt_error(self) -> str:
        return self._last_bt_error

    def start(self) -> None:
        if not self.cfg.nuc_audio_enabled:
            logger.info("NUC Bluetooth audio disabled by config")
            return
        if not self._is_linux:
            self._bt_connected = True
            logger.info("Non-Linux host detected; using local audio playback fallback")
            return

        self._ensure_keepalive_wav()
        self._watchdog_thread = threading.Thread(
            target=self._watchdog_loop, name="maika-bt-watchdog", daemon=True
        )
        self._watchdog_thread.start()

    def stop(self) -> None:
        self._stop.set()
        with self._play_lock:
            if self._active_proc and self._active_proc.poll() is None:
                self._active_proc.terminate()
        if self._watchdog_thread and self._watchdog_thread.is_alive():
            self._watchdog_thread.join(timeout=2.0)

    def force_reconnect(self) -> dict[str, object]:
        if self._is_linux and self.cfg.nuc_audio_enabled:
            self._check_and_heal_bluetooth(verbose=True)
        return {
            "bt_connected": self.is_bt_connected,
            "bt_sink": self._sink_name,
            "bt_error": self._last_bt_error,
        }

    def _ensure_keepalive_wav(self) -> None:
        if self._keepalive_wav.exists():
            return
        try:
            self._keepalive_wav.parent.mkdir(parents=True, exist_ok=True)
            sr = 22050
            n = int(sr * 0.08)
            pcm = bytearray(n * 2)
            # Inaudible -78 dBFS tone prevents Maika/PulseAudio Bluetooth idle sleep
            for i in range(n):
                val = int(round(math.sin(2.0 * math.pi * 40.0 * i / sr) * 4.0))
                struct.pack_into("<h", pcm, i * 2, val)
            with wave.open(str(self._keepalive_wav), "wb") as wf:
                wf.setnchannels(1)
                wf.setsampwidth(2)
                wf.setframerate(sr)
                wf.writeframes(pcm)
        except Exception as exc:
            logger.debug("Could not write keepalive wav: %s", exc)

    def _watchdog_loop(self) -> None:
        self._check_and_heal_bluetooth(verbose=True)
        base_interval = max(5, int(self.cfg.keepalive_interval_sec))
        silent_sec = max(20, int(self.cfg.silent_keepalive_sec))
        backoff = base_interval
        while not self._stop.wait(backoff):
            self._check_and_heal_bluetooth(verbose=False)
            if self._bt_connected and self._sink_name:
                backoff = base_interval
                if (time.time() - self._last_play_ts) >= silent_sec:
                    self._send_silent_keepalive()
            else:
                backoff = min(60, backoff * 2)

    def _send_silent_keepalive(self) -> None:
        if not self._keepalive_wav.exists():
            return
        with self._play_lock:
            if self._active_proc and self._active_proc.poll() is None:
                return
            cmd = self._build_linux_play_cmd(self._keepalive_wav)
            if not cmd:
                return
            try:
                subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=3, check=False)
                self._last_play_ts = time.time()
            except Exception:
                pass

    def _ensure_audio_daemon_and_bt_modules(self) -> bool:
        if not shutil.which("pactl"):
            return True
        res = subprocess.run(["pactl", "info"], capture_output=True, text=True, timeout=3, check=False)
        if res.returncode != 0:
            subprocess.run(
                ["systemctl", "--user", "start", "pulseaudio.service"],
                capture_output=True,
                timeout=4,
                check=False,
            )
            subprocess.run(["pulseaudio", "--start"], capture_output=True, timeout=4, check=False)
            time.sleep(1.5)
            res = subprocess.run(["pactl", "info"], capture_output=True, text=True, timeout=3, check=False)
            if res.returncode != 0:
                self._last_bt_error = "pulseaudio_not_running"
                return False

        mods = subprocess.run(["pactl", "list", "short", "modules"], capture_output=True, text=True, timeout=3, check=False)
        if "module-bluez5-discover" not in mods.stdout and "pipewire" not in res.stdout.lower():
            subprocess.run(
                ["pactl", "load-module", "module-bluetooth-discover"],
                capture_output=True,
                timeout=3,
                check=False,
            )
            time.sleep(0.8)
        return True

    def _check_and_heal_bluetooth(self, verbose: bool = False) -> None:
        with self._bt_lock:
            mac = self.cfg.bluetooth_mac
            if not shutil.which("bluetoothctl"):
                self._bt_connected = False
                self._last_bt_error = "bluetoothctl_missing"
                return

            audio_ok = self._ensure_audio_daemon_and_bt_modules()
            connected = self._query_bt_connected(mac)

            if not connected:
                prev = self._bt_connected
                if prev or verbose:
                    logger.info("Connecting Maika (%s) via bluetoothctl...", mac)

                subprocess.run(["bluetoothctl", "power", "on"], capture_output=True, timeout=3, check=False)
                err = self._bt_connect_once(mac)

                if err and "profile-unavailable" in err and audio_ok and shutil.which("pactl"):
                    logger.info("Profile unavailable; reloading PulseAudio Bluetooth module and retrying %s", mac)
                    subprocess.run(
                        ["systemctl", "--user", "restart", "pulseaudio.service"],
                        capture_output=True,
                        timeout=5,
                        check=False,
                    )
                    time.sleep(2.5)
                    err = self._bt_connect_once(mac)

                connected = self._query_bt_connected(mac)
                if connected:
                    self._last_bt_error = ""
                    logger.info("Maika (%s) Bluetooth connected", mac)
                else:
                    self._last_bt_error = err or "connect_failed"

            self._bt_connected = connected
            if connected:
                self._ensure_bt_sink(mac)
                if self._sink_name:
                    self._last_bt_error = ""
                else:
                    self._last_bt_error = "a2dp_sink_missing"
            else:
                self._sink_name = None

    def _bt_connect_once(self, mac: str) -> str:
        try:
            res = subprocess.run(
                ["bluetoothctl", "connect", mac],
                capture_output=True,
                text=True,
                timeout=10,
                check=False,
            )
            combined = (res.stdout + " " + res.stderr).strip()
            if "Connection successful" in combined:
                return ""
            for line in reversed(combined.splitlines()):
                s = line.strip()
                if s:
                    return s[:120]
            return f"exit_{res.returncode}"
        except subprocess.TimeoutExpired:
            return "connect_timeout"
        except Exception as exc:
            return str(exc)[:120]

    def _query_bt_connected(self, mac: str) -> bool:
        try:
            res = subprocess.run(
                ["bluetoothctl", "info", mac],
                capture_output=True,
                text=True,
                timeout=4,
                check=False,
            )
            return "Connected: yes" in res.stdout
        except Exception:
            return False

    def _ensure_bt_sink(self, mac: str) -> None:
        if not shutil.which("pactl"):
            return
        mac_token = mac.replace(":", "_").upper()
        card_name = f"bluez_card.{mac_token}"
        try:
            subprocess.run(
                ["pactl", "set-card-profile", card_name, "a2dp_sink"],
                capture_output=True,
                timeout=3,
                check=False,
            )
            res = subprocess.run(
                ["pactl", "list", "short", "sinks"],
                capture_output=True,
                text=True,
                timeout=4,
                check=False,
            )
            found = None
            for line in res.stdout.splitlines():
                parts = line.split("\t")
                if len(parts) >= 2 and mac_token in parts[1].upper():
                    found = parts[1].strip()
                    break
            if found:
                if found != self._sink_name:
                    logger.info("Bound Maika A2DP sink: %s", found)
                    self._sink_name = found
                    subprocess.run(
                        ["pactl", "set-default-sink", found],
                        capture_output=True,
                        timeout=3,
                        check=False,
                    )
                    self.set_volume(self.cfg.volume_percent)
            else:
                self._sink_name = None
        except Exception as exc:
            logger.debug("pactl sink check failed: %s", exc)

    def set_volume(self, volume_percent: int) -> None:
        vol = max(0, min(100, int(volume_percent)))
        self.cfg.volume_percent = vol
        if not self._is_linux or not shutil.which("pactl"):
            return
        target = self._sink_name or "@DEFAULT_SINK@"
        try:
            subprocess.run(
                ["pactl", "set-sink-volume", target, f"{vol}%"],
                capture_output=True,
                timeout=3,
                check=False,
            )
        except Exception as exc:
            logger.warning("Failed to set volume: %s", exc)

    def play(self, sound_key: str, interrupt: bool = False) -> bool:
        if not self.cfg.nuc_audio_enabled or sound_key == "none":
            return False
        filename = SOUND_FILES.get(sound_key)
        if not filename:
            return False
        return self.play_file(self.assets_dir / filename, interrupt=interrupt)

    def play_file(self, wav_path: Path, interrupt: bool = False) -> bool:
        if not self.cfg.nuc_audio_enabled:
            return False
        if not wav_path.exists():
            logger.warning("Audio file missing: %s", wav_path)
            return False

        if self._is_linux and (not self._bt_connected or not self._sink_name):
            return False

        t = threading.Thread(
            target=self._play_worker,
            args=(wav_path, interrupt),
            name=f"audio-{wav_path.stem}",
            daemon=True,
        )
        t.start()
        return True

    def _play_worker(self, wav_path: Path, interrupt: bool) -> None:
        with self._play_lock:
            if self._active_proc and self._active_proc.poll() is None:
                if not interrupt:
                    return
                self._active_proc.terminate()
                try:
                    self._active_proc.wait(timeout=0.5)
                except subprocess.TimeoutExpired:
                    self._active_proc.kill()

            self._last_play_ts = time.time()
            if not self._is_linux:
                if platform.system().lower() == "windows":
                    try:
                        import winsound

                        winsound.PlaySound(str(wav_path), winsound.SND_FILENAME | winsound.SND_ASYNC)
                    except Exception as exc:
                        logger.debug("winsound failed: %s", exc)
                return

            cmd = self._build_linux_play_cmd(wav_path)
            if not cmd:
                logger.error("No audio player found (paplay/pw-play/aplay)")
                return
            try:
                self._active_proc = subprocess.Popen(
                    cmd,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
            except Exception as exc:
                logger.error("Audio playback spawn failed: %s", exc)

    def _build_linux_play_cmd(self, wav_path: Path) -> list[str] | None:
        if shutil.which("paplay"):
            cmd = ["paplay"]
            if self._sink_name:
                cmd.extend(["--device", self._sink_name])
            cmd.append(str(wav_path))
            return cmd
        if shutil.which("pw-play"):
            cmd = ["pw-play"]
            if self._sink_name:
                cmd.extend(["--target", self._sink_name])
            cmd.append(str(wav_path))
            return cmd
        if shutil.which("aplay"):
            return ["aplay", "-q", str(wav_path)]
        return None
