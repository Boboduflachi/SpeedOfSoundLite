"""Command-line front door for the pipeline.

Examples:
    python -m soundpipeline clip.wav --preset twitch
    python -m soundpipeline clip.wav --lufs -16 --trim-end 8 --eq-high 2 --json
"""
from __future__ import annotations

import argparse
import json
import os
import sys

from .engine import PRESETS, process_file


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(prog="soundpipeline", description="Check, edit and loudness-normalize an audio file.")
    ap.add_argument("input", help="input audio file")
    ap.add_argument("--out", help="output file (default: <input>.processed.mp3)")
    ap.add_argument("--preset", choices=sorted(PRESETS), default="twitch", help="spec preset (default: twitch)")
    ap.add_argument("--lufs", type=float, help="override target loudness LUFS")
    ap.add_argument("--true-peak", type=float, help="override true-peak ceiling dBFS")
    ap.add_argument("--lra", type=float, help="override loudness range")
    ap.add_argument("--bitrate", type=int, help="override bitrate kbps")
    ap.add_argument("--sample-rate", type=int, help="override sample rate Hz")
    ap.add_argument("--channels", type=int, choices=(1, 2), help="override channel count")
    ap.add_argument("--max-seconds", type=float, help="override max duration seconds")
    # Manual edits
    ap.add_argument("--trim-start", type=float, default=0.0)
    ap.add_argument("--trim-end", type=float, help="absolute end time in seconds")
    ap.add_argument("--silence-trim", action="store_true", help="strip leading/trailing silence")
    ap.add_argument("--eq-low", type=float, default=0.0, help="low shelf gain dB")
    ap.add_argument("--eq-mid", type=float, default=0.0, help="mid peaking gain dB")
    ap.add_argument("--eq-high", type=float, default=0.0, help="high shelf gain dB")
    ap.add_argument("--comp", action="store_true", help="enable compressor")
    ap.add_argument("--comp-threshold", type=float, default=-18.0, help="compressor threshold dB")
    ap.add_argument("--comp-ratio", type=float, default=3.0, help="compressor ratio")
    ap.add_argument("--comp-attack", type=float, default=20.0, help="compressor attack ms")
    ap.add_argument("--comp-release", type=float, default=200.0, help="compressor release ms")
    ap.add_argument("--limiter", action="store_true", help="enable peak limiter")
    ap.add_argument("--limiter-ceiling", type=float, default=-1.5, help="limiter ceiling dBFS")
    ap.add_argument("--gain-db", type=float, default=0.0, help="overall gain dB (before final loudnorm)")
    ap.add_argument("--fade-in-ms", type=float, default=0.0)
    ap.add_argument("--fade-out-ms", type=float, default=0.0)
    ap.add_argument("--json", action="store_true", help="print the JSON report")
    return ap


def default_out(src: str) -> str:
    stem, _ = os.path.splitext(src)
    return f"{stem}.processed.mp3"


def main(argv=None) -> int:
    args = build_parser().parse_args(argv)
    spec = dict(PRESETS[args.preset])
    overrides = {
        "lufs": args.lufs, "tp": args.true_peak, "lra": args.lra,
        "bitrate_kbps": args.bitrate, "sample_rate": args.sample_rate,
        "channels": args.channels, "max_duration": args.max_seconds,
    }
    for key, value in overrides.items():
        if value is not None:
            spec[key] = value
    edits = {
        "trim_start": args.trim_start,
        "trim_end": args.trim_end,
        "silence_trim": args.silence_trim,
        "eq_low": args.eq_low, "eq_mid": args.eq_mid, "eq_high": args.eq_high,
        "comp_enabled": args.comp, "comp_threshold": args.comp_threshold,
        "comp_ratio": args.comp_ratio, "comp_attack": args.comp_attack,
        "comp_release": args.comp_release,
        "limiter_enabled": args.limiter, "limiter_ceiling": args.limiter_ceiling,
        "gain_db": args.gain_db,
        "fade_in_ms": args.fade_in_ms, "fade_out_ms": args.fade_out_ms,
    }
    spec["edits"] = edits
    out = args.out or default_out(args.input)
    result = process_file(args.input, out, spec)
    result["output"] = out
    result["preset"] = args.preset
    if args.json:
        print(json.dumps(result, indent=2))
    else:
        if result["ok"]:
            print(f"OK  {out}  ({result['duration_seconds']:.1f}s, {result['loudness_lufs']:.1f} LUFS)")
        else:
            print(f"FAILED: {result['error']}", file=sys.stderr)
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
