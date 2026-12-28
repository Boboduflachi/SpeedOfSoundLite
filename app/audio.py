"""Compatibility shim — the pipeline engine lives in `soundpipeline/`.

The standalone package (see ../../soundpipeline) holds the ffmpeg engine so
it can be used as a library/CLI in other projects; the web app imports it
through this shim to keep existing `from . import audio` call sites working.
"""
from __future__ import annotations

import os
import sys

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from soundpipeline.engine import *  # noqa: F401,F403,E402
from soundpipeline.engine import (  # noqa: E402
    PRESETS,
    build_edit_chain,
    decode_test,
    find_ffmpeg,
    measure_loudness,
    normalize,
    OUTPUT_FORMATS,
    probe_duration,
    process_file,
    resolve_output_format,
)
