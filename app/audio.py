"""ffmpeg-based audio pipeline: probe, decode test, loudness normalization,
format conversion, and verification.

Everything is driven by a single ffmpeg binary (no ffprobe required):
- probe_duration    parses the input summary from `ffmpeg -i`
- decode_test       full decode to null; any error means the file won't play
- measure_loudness  ebur128 analysis → integrated loudness (LUFS) + true peak
- normalize         two-pass loudnorm to the admin-configured target, then
                    re-encode to the target format/bitrate/sample rate
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from typing import Optional, Tuple

# ---------------------------------------------------------------------------
# ffmpeg discovery
# ---------------------------------------------------------------------------
_FFMPEG_CACHE: Optional[str] = None


def find_ffmpeg() -> str:
    """Locate an ffmpeg binary: env override → system PATH → bundled static."""
    global _FFMPEG_CACHE
    if _FFMPEG_CACHE:
        return _FFMPEG_CACHE

    candidates = []
    env = os.environ.get("SOUNDTST_FFMPEG")
    if env:
        candidates.append(env)
    system = shutil.which("ffmpeg")
    if system:
        candidates.append(system)
    try:  # imageio-ffmpeg ships a static ffmpeg (installed via requirements)
        import imageio_ffmpeg

        candidates.append(imageio_ffmpeg.get_ffmpeg_exe())
    except Exception:
        pass

    for path in candidates:
        if path and os.path.exists(path):
            _FFMPEG_CACHE = path
            return path
    raise RuntimeError(
        "ffmpeg was not found. Install it on the server (e.g. `apt install ffmpeg`) "
        "or set the SOUNDTST_FFMPEG environment variable to its path."
    )


def _run(args: list[str], timeout: int = 180) -> subprocess.CompletedProcess:
    return subprocess.run(
        [find_ffmpeg(), "-hide_banner", *args],
        capture_output=True,
        text=True,
        timeout=timeout,
    )


# ---------------------------------------------------------------------------
# Probing
# ---------------------------------------------------------------------------
_DURATION_RE = re.compile(r"Duration:\s*(\d+):(\d+):(\d+(?:\.\d+)?)")


def probe_duration(path: str) -> Optional[float]:
    """Return media duration in seconds, or None if it cannot be read."""
    try:
        proc = _run(["-v", "info", "-nostats", "-i", path, "-f", "null", "-"])
    except subprocess.TimeoutExpired:
        return None
    m = _DURATION_RE.search(proc.stderr or "")
    if not m:
        return None
    h, mi, s = int(m.group(1)), int(m.group(2)), float(m.group(3))
    return h * 3600 + mi * 60 + s


def decode_test(path: str) -> Tuple[bool, str]:
    """Full decode test. Returns (ok, ffmpeg_error_message)."""
    try:
        proc = _run(["-v", "error", "-xerror", "-i", path, "-f", "null", "-"])
    except subprocess.TimeoutExpired:
        return False, "ffmpeg timed out while decoding the file."
    err = (proc.stderr or "").strip()
    return proc.returncode == 0, err


# ---------------------------------------------------------------------------
# Loudness
# ---------------------------------------------------------------------------
_I_RE = re.compile(r"I:\s*(-?\d+(?:\.\d+)?)\s*LUFS")
_TP_RE = re.compile(r"TP:\s*(-?\d+(?:\.\d+)?)\s*dBFS")


def measure_loudness(path: str) -> Tuple[Optional[float], Optional[float]]:
    """ebur128 analysis → (integrated_loudness_LUFS, true_peak_dBFS)."""
    try:
        proc = _run(["-v", "info", "-i", path, "-af", "ebur128=peak=true", "-f", "null", "-"])
    except subprocess.TimeoutExpired:
        return None, None
    out = proc.stderr or ""
    i_matches = _I_RE.findall(out)
    tp_matches = _TP_RE.findall(out)
    loud = float(i_matches[-1]) if i_matches else None
    peak = float(tp_matches[-1]) if tp_matches else None
    return loud, peak


def _parse_loudnorm_json(stderr: str) -> Optional[dict]:
    """Pull the loudnorm measurement JSON block out of ffmpeg stderr."""
    for match in re.finditer(r"\{[^{}]*\}", stderr or ""):
        try:
            data = json.loads(match.group(0))
        except json.JSONDecodeError:
            continue
        if "input_i" in data:
            return data
    return None


def normalize(
    src: str,
    dst: str,
    lufs: float,
    tp: float,
    lra: float,
    bitrate_kbps: int,
    sample_rate: int,
    channels: int,
) -> str:
    """Equalize loudness to the target and encode to the target spec.

    Two-pass loudnorm for accuracy; falls back to single-pass if the
    measurement pass fails. Returns an error message on failure, else ''.
    """
    common = {
        "I": f"{lufs:g}",
        "TP": f"{tp:g}",
        "LRA": f"{lra:g}",
    }

    # --- pass 1: measure ----------------------------------------------------
    measured = None
    try:
        proc = _run(
            ["-v", "info", "-i", src, "-af", f"loudnorm=print_format=json:{_fmt(common)}", "-f", "null", "-"]
        )
        if proc.returncode == 0:
            measured = _parse_loudnorm_json(proc.stderr)
    except subprocess.TimeoutExpired:
        measured = None

    # --- pass 2: apply ------------------------------------------------------
    encode = ["-ar", str(sample_rate), "-ac", str(channels), "-b:a", f"{bitrate_kbps}k"]
    if measured:
        args = [
            "-i", src,
            "-af",
            "loudnorm="
            + _fmt({
                **common,
                "measured_I": f"{float(measured['input_i']):g}",
                "measured_TP": f"{float(measured['input_tp']):g}",
                "measured_LRA": f"{float(measured['input_lra']):g}",
                "measured_thresh": f"{float(measured['input_thresh']):g}",
                "offset": f"{float(measured['target_offset']):g}",
                "linear": "true",
            }),
            *encode,
            "-y", dst,
        ]
    else:
        args = ["-i", src, "-af", f"loudnorm={_fmt(common)}", *encode, "-y", dst]

    try:
        proc = _run(args)
    except subprocess.TimeoutExpired:
        return "ffmpeg timed out during normalization."
    if proc.returncode != 0 or not os.path.exists(dst):
        err = (proc.stderr or "").strip()
        return f"Normalization failed: {err[-500:] or 'ffmpeg exited with an error.'}"
    return ""


def _fmt(params: dict) -> str:
    return ":".join(f"{k}={v}" for k, v in params.items())


# ---------------------------------------------------------------------------
# One-shot pipeline used by processing.py
# ---------------------------------------------------------------------------
def process_file(src: str, dst: str, spec: dict) -> dict:
    """Run the full check → normalize → verify pipeline.

    Returns a dict:
      {
        "ok": bool,
        "error": str,               # '' when ok
        "duration_seconds": float | None,
        "loudness_lufs": float | None,
        "raw_decode_ok": bool,
      }
    """
    result = {
        "ok": False,
        "error": "",
        "duration_seconds": None,
        "loudness_lufs": None,
        "raw_decode_ok": False,
    }

    duration = probe_duration(src)
    result["duration_seconds"] = duration

    max_duration = float(spec["max_duration"])
    if duration is None:
        result["error"] = "Could not read the audio file (unsupported format or corrupted)."
        return result
    if duration > max_duration:
        result["error"] = (
            f"Duration {duration:.1f}s exceeds the maximum of {max_duration:g}s."
        )
        return result

    raw_ok, raw_err = decode_test(src)
    result["raw_decode_ok"] = raw_ok
    if not raw_ok:
        # The requirement: if the file has encoding problems, convert it to a
        # proper format/bitrate so it plays — we still attempt the full
        # normalize/transcode below; if that also fails we report it.
        pass

    err = normalize(
        src,
        dst,
        lufs=float(spec["lufs"]),
        tp=float(spec["tp"]),
        lra=float(spec["lra"]),
        bitrate_kbps=int(spec["bitrate_kbps"]),
        sample_rate=int(spec["sample_rate"]),
        channels=int(spec["channels"]),
    )
    if err:
        prefix = "The uploaded file has encoding problems and could not be repaired. " if not raw_ok else ""
        result["error"] = prefix + err
        return result

    # --- verify the produced file -------------------------------------------
    ok, err_text = decode_test(dst)
    if not ok:
        result["error"] = (
            "The converted file failed its playback test. "
            f"ffmpeg reported: {err_text[-400:] or 'decode error'}"
        )
        return result

    out_duration = probe_duration(dst)
    if out_duration is not None and out_duration > max_duration:
        result["error"] = (
            f"Converted file is {out_duration:.1f}s, exceeding the maximum of {max_duration:g}s."
        )
        return result

    measured_i, _ = measure_loudness(dst)
    if measured_i is None:
        result["error"] = "Loudness verification could not be measured on the converted file."
        return result
    result["loudness_lufs"] = measured_i
    if abs(measured_i - float(spec["lufs"])) > 3.0:
        result["error"] = (
            f"Loudness verification failed: measured {measured_i:.1f} LUFS, "
            f"target {float(spec['lufs']):g} LUFS."
        )
        return result

    result["ok"] = True
    result["duration_seconds"] = out_duration if out_duration is not None else duration
    return result
