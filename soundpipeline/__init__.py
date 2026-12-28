"""SpeedOfSound audio pipeline — standalone, configurable, dependency-light.

Core API:
    from soundpipeline import process_file, PRESETS
    result = process_file("in.mp3", "out.mp3", {**PRESETS["twitch"], "edits": {...}})

CLI:
    python -m soundpipeline in.mp3 --preset twitch --out out.mp3 --json
"""
from .engine import (
    PRESETS,
    build_edit_chain,
    decode_test,
    find_ffmpeg,
    measure_loudness,
    normalize,
    probe_duration,
    process_file,
)

__all__ = [
    "PRESETS",
    "build_edit_chain",
    "decode_test",
    "find_ffmpeg",
    "measure_loudness",
    "normalize",
    "probe_duration",
    "process_file",
]
