"""Bot-ready index of approved sounds.

Every time a submission is processed, approved, rejected, or deleted, this
module regenerates:
- `bot_index/sounds.json`  — a file the Twitch bot on the streamer's
  Raspberry Pi can read directly, and
- `/api/sounds.json`       — the same data over HTTP.

The bot resolves `!<name>` (public sounds) and `#<name>` (owner-only sounds);
`owner` is stored per submission so private playback can be enforced.
"""
from __future__ import annotations

import json
import os

from .config import resolve_path
from .database import now_iso


def build_index(submissions: list[dict]) -> dict:
    sounds = []
    for s in submissions:
        if s.get("status") != "approved":
            continue
        sounds.append(
            {
                "name": s.get("command") or s["name"],
                "owner": s["submitter"],
                "public": s["visibility"] == "public",
                "file_url": s.get("file_url") or "",
                "local_path": s.get("_local_path") or "",
                "description": s.get("description") or "",
                "citb": bool(s.get("citb")),
            }
        )
    return {
        "generated_at": now_iso(),
        "count": len(sounds),
        "sounds": sorted(sounds, key=lambda x: x["name"]),
    }


def update_index(settings: dict, submissions: list[dict]) -> str:
    """Write the index file. Returns an error message, or '' on success."""
    if not (settings.get("bot_index_enabled", "true").strip().lower()
            in ("1", "true", "yes", "on")):
        return ""
    path = resolve_path(settings.get("bot_index_path", "bot_index/sounds.json"))
    index = build_index(submissions)
    try:
        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
        with open(path, "w", encoding="utf-8") as fh:
            json.dump(index, fh, indent=2)
    except OSError as exc:
        return f"Could not write bot index: {exc}"
    return ""
