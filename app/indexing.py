"""Bot-ready index of approved sounds.

Every time a submission is processed, approved, rejected, or deleted, this
module regenerates:
- `bot_index/sounds.json`  — a file the Twitch bot on the streamer's
  Raspberry Pi can read directly, and
- `/api/sounds.json`       — the same data over HTTP.

The bot resolves `!<name>` (public sounds) and `#<name>` (owner-only sounds);
`owner` is stored per submission so private playback can be enforced.

The index *file* is for a bot running where the sound files are, so it
carries server-local paths and direct file URLs. The HTTP feed
(`/api/sounds.json`) is unauthenticated, so `public_feed=True` strips
server paths entirely and withholds private sounds' file URLs.
"""
from __future__ import annotations

import json
import os

from .config import effective_modules, resolve_path
from .database import now_iso


def build_index(submissions: list[dict], public_feed: bool = False) -> dict:
    sounds = []
    for s in submissions:
        if s.get("status") != "approved":
            continue
        is_public = s["visibility"] == "public"
        sounds.append(
            {
                "name": s.get("command") or s["name"],
                "owner": s["submitter"],
                "public": is_public,
                # The public HTTP feed must not hand out server filesystem
                # paths, nor URLs for private sounds.
                "file_url": (s.get("file_url") or "") if (is_public or not public_feed) else "",
                "local_path": "" if public_feed else (s.get("_local_path") or ""),
                # Free-text descriptions of private sounds stay out of the
                # unauthenticated HTTP feed (the local bot-index file keeps them).
                "description": (s.get("description") or "") if (is_public or not public_feed) else "",
                "citb": bool(s.get("citb")),
            }
        )
    return {
        "generated_at": now_iso(),
        "count": len(sounds),
        "sounds": sorted(sounds, key=lambda x: x["name"]),
    }


def update_index(settings: dict, submissions: list[dict]) -> str:
    """Write the index file. Returns an error message, or '' on success.

    Gated by the `module_bot_index` deployment toggle (the single switch in
    the admin UI)."""
    if not effective_modules(settings)["module_bot_index"]:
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
