"""Narration audio: accepts one recorded clip per shot, joins the clips, and masters the result for phones."""
import hashlib
import io
import json
import math
import subprocess
import wave
from dataclasses import dataclass
from pathlib import Path

import numpy as np

from shotloom import storage

FPS = 24
PAUSE_AFTER_SHOT = 0.22
SAMPLE_BYTES = 2
LONGEST_CLIP_SECONDS = 60
# A shot outside these lengths plays, but flashes by or drags; the caller is warned and decides.
SHORT_CLIP_SECONDS, LONG_CLIP_SECONDS = 1.5, 7.0
FULL_SCALE = 32767
SILENT_BELOW = 300
CLIPPED_SAMPLES_ALLOWED = 3
TARGET_LUFS = -16.0
# About -2 dBFS: AAC encoding overshoots by a few tenths of a dB, and the film must stay under -1.5 dBTP.
LIMITER_CEILING = 0.79
OUTPUT_SAMPLE_RATE = 48000


class UnusableAudio(Exception):
    pass


@dataclass(frozen=True)
class AudioReceipt:
    audio_id: str
    seconds: float
    warnings: list[str]


def store_audio(wav_bytes: bytes) -> AudioReceipt:
    """Keeps a clip under the hash of its bytes, so sending the same clip twice stores it once."""
    audio_id = hashlib.sha256(wav_bytes).hexdigest()[:16]
    path = storage.audio_path(audio_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(wav_bytes)

    try:
        seconds, samples = read_clip(path)
    except UnusableAudio:
        path.unlink()
        raise
    return AudioReceipt(audio_id, round(seconds, 3), list_warnings(seconds, samples))


def read_clip(path: Path) -> tuple[float, np.ndarray]:
    try:
        with wave.open(str(path)) as clip:
            sample_bytes, seconds = clip.getsampwidth(), clip.getnframes() / clip.getframerate()
            samples = np.frombuffer(clip.readframes(clip.getnframes()), dtype=np.int16) if sample_bytes == SAMPLE_BYTES else None
    except (wave.Error, EOFError) as error:
        raise UnusableAudio(f"not a PCM wav file: {error}") from error

    if samples is None:
        raise UnusableAudio("the wav must be 16-bit PCM")
    if not 0 < seconds <= LONGEST_CLIP_SECONDS:
        raise UnusableAudio(f"a clip must be longer than 0 s and at most {LONGEST_CLIP_SECONDS} s")
    return seconds, samples


def list_warnings(seconds: float, samples: np.ndarray) -> list[str]:
    loudest = int(np.abs(samples.astype(np.int32)).max())
    checks = [
        (seconds < SHORT_CLIP_SECONDS, f"shorter than {SHORT_CLIP_SECONDS} s: the shot will flash by"),
        (seconds > LONG_CLIP_SECONDS, f"longer than {LONG_CLIP_SECONDS} s: the shot will drag, split the sentence"),
        (loudest < SILENT_BELOW, "silent: no voice in this clip"),
        (int((np.abs(samples.astype(np.int32)) >= FULL_SCALE).sum()) > CLIPPED_SAMPLES_ALLOWED, "clipped: the recording is distorted"),
    ]
    return [warning for found, warning in checks if found]


def make_silent_clip() -> bytes:
    """One second of silence, for checking a shot whose narration is not recorded yet."""
    file = io.BytesIO()
    with wave.open(file, "wb") as clip:
        clip.setnchannels(1)
        clip.setsampwidth(SAMPLE_BYTES)
        clip.setframerate(OUTPUT_SAMPLE_RATE)
        clip.writeframes(bytes(OUTPUT_SAMPLE_RATE * SAMPLE_BYTES))
    return file.getvalue()


def shot_seconds(audio_id: str) -> float:
    """Seconds one shot lasts: its clip plus a short pause, rounded up to whole frames."""
    with wave.open(str(storage.audio_path(audio_id))) as clip:
        spoken = clip.getnframes() / clip.getframerate()
    return math.ceil((spoken + PAUSE_AFTER_SHOT) * FPS) / FPS


def wav_format(audio_id: str) -> tuple[int, int]:
    """Channels and sample rate; every clip of one video must share them to be joined."""
    with wave.open(str(storage.audio_path(audio_id))) as clip:
        return clip.getnchannels(), clip.getframerate()


def join_narration(audio_ids: list[str], narration_path: Path) -> None:
    """Each clip is padded with silence to its shot length, so picture and voice stay in step."""
    with wave.open(str(narration_path), "wb") as narration:
        for position, audio_id in enumerate(audio_ids):
            with wave.open(str(storage.audio_path(audio_id))) as clip:
                if position == 0:
                    narration.setparams(clip.getparams())
                sound = clip.readframes(clip.getnframes())
                silent_frames = round(shot_seconds(audio_id) * clip.getframerate()) - clip.getnframes()
                narration.writeframes(sound + b"\x00" * silent_frames * SAMPLE_BYTES * clip.getnchannels())


def master_narration(narration_path: Path, mastered_path: Path) -> None:
    """Lifts the voice to the target loudness; a limiter catches the peaks that plain gain would clip."""
    gain = TARGET_LUFS - measure_loudness(narration_path)["lufs"]
    subprocess.run(
        ["ffmpeg", "-y", "-loglevel", "error", "-i", str(narration_path),
         "-af", f"volume={gain:.2f}dB,alimiter=limit={LIMITER_CEILING}:level=false",
         "-ar", str(OUTPUT_SAMPLE_RATE), str(mastered_path)],
        check=True)


def measure_loudness(media_path: Path) -> dict[str, float]:
    """Integrated loudness (LUFS) and true peak (dBTP) of a file's audio."""
    report = subprocess.run(
        ["ffmpeg", "-hide_banner", "-nostats", "-i", str(media_path), "-af", "loudnorm=print_format=json", "-f", "null", "-"],
        check=True, capture_output=True, text=True).stderr
    measured = json.loads(report[report.rindex("{"):report.rindex("}") + 1])
    return {"lufs": float(measured["input_i"]), "true_peak_dbtp": float(measured["input_tp"])}
