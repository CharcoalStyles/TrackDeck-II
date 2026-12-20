"""
Shared Whisper transcription — used by voice.py's ESP32/testing pipeline and
routes/transcribe.py's dashboard-facing transcription-only endpoint, so both
call the same model singleton and joining logic instead of duplicating it.

The model is loaded on first use (main.py's lifespan warms it in the
background at startup), not at import: importing this module never touches
the network, so the app and the test suite start even when the model has not
been downloaded yet.
"""
from __future__ import annotations

import threading

# Options: "tiny", "base", "small", "medium", "large-v3"
WHISPER_MODEL_SIZE = "medium"

_model = None
_lock = threading.Lock()


def get_model():
    """The Whisper model singleton, loaded strictly on CPU on first call."""
    global _model
    with _lock:
        if _model is None:
            from faster_whisper import WhisperModel

            _model = WhisperModel(WHISPER_MODEL_SIZE, device="cpu", compute_type="int8")
        return _model


def transcribe_audio(audio_path: str) -> str:
    """Transcribe the given audio file, returning the joined text (empty
    string if no speech was detected)."""
    segments, _ = get_model().transcribe(audio_path, beam_size=5)
    return " ".join(segment.text for segment in segments).strip()
