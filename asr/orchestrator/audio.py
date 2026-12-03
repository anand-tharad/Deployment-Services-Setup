# SPDX-License-Identifier: Apache-2.0
"""Decode and canonicalize uploaded audio exactly once per request.

Both consumers are served from a single decode: RC3 needs float32 mono for the
native SDK, RC6 needs the same samples as PCM16 bytes for its WebSocket. Doing
it twice would be both wasted work and a correctness risk, since the two
branches must be compared on identical audio.
"""

from __future__ import annotations

import array
import contextlib
import ctypes
import io
import subprocess
import wave
from dataclasses import dataclass

MODEL_RATE = 16000


class AudioError(ValueError):
    """Input could not be decoded. Maps to 400, not 500."""


@dataclass
class CanonicalAudio:
    pcm16: bytes                 # little-endian int16 mono @ MODEL_RATE, for RC6
    samples: ctypes.Array        # c_float mono @ MODEL_RATE, for the RC3 SDK
    sample_rate: int
    duration_s: float

    @property
    def frame_count(self) -> int:
        return len(self.samples)


def _wav_is_canonical(data: bytes) -> bool:
    """True when the upload is already PCM16 mono at the model rate."""
    try:
        with contextlib.closing(wave.open(io.BytesIO(data), "rb")) as handle:
            return (
                handle.getnchannels() == 1
                and handle.getsampwidth() == 2
                and handle.getframerate() == MODEL_RATE
                and handle.getcomptype() == "NONE"
            )
    except Exception:
        return False


def _read_canonical_wav(data: bytes) -> bytes:
    with contextlib.closing(wave.open(io.BytesIO(data), "rb")) as handle:
        return handle.readframes(handle.getnframes())


def _transcode(data: bytes, timeout_s: float) -> bytes:
    """Anything -> raw PCM16 mono @ MODEL_RATE via ffmpeg, on stdin/stdout.

    Raw output rather than a WAV container so there is no header to re-parse,
    and no temporary file to clean up or leak.
    """
    command = [
        "ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error",
        "-i", "pipe:0",
        "-vn", "-ac", "1", "-ar", str(MODEL_RATE),
        "-f", "s16le", "-acodec", "pcm_s16le",
        "pipe:1",
    ]
    try:
        proc = subprocess.run(
            command, input=data, capture_output=True, timeout=timeout_s, check=False
        )
    except FileNotFoundError:
        raise AudioError("ffmpeg is not installed; it is required to decode non-WAV uploads")
    except subprocess.TimeoutExpired:
        raise AudioError("audio decoding timed out")
    if proc.returncode != 0 or not proc.stdout:
        detail = proc.stderr.decode("utf-8", "replace").strip()[-400:]
        raise AudioError("could not decode audio" + (": " + detail if detail else ""))
    return proc.stdout


def _to_float32(pcm16: bytes) -> ctypes.Array:
    pcm = array.array("h")
    pcm.frombytes(pcm16)
    samples = (ctypes.c_float * len(pcm))()
    # Scale by 32768 so full-scale negative maps to exactly -1.0, matching the
    # runtime's own WAV reader.
    for i, value in enumerate(pcm):
        samples[i] = value / 32768.0
    return samples


def canonicalize(
    data: bytes, decode_timeout_s: float = 60.0, min_duration_s: float = 0.05
) -> CanonicalAudio:
    """Decode an upload to the one representation both branches consume."""
    if not data:
        raise AudioError("empty upload")

    # Skip ffmpeg when the upload is already exactly what the model wants,
    # which is the common case for a recorded-and-trimmed pipeline.
    if _wav_is_canonical(data):
        pcm16 = _read_canonical_wav(data)
    else:
        pcm16 = _transcode(data, decode_timeout_s)

    if len(pcm16) < 2:
        raise AudioError("decoded audio contains no samples")
    if len(pcm16) % 2:
        pcm16 = pcm16[:-1]  # drop a trailing half-sample rather than misalign

    duration_s = (len(pcm16) // 2) / float(MODEL_RATE)
    if duration_s < min_duration_s:
        raise AudioError("audio is %.3fs, shorter than the %.3fs minimum"
                         % (duration_s, min_duration_s))

    return CanonicalAudio(
        pcm16=pcm16,
        samples=_to_float32(pcm16),
        sample_rate=MODEL_RATE,
        duration_s=duration_s,
    )
