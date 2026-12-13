from __future__ import annotations

import asyncio
import math
import shutil
import subprocess
import tempfile
import wave
from pathlib import Path

import edge_tts

from generate_audio_assets import (
    master_audio,
    rms_dbfs,
    synthesize_melody,
    synthesize_siren,
    write_wav_mono16,
)

VOICE_NAME = "vi-VN-HoaiMyNeural"
WELCOME_TEXT = "Chào mừng đến AC Lab"
INTRUDER_TEXT = "Cảnh báo! Phát hiện người vào phòng lab ngoài giờ!"

EPIC_INTRO_CHORD = [
    ("A4", 0.14),
    ("D5", 0.14),
    ("F#5", 0.14),
    ("A5", 0.42),
]


def _synthesize_epic_fanfare(sample_rate: int) -> list[float]:
    lead = synthesize_melody(EPIC_INTRO_CHORD, sample_rate, lead_pad_ms=0.0, bright_boost=True)
    # Layer a warm fifth/octave shimmer pad underneath the arpeggio
    dur_sec = len(lead) / sample_rate
    pad_freqs = (293.66, 440.0, 587.33, 880.0)
    out = list(lead)
    for i in range(len(out)):
        t = i / sample_rate
        env = min(1.0, t / 0.04) * math.exp(-t * (2.6 / max(dur_sec, 0.5)))
        shimmer = sum(math.sin(2.0 * math.pi * f * t) for f in pad_freqs) * 0.11
        out[i] += shimmer * env
    return master_audio(out, drive=1.5, ceiling_db=-2.5, sample_rate=sample_rate)


async def _tts_to_mp3(text: str, out_mp3: Path, voice: str = VOICE_NAME, retries: int = 8) -> None:
    last_exc: Exception | None = None
    for attempt in range(retries):
        try:
            comm = edge_tts.Communicate(text=text, voice=voice)
            await comm.save(str(out_mp3))
            return
        except Exception as exc:
            last_exc = exc
            if attempt + 1 < retries:
                await asyncio.sleep(1.2)
    assert last_exc is not None
    raise last_exc


def _run_ffmpeg(args: list[str]) -> None:
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        raise RuntimeError("ffmpeg not found in PATH")
    res = subprocess.run([ffmpeg, "-y", "-hide_banner", "-loglevel", "error", *args], capture_output=True, text=True)
    if res.returncode != 0:
        raise RuntimeError(f"ffmpeg failed: {res.stderr}")


def _build_welcome_pack(tmp: Path, maika_out: Path, core2_out: Path) -> None:
    intro_wav = tmp / "intro.wav"
    voice_mp3 = tmp / "welcome.mp3"
    asyncio.run(_tts_to_mp3(WELCOME_TEXT, voice_mp3))
    write_wav_mono16(intro_wav, _synthesize_epic_fanfare(44100), 44100)

    # Mix intro fanfare + dramatic reverberant announcer voice (overlapping slightly at 0.55s)
    # Prepend 150ms near-silent pad for Maika Bluetooth A2DP wake-up.
    maika_filter = (
        "[0:a]aresample=44100,aformat=channel_layouts=mono,volume=0.82[intro];"
        "[1:a]aresample=44100,aformat=channel_layouts=mono,"
        "silenceremove=start_periods=1:start_threshold=-45dB,"
        "equalizer=f=2400:t=q:w=1.2:g=3.5,"
        "aecho=0.8:0.7:55|110:0.22|0.10,"
        "adelay=520|520,volume=1.65[voice];"
        "[intro][voice]amix=inputs=2:duration=longest:dropout_transition=0:normalize=0,"
        "acompressor=threshold=-16dB:ratio=3.5:attack=4:release=70:makeup=6dB,"
        "alimiter=limit=0.95,"
        "adelay=150|150"
    )
    _run_ffmpeg(
        [
            "-i", str(intro_wav),
            "-i", str(voice_mp3),
            "-filter_complex", maika_filter,
            "-ar", "44100", "-ac", "1", "-c:a", "pcm_s16le",
            str(maika_out),
        ]
    )

    # Core2 1W speaker edition: 22050Hz mono, zero leading pad, highpass 350Hz, strong 2-3.5kHz boost + heavy limiting
    core2_filter = (
        "[0:a]aresample=22050,aformat=channel_layouts=mono,volume=0.85[intro];"
        "[1:a]aresample=22050,aformat=channel_layouts=mono,"
        "silenceremove=start_periods=1:start_threshold=-45dB,"
        "highpass=f=350,"
        "equalizer=f=2600:t=q:w=1.0:g=6.0,"
        "adelay=480|480,volume=1.85[voice];"
        "[intro][voice]amix=inputs=2:duration=longest:dropout_transition=0:normalize=0,"
        "acompressor=threshold=-18dB:ratio=4.5:attack=3:release=60:makeup=8dB,"
        "alimiter=limit=0.96"
    )
    _run_ffmpeg(
        [
            "-i", str(intro_wav),
            "-i", str(voice_mp3),
            "-filter_complex", core2_filter,
            "-ar", "22050", "-ac", "1", "-c:a", "pcm_s16le",
            str(core2_out),
        ]
    )


