from __future__ import annotations

import math
import struct
import wave
from pathlib import Path

NOTE_FREQ = {
    "REST": 0.0,
    "A4": 440.00,
    "B4": 493.88,
    "C5": 523.25,
    "D5": 587.33,
    "E5": 659.25,
    "F#5": 739.99,
    "G5": 783.99,
    "A5": 880.00,
    "B5": 987.77,
    "C#6": 1108.73,
    "D6": 1174.66,
    "E6": 1318.51,
}

CIRCLE_K_MELODY = [
    ("F#5", 0.19),
    ("D5", 0.19),
    ("A4", 0.19),
    ("D5", 0.19),
    ("E5", 0.19),
    ("A5", 0.42),
    ("REST", 0.06),
    ("E5", 0.19),
    ("F#5", 0.19),
    ("E5", 0.19),
    ("A4", 0.19),
    ("D5", 0.50),
]

EXIT_MELODY = [
    ("E5", 0.15),
    ("B4", 0.28),
]

TEST_PING_MELODY = [
    ("A5", 0.12),
    ("E6", 0.24),
]


def _bell_sample(freq: float, t: float, dur: float, bright_boost: bool) -> float:
    if freq <= 0.0:
        return 0.0
    attack = min(1.0, t / 0.006)
    decay = math.exp(-t * (4.2 / max(dur, 0.12)))
    env = attack * decay

    if bright_boost:
        val = (
            0.55 * math.sin(2.0 * math.pi * freq * t)
            + 0.45 * math.sin(2.0 * math.pi * freq * 2.0 * t)
            + 0.35 * math.sin(2.0 * math.pi * freq * 3.0 * t)
            + 0.20 * math.sin(2.0 * math.pi * freq * 4.0 * t)
        )
    else:
        val = (
            0.70 * math.sin(2.0 * math.pi * freq * t)
            + 0.32 * math.sin(2.0 * math.pi * freq * 2.0 * t)
            + 0.16 * math.sin(2.0 * math.pi * freq * 3.0 * t)
            + 0.06 * math.sin(2.0 * math.pi * freq * 4.0 * t)
        )
    return env * val


def synthesize_melody(
    melody: list[tuple[str, float]],
    sample_rate: int,
    lead_pad_ms: float = 0.0,
    bright_boost: bool = False,
    octave_shift: int = 0,
) -> list[float]:
    samples: list[float] = []

    pad_count = int(sample_rate * lead_pad_ms / 1000.0)
    if pad_count > 0:
        for i in range(pad_count):
            samples.append(0.00025 * math.sin(2.0 * math.pi * 60.0 * i / sample_rate))

    tail_sec = 0.08
    total_note_samples = sum(int(sample_rate * dur) for _, dur in melody)
    buf = [0.0] * (total_note_samples + int(sample_rate * tail_sec))

    cursor = 0
    mult = 2.0 ** octave_shift
    for note, dur in melody:
        freq = NOTE_FREQ[note] * mult
        n_frames = int(sample_rate * dur)
        ring_frames = int(sample_rate * (dur + tail_sec))
        if freq > 0.0:
            for i in range(ring_frames):
                idx = cursor + i
                if idx >= len(buf):
                    break
                buf[idx] += _bell_sample(freq, i / sample_rate, dur, bright_boost)
        cursor += n_frames

    samples.extend(buf)
    return samples


def synthesize_siren(
    sample_rate: int,
    duration_sec: float = 1.6,
    lead_pad_ms: float = 0.0,
    core2_optimized: bool = False,
) -> list[float]:
    samples: list[float] = []
    pad_count = int(sample_rate * lead_pad_ms / 1000.0)
    if pad_count > 0:
        samples.extend([0.00025] * pad_count)

    n = int(sample_rate * duration_sec)
    f_low = 2050.0 if core2_optimized else 1600.0
    f_high = 3150.0 if core2_optimized else 2700.0
    sweep_hz = 3.5

    phase = 0.0
    for i in range(n):
        t = i / sample_rate
        lfo = 0.5 * (1.0 - math.cos(2.0 * math.pi * sweep_hz * t))
        freq = f_low + (f_high - f_low) * lfo
        phase += 2.0 * math.pi * freq / sample_rate
        raw = math.sin(phase) + 0.45 * math.sin(2.0 * phase) + 0.25 * math.sin(3.0 * phase)
        fade = 1.0
        if i < int(sample_rate * 0.015):
            fade = i / (sample_rate * 0.015)
        elif i > n - int(sample_rate * 0.03):
            fade = (n - i) / (sample_rate * 0.03)
        samples.append(raw * fade)

    return samples


def highpass_one_pole(samples: list[float], sample_rate: int, cutoff_hz: float) -> list[float]:
    rc = 1.0 / (2.0 * math.pi * cutoff_hz)
    dt = 1.0 / sample_rate
    alpha = rc / (rc + dt)
    out = [0.0] * len(samples)
    prev_x = 0.0
    prev_y = 0.0
    for i, x in enumerate(samples):
        y = alpha * (prev_y + x - prev_x)
        out[i] = y
        prev_x = x
        prev_y = y
    return out


