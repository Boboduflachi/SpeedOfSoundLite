"""SpeedOfSound pipeline engine (standalone).

ffmpeg-based audio pipeline: probe, decode test, optional non-destructive
edits (trim, silence trim, EQ, compression, limiting, fades, gain), two-pass
loudness normalization, format conversion, and verification.

This module is deliberately dependency-free (stdlib + an ffmpeg binary) so it
can run anywhere: inside the SpeedOfSound web app, from the bundled CLI
(`python -m soundpipeline ...`), or as a library in other projects. The web
app's `app/audio.py` is a thin re-export shim over this module.

Spec dict keys: lufs, tp, lra, bitrate_kbps, sample_rate, channels,
max_duration, and optionally `edits` (see build_edit_chain).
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
    env = (
        os.environ.get("SPEEDOFSOUND_FFMPEG")
        or os.environ.get("SOUNDTST_FFMPEG")
        or os.environ.get("PIPELINE_FFMPEG")
    )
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
        "or set the SPEEDOFSOUND_FFMPEG environment variable to its path."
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


def _duration_from_stderr(stderr: str) -> Optional[float]:
    m = _DURATION_RE.search(stderr or "")
    if not m:
        return None
    h, mi, s = int(m.group(1)), int(m.group(2)), float(m.group(3))
    return h * 3600 + mi * 60 + s


def probe_duration(path: str) -> Optional[float]:
    """Return media duration in seconds, or None if it cannot be read.

    Header first: `ffmpeg -i` with no output prints the container-reported
    duration and exits instantly — over-length files are rejected without
    decoding them. Streams whose headers carry no duration (raw ADTS and
    friends) fall back to a bounded decode-to-null probe."""
    try:
        proc = _run(["-v", "info", "-nostats", "-i", path])
        header_duration = _duration_from_stderr(proc.stderr or "")
    except subprocess.TimeoutExpired:
        header_duration = None
    if header_duration is not None:
        return header_duration
    try:
        proc = _run(["-v", "info", "-nostats", "-i", path, "-f", "null", "-"], timeout=60)
    except subprocess.TimeoutExpired:
        return None
    return _duration_from_stderr(proc.stderr or "")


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


PRESETS = {
    "twitch": {"lufs": -20.0, "tp": -1.5, "lra": 11.0, "bitrate_kbps": 192,
               "sample_rate": 44100, "channels": 2, "max_duration": 10.0},
    "twitch-loud": {"lufs": -16.0, "tp": -1.5, "lra": 11.0, "bitrate_kbps": 192,
                    "sample_rate": 44100, "channels": 2, "max_duration": 10.0},
    "youtube": {"lufs": -14.0, "tp": -1.0, "lra": 11.0, "bitrate_kbps": 192,
                "sample_rate": 44100, "channels": 2, "max_duration": 60.0},
    "podcast": {"lufs": -16.0, "tp": -1.5, "lra": 11.0, "bitrate_kbps": 128,
                "sample_rate": 44100, "channels": 1, "max_duration": 3600.0},
}


def _f(edits: dict, key: str, default: float = 0.0) -> float:
    try:
        return float(edits.get(key, default) or 0.0)
    except (TypeError, ValueError):
        return default


def _clean_segments(raw, duration: float | None) -> list[tuple[float, float | None]]:
    """Sanitize kept-range segments [[start, end], ...] in seconds.

    Ranges are clamped to [0, duration] when known, sorted, and merged
    where they overlap. A single full-range segment means "no cuts" and
    yields []. `end=None` means "to EOF".
    """
    if not isinstance(raw, (list, tuple)):
        return []
    inf = float("inf")
    ranges: list[tuple[float, float]] = []
    for item in raw:
        try:
            s = float(item[0])
            e = float(item[1]) if item[1] not in (None, "") else inf
        except (TypeError, ValueError, IndexError, KeyError):
            continue
        s = max(0.0, s)
        if duration is not None:
            s = min(s, duration)
            e = min(e, duration)
        if e <= s:
            continue
        ranges.append((s, e))
    if not ranges:
        return []
    ranges.sort()
    merged = [list(ranges[0])]
    for s, e in ranges[1:]:
        if s <= merged[-1][1]:
            merged[-1][1] = max(merged[-1][1], e)
        else:
            merged.append([s, e])
    if len(merged) == 1 and merged[0][0] <= 0.001 and (
        merged[0][1] == inf or (duration is not None and merged[0][1] >= duration - 0.001)
    ):
        return []
    return [(s, None if e == inf else e) for s, e in merged]


def _segments_filter(segments: list[tuple[float, float | None]]) -> str:
    """One -af graph fragment keeping only `segments`, glued with concat."""
    def _trim(s: float, e: float | None) -> str:
        spec = f"atrim=start={s:g}"
        if e is not None:
            spec += f":end={e:g}"
        return spec + ",asetpts=PTS-STARTPTS"

    if len(segments) == 1:
        return _trim(*segments[0])
    parts = [f"asplit={len(segments)}" + "".join(f"[sp{i}]" for i in range(len(segments)))]
    for i, (s, e) in enumerate(segments):
        parts.append(f"[sp{i}]{_trim(s, e)}[sg{i}]")
    parts.append(
        "".join(f"[sg{i}]" for i in range(len(segments)))
        + f"concat=n={len(segments)}:v=0:a=1"
    )
    return ";".join(parts)


def build_edit_chain(edits: dict | None, duration: float | None = None) -> list[str]:
    """Build the ffmpeg filter chain for non-destructive manual edits.

    Supported edits (all optional):
      trim_start, trim_end        seconds (absolute; end omitted = to EOF)
      segments                    kept ranges [[start, end], ...] in seconds;
                                  everything outside them is cut and the rest
                                  glued together (overrides trim_start/end)
      silence_trim                bool: strip leading/trailing silence
      eq_low, eq_mid, eq_high     dB gains for low shelf / peaking / high shelf
      eq_60, eq_250, eq_1k, eq_4k, eq_12k
                                  5-band EQ peaking gains (Hz) at approval
      comp_enabled                bool; comp_threshold (dB), comp_ratio,
                                  comp_attack (ms), comp_release (ms)
      limiter_enabled             bool; limiter_ceiling (dBFS, default -1.5)
      gain_db                     overall gain applied BEFORE final loudnorm
      fade_in_ms, fade_out_ms     milliseconds
      speed                       playback speed factor (atempo, 0.5-2.0)
      hp_freq, lp_freq            high-pass / low-pass cutoff Hz (0 = off)
      noise_enabled               bool; noise_nr (afftdn 0-97), noise_floor (dB)
      gate_enabled                bool; gate_threshold (dB), gate_ratio,
                                  gate_attack / gate_release (ms)
    """
    edits = edits or {}
    chain: list[str] = []
    segments = _clean_segments(edits.get("segments"), duration)
    if segments:
        chain.append(_segments_filter(segments))
        effective = (
            sum((e if e is not None else duration) - s for s, e in segments)
            if duration is not None
            else None
        )
    else:
        start = max(0.0, _f(edits, "trim_start"))
        end_raw = edits.get("trim_end")
        try:
            end = float(end_raw) if end_raw not in (None, "") else None
        except (TypeError, ValueError):
            end = None
        if end is not None and duration is not None:
            end = min(end, duration)
        if start > 0 or end is not None:
            spec = f"atrim=start={start:g}"
            if end is not None:
                spec += f":end={end:g}"
            chain.append(spec)
            chain.append("asetpts=PTS-STARTPTS")
        effective = duration
        if duration is not None:
            effective = max(0.0, (end if end is not None else duration) - start)
    if edits.get("silence_trim"):
        chain.append("silenceremove=start_periods=1:start_threshold=-50dB:start_silence=0.05")
        chain.append("areverse")
        chain.append("silenceremove=start_periods=1:start_threshold=-50dB:start_silence=0.05")
        chain.append("areverse")
    speed = _f(edits, "speed", 1.0)
    if speed and abs(speed - 1.0) > 0.001:
        speed = min(2.0, max(0.5, speed))
        chain.append(f"atempo={speed:g}")
        if effective is not None:
            effective = effective / speed
    hp_freq = _f(edits, "hp_freq")
    if hp_freq > 0:
        chain.append(f"highpass=f={hp_freq:g}")
    lp_freq = _f(edits, "lp_freq")
    if lp_freq > 0:
        chain.append(f"lowpass=f={lp_freq:g}")
    for _band_key, _band_freq in (("eq_60", 60), ("eq_250", 250), ("eq_1k", 1000),
                                  ("eq_4k", 4000), ("eq_12k", 12000)):
        _band_gain = _f(edits, _band_key)
        if abs(_band_gain) > 0.01:
            chain.append(f"equalizer=frequency={_band_freq}:width_type=o:width=1:gain={_band_gain:g}")
    eq_low = _f(edits, "eq_low")
    if abs(eq_low) > 0.01:
        chain.append(f"lowshelf=frequency=100:gain={eq_low:g}")
    eq_mid = _f(edits, "eq_mid")
    if abs(eq_mid) > 0.01:
        chain.append(f"equalizer=frequency=1000:width_type=o:width=1:gain={eq_mid:g}")
    eq_high = _f(edits, "eq_high")
    if abs(eq_high) > 0.01:
        chain.append(f"highshelf=frequency=8000:gain={eq_high:g}")
    if edits.get("noise_enabled"):
        nr = int(round(min(97.0, max(0.0, _f(edits, "noise_nr", 12.0)))))
        nf = min(-20.0, max(-80.0, _f(edits, "noise_floor", -50.0)))
        chain.append(f"afftdn=nr={nr}:nf={nf:g}")
    if edits.get("gate_enabled"):
        thr_db = min(-20.0, max(-80.0, _f(edits, "gate_threshold", -45.0)))
        thr = 10 ** (thr_db / 20.0)
        gratio = min(20.0, max(1.0, _f(edits, "gate_ratio", 4.0) or 4.0))
        gattack = min(2000.0, max(0.0, _f(edits, "gate_attack", 10.0)))
        grelease = min(5000.0, max(1.0, _f(edits, "gate_release", 250.0) or 250.0))
        chain.append(
            f"agate=threshold={thr:.6f}:ratio={gratio:g}:attack={gattack:g}:release={grelease:g}"
        )
    if edits.get("comp_enabled"):
        thr_db = _f(edits, "comp_threshold", -18.0)
        thr = 10 ** (thr_db / 20.0)
        ratio = min(20.0, max(1.0, _f(edits, "comp_ratio", 3.0) or 3.0))
        attack = _f(edits, "comp_attack", 20.0) or 20.0
        release = _f(edits, "comp_release", 200.0) or 200.0
        chain.append(
            f"acompressor=threshold={thr:.4f}:ratio={ratio:g}:attack={attack:g}:release={release:g}:knee=2"
        )
    if edits.get("limiter_enabled"):
        ceil_db = _f(edits, "limiter_ceiling", -1.5)
        if edits.get("limiter_ceiling") in (None, ""):
            ceil_db = -1.5
        ceil = 10 ** (ceil_db / 20.0)
        chain.append(f"alimiter=limit={ceil:.4f}:level=false")
    gain_db = _f(edits, "gain_db")
    if abs(gain_db) > 0.01:
        chain.append(f"volume={gain_db:g}dB")
    fade_in = max(0.0, _f(edits, "fade_in_ms")) / 1000.0
    if fade_in > 0:
        chain.append(f"afade=t=in:st=0:d={fade_in:g}")
    fade_out = max(0.0, _f(edits, "fade_out_ms")) / 1000.0
    if fade_out > 0 and effective is not None:
        chain.append(f"afade=t=out:st={max(0.0, effective - fade_out):g}:d={fade_out:g}")
    return chain


__all__ = [
    "PRESETS", "build_edit_chain", "decode_test", "find_ffmpeg",
    "measure_loudness", "normalize", "probe_duration", "process_file",
]


#: Output container formats the encoder can produce, mapped to the ffmpeg
#: audio codec arguments (the `{bitrate}` placeholder is filled per encode;
#: lossless formats ignore the bitrate).
OUTPUT_FORMATS: dict[str, list[str]] = {
    "mp3": ["-codec:a", "libmp3lame", "-b:a", "{bitrate}k"],
    "wav": ["-codec:a", "pcm_s16le"],
    "m4a": ["-codec:a", "aac", "-b:a", "{bitrate}k", "-movflags", "+faststart"],
    "aac": ["-codec:a", "aac", "-b:a", "{bitrate}k"],
    "ogg": ["-codec:a", "libvorbis", "-b:a", "{bitrate}k"],
    "opus": ["-codec:a", "libopus", "-b:a", "{bitrate}k"],
    # flac needs an explicit -frame_size: after loudnorm (192 kHz internal)
    # the encoder otherwise computes an invalid block size and refuses to open.
    "flac": ["-codec:a", "flac", "-frame_size", "4096"],
}


def resolve_output_format(spec_format: str | None, dst: str) -> str:
    """Pick the encode format: explicit spec value, else the destination
    file extension, else mp3. Unknown values fall back to mp3."""
    fmt = (spec_format or "").strip().lower().lstrip(".")
    if fmt not in OUTPUT_FORMATS:
        ext = dst.rsplit(".", 1)[-1].lower() if "." in dst else ""
        fmt = ext if ext in OUTPUT_FORMATS else "mp3"
    return fmt


def normalize(
    src: str,
    dst: str,
    lufs: float,
    tp: float,
    lra: float,
    bitrate_kbps: int,
    sample_rate: int,
    channels: int,
    edits: dict | None = None,
    duration: float | None = None,
    output_format: str | None = None,
) -> str:
    """Equalize loudness to the target and encode to the target spec.

    Two-pass loudnorm for accuracy; falls back to single-pass if the
    measurement pass fails. Returns an error message on failure, else ''.
    The output is really transcoded to `output_format` (mp3/wav/m4a/flac/
    ogg/opus/aac), inferred from the destination extension when omitted.
    """
    common = {
        "I": f"{lufs:g}",
        "TP": f"{tp:g}",
        "LRA": f"{lra:g}",
    }
    chain = build_edit_chain(edits, duration)
    prefix = (",".join(chain) + ",") if chain else ""

    # --- pass 1: measure ----------------------------------------------------
    measured = None
    try:
        proc = _run(
            ["-v", "info", "-i", src, "-af", f"{prefix}loudnorm=print_format=json:{_fmt(common)}", "-f", "null", "-"]
        )
        if proc.returncode == 0:
            measured = _parse_loudnorm_json(proc.stderr)
    except subprocess.TimeoutExpired:
        measured = None

    # --- pass 2: apply ------------------------------------------------------
    fmt = resolve_output_format(output_format, dst)
    # Some encoders only accept specific sample rates (libopus: 8/12/16/24/48
    # kHz — the 44.1 kHz default would fail outright; libmp3lame: its MPEG
    # rate table) and cap the bitrate. Snap/clamp instead of failing the
    # whole submission because of an incompatible spec combination.
    _OPUS_RATES = (8000, 12000, 16000, 24000, 48000)
    _LAME_RATES = (8000, 11025, 12000, 16000, 22050, 24000, 32000, 44100, 48000)
    if fmt == "opus" and sample_rate not in _OPUS_RATES:
        sample_rate = 48000
    elif fmt == "mp3" and sample_rate not in _LAME_RATES:
        sample_rate = min(_LAME_RATES, key=lambda r: (abs(r - sample_rate), r))
    elif fmt in ("aac", "m4a") and sample_rate > 96000:
        sample_rate = 96000
    _BITRATE_MAX = {"mp3": 320, "opus": 512, "aac": 512, "m4a": 512, "ogg": 500}
    if fmt in _BITRATE_MAX:
        bitrate_kbps = min(bitrate_kbps, _BITRATE_MAX[fmt])
    codec_args = [a.format(bitrate=bitrate_kbps) for a in OUTPUT_FORMATS[fmt]]
    encode = ["-ar", str(sample_rate), "-ac", str(channels), *codec_args]
    if measured:
        args = [
            "-i", src,
            "-af",
            prefix + "loudnorm="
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
        args = ["-i", src, "-af", f"{prefix}loudnorm={_fmt(common)}", *encode, "-y", dst]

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
    edits = spec.get("edits") or {}
    if duration is None:
        # Repair attempt: some files don't probe (odd containers/headers)
        # yet still decode. Transcode + normalize anyway — absolute trims
        # still apply, and the output is probed/verified below like any
        # other file (including the max-duration check on the result).
        effective = None
    else:
        _segs = _clean_segments(edits.get("segments"), duration)
        if _segs:
            effective = sum((e if e is not None else duration) - s for s, e in _segs)
        else:
            _ts = max(0.0, _f(edits, "trim_start"))
            _te = edits.get("trim_end")
            try:
                effective = (float(_te) if _te not in (None, "") else duration) - _ts
            except (TypeError, ValueError):
                effective = duration
        effective = max(0.0, min(effective, duration))
        if effective > max_duration:
            result["error"] = (
                f"Duration {effective:.1f}s exceeds the maximum of {max_duration:g}s."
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
        edits=edits,
        duration=duration,
        output_format=spec.get("output_format"),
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