def _build_siren_pack(tmp: Path, maika_out: Path, core2_out: Path) -> None:
    siren_wav = tmp / "siren_raw.wav"
    warn_mp3 = tmp / "warn.mp3"
    asyncio.run(_tts_to_mp3(INTRUDER_TEXT, warn_mp3))
    write_wav_mono16(
        siren_wav,
        master_audio(synthesize_siren(44100, duration_sec=0.85, lead_pad_ms=0.0), drive=2.5, ceiling_db=-0.6, sample_rate=44100),
        44100,
    )

    maika_filter = (
        "[0:a]aresample=44100,aformat=channel_layouts=mono[s];"
        "[1:a]aresample=44100,aformat=channel_layouts=mono,"
        "silenceremove=start_periods=1:start_threshold=-45dB,"
        "volume=1.65[v];"
        "[s][v]concat=n=2:v=0:a=1,"
        "acompressor=threshold=-12dB:ratio=3.5:attack=4:release=60:makeup=4dB,"
        "alimiter=limit=0.95,"
        "adelay=150|150"
    )
    _run_ffmpeg(
        [
            "-i", str(siren_wav),
            "-i", str(warn_mp3),
            "-filter_complex", maika_filter,
            "-ar", "44100", "-ac", "1", "-c:a", "pcm_s16le",
            str(maika_out),
        ]
    )

    core2_filter = (
        "[0:a]aresample=22050,aformat=channel_layouts=mono[s];"
        "[1:a]aresample=22050,aformat=channel_layouts=mono,"
        "silenceremove=start_periods=1:start_threshold=-45dB,"
        "highpass=f=400,equalizer=f=2600:t=q:w=1.0:g=5.5,volume=1.8[v];"
        "[s][v]concat=n=2:v=0:a=1,"
        "acompressor=threshold=-14dB:ratio=4:attack=3:release=50:makeup=6dB,"
        "alimiter=limit=0.96"
    )
    _run_ffmpeg(
        [
            "-i", str(siren_wav),
            "-i", str(warn_mp3),
            "-filter_complex", core2_filter,
            "-ar", "22050", "-ac", "1", "-c:a", "pcm_s16le",
            str(core2_out),
        ]
    )


def _wav_stats(path: Path) -> str:
    with wave.open(str(path), "rb") as wf:
        sr = wf.getframerate()
        n = wf.getnframes()
        raw = wf.readframes(n)
    dur = n / sr
    step = max(2, (len(raw) // 20000) * 2)
    samples = [int.from_bytes(raw[i : i + 2], "little", signed=True) / 32768.0 for i in range(0, len(raw), step)]
    return f"{dur:4.2f}s | {path.stat().st_size/1024.0:6.1f} KB | {sr} Hz | RMS {rms_dbfs(samples):5.1f} dBFS"


def main() -> None:
    repo_root = Path(__file__).resolve().parents[2]
    maika_dir = repo_root / "nuc-server" / "assets" / "audio"
    core2_dir = repo_root / "firmware-core2" / "data"
    maika_dir.mkdir(parents=True, exist_ok=True)
    core2_dir.mkdir(parents=True, exist_ok=True)

    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        _build_welcome_pack(tmp, maika_dir / "circle_k.wav", core2_dir / "circle_k.wav")
        _build_siren_pack(tmp, maika_dir / "siren.wav", core2_dir / "siren.wav")

    for label, p in [
        ("maika/circle_k.wav", maika_dir / "circle_k.wav"),
        ("core2/circle_k.wav", core2_dir / "circle_k.wav"),
        ("maika/siren.wav", maika_dir / "siren.wav"),
        ("core2/siren.wav", core2_dir / "siren.wav"),
    ]:
        print(f"{label:20s} | {_wav_stats(p)}")


if __name__ == "__main__":
    main()