def master_audio(
    samples: list[float],
    drive: float,
    ceiling_db: float,
    sample_rate: int,
    highpass_hz: float | None = None,
) -> list[float]:
    work = highpass_one_pole(samples, sample_rate, highpass_hz) if highpass_hz else list(samples)
    peak = max((abs(x) for x in work), default=0.0)
    if peak < 1e-9:
        return work

    inv_peak = 1.0 / peak
    ceiling = 10.0 ** (ceiling_db / 20.0)
    tanh_norm = math.tanh(drive)

    mastered = []
    for x in work:
        norm_x = x * inv_peak
        comp = math.tanh(norm_x * drive) / tanh_norm
        mastered.append(max(-ceiling, min(ceiling, comp * ceiling)))
    return mastered


def write_wav_mono16(path: Path, samples: list[float], sample_rate: int) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    pcm = bytearray(len(samples) * 2)
    for i, s in enumerate(samples):
        clamped = max(-1.0, min(1.0, s))
        struct.pack_into("<h", pcm, i * 2, int(round(clamped * 32767.0)))

    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(pcm)


def rms_dbfs(samples: list[float]) -> float:
    if not samples:
        return -99.0
    mean_sq = sum(x * x for x in samples) / len(samples)
    if mean_sq <= 1e-12:
        return -99.0
    return 10.0 * math.log10(mean_sq)


def generate_all(repo_root: Path) -> dict[str, tuple[Path, float, float]]:
    maika_dir = repo_root / "nuc-server" / "assets" / "audio"
    core2_dir = repo_root / "firmware-core2" / "data"
    report: dict[str, tuple[Path, float, float]] = {}

    maika_sr = 44100
    maika_specs = {
        "circle_k.wav": master_audio(
            synthesize_melody(CIRCLE_K_MELODY, maika_sr, lead_pad_ms=150.0, bright_boost=False),
            drive=1.6,
            ceiling_db=-1.0,
            sample_rate=maika_sr,
        ),
        "exit_soft.wav": master_audio(
            synthesize_melody(EXIT_MELODY, maika_sr, lead_pad_ms=150.0, bright_boost=False),
            drive=1.2,
            ceiling_db=-5.0,
            sample_rate=maika_sr,
        ),
        "siren.wav": master_audio(
            synthesize_siren(maika_sr, duration_sec=1.6, lead_pad_ms=150.0, core2_optimized=False),
            drive=2.4,
            ceiling_db=-0.5,
            sample_rate=maika_sr,
        ),
        "test_ping.wav": master_audio(
            synthesize_melody(TEST_PING_MELODY, maika_sr, lead_pad_ms=150.0, bright_boost=False),
            drive=1.5,
            ceiling_db=-1.5,
            sample_rate=maika_sr,
        ),
    }

    for name, data in maika_specs.items():
        out = maika_dir / name
        write_wav_mono16(out, data, maika_sr)
        report[f"maika/{name}"] = (out, len(data) / maika_sr, rms_dbfs(data))

    core2_sr = 22050
    core2_specs = {
        "circle_k.wav": master_audio(
            synthesize_melody(CIRCLE_K_MELODY, core2_sr, lead_pad_ms=0.0, bright_boost=True, octave_shift=1),
            drive=2.8,
            ceiling_db=-0.4,
            sample_rate=core2_sr,
            highpass_hz=450.0,
        ),
        "exit_soft.wav": master_audio(
            synthesize_melody(EXIT_MELODY, core2_sr, lead_pad_ms=0.0, bright_boost=True, octave_shift=1),
            drive=1.8,
            ceiling_db=-4.0,
            sample_rate=core2_sr,
            highpass_hz=450.0,
        ),
        "siren.wav": master_audio(
            synthesize_siren(core2_sr, duration_sec=1.4, lead_pad_ms=0.0, core2_optimized=True),
            drive=3.4,
            ceiling_db=-0.3,
            sample_rate=core2_sr,
            highpass_hz=600.0,
        ),
        "test_ping.wav": master_audio(
            synthesize_melody(TEST_PING_MELODY, core2_sr, lead_pad_ms=0.0, bright_boost=True),
            drive=2.4,
            ceiling_db=-0.8,
            sample_rate=core2_sr,
            highpass_hz=450.0,
        ),
    }

    for name, data in core2_specs.items():
        out = core2_dir / name
        write_wav_mono16(out, data, core2_sr)
        report[f"core2/{name}"] = (out, len(data) / core2_sr, rms_dbfs(data))

    return report


def main() -> None:
    repo_root = Path(__file__).resolve().parents[2]
    report = generate_all(repo_root)
    for key, (path, dur, rms) in report.items():
        size_kb = path.stat().st_size / 1024.0
        print(f"{key:22s} | {dur:4.2f}s | {size_kb:6.1f} KB | RMS {rms:5.1f} dBFS | {path}")


if __name__ == "__main__":
    main()
