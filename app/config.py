"""Application settings.

All runtime configuration lives in the database `settings` table so the
admin can change it from the admin panel without touching code. This module
defines the defaults and the load/save helpers.
"""
from __future__ import annotations

import os
from typing import Dict

from .database import get_conn

# ---------------------------------------------------------------------------
# Default settings. Every value is a string in the DB; helpers below coerce.
# ---------------------------------------------------------------------------
DEFAULTS: Dict[str, str] = {
    # Audio pipeline
    "loudness_lufs": "-20",        # perceived-loudness target (LUFS) — deliberately not too loud
    "true_peak_db": "-1.5",        # true-peak ceiling (dBFS)
    "loudness_range": "11",        # loudness range for loudnorm
    "bitrate_kbps": "192",         # output bitrate
    "sample_rate": "44100",        # output sample rate (Hz)
    "channels": "2",               # output channels (1 = mono, 2 = stereo)
    "output_format": "mp3",        # mp3 | wav | m4a
    "max_duration_seconds": "10",  # max clip length
    "max_upload_mb": "5",          # max raw upload size (a 10s clip fits easily)
    "allowed_extensions": "mp3,wav,m4a,aac,ogg,flac,opus,webm,wma,aiff,m4b",

    # Storage backend: local | s3
    "storage_backend": "local",
    "storage_local_path": "sounds",
    "s3_bucket": "",
    "s3_endpoint": "",
    "s3_region": "",
    "s3_access_key": "",
    "s3_secret_key": "",
    "s3_public_base_url": "",      # public URL prefix for stored files

    # Spreadsheet backend: csv | xlsx | sheets | web
    "spreadsheet_backend": "csv",
    "csv_path": "sounds.csv",
    "xlsx_path": "sounds.xlsx",
    "gsheet_id": "",
    "gsheet_sa_path": "",          # service-account JSON path

    # Bot-ready index of approved sounds
    "bot_index_enabled": "true",
    "bot_index_path": "bot_index/sounds.json",

    # Export / ZIP bundles
    "zip_extract_dir": "sounds",       # directory the ZIP extracts into
    "zip_audio_subdir": "sounds",      # subdir inside the ZIP for sound files
    "export_db_basename": "submissions",  # base name of the generated DB file
    "export_dir": "exports",           # where generated export files are stored

    # Submission options
    "citb_enabled": "false",           # show the CITB checkbox on the submit form
    "twitch_auth_required": "false",   # require Twitch sign-in to submit sounds
    "twitch_client_id": "",
    "twitch_client_secret": "",
    "twitch_redirect_uri": "",         # blank = this site's /auth/twitch/callback

    # Submission windows (submissions typically open only once or twice a year)
    "submissions_open": "true",        # master switch for new submissions
    "submissions_opens_at": "",        # optional ISO datetime; closed before this
    "submissions_closes_at": "",       # optional ISO datetime; closed after this

    # Discord bot (optional, DM-first; see bot/discord_bot.py)
    "discord_bot_enabled": "false",
    "discord_api_token": "",           # shared secret the bot presents to /api/bot/*
    "discord_cooldown_seconds": "60",  # min seconds between submissions per Discord user
    "discord_max_pending": "3",        # max pending submissions per Discord user
    "discord_admin_commands_enabled": "false",
    "discord_admin_user_ids": "",      # comma-separated Discord user IDs allowed admin commands
    "discord_admin_api_token": "",     # separate secret for bot admin commands

    # Deployment profile + module toggles (the full toolkit is modular:
    # an admin enables only the functions their deployment needs).
    "deployment_profile": "full",      # full | remote_backend | batch (preset shortcuts)
    "module_public_form": "true",      # this site's own submit page form
    "module_review": "true",           # admin review queue + web approve/reject
    "module_exports": "true",          # exports page (DB files / ZIP bundles / layouts)
    "module_spreadsheet": "true",      # spreadsheet recording sync
    "module_bot_index": "true",        # Twitch bot index generation
    "intake_upload_enabled": "true",   # direct file uploads
    "intake_url_enabled": "false",     # pasted audio links (e.g. sndup.net)
    "intake_url_hosts": "sndup.net",   # comma-separated allowed link hosts
    "edit_tools_enabled": "true",      # manual trim/EQ/compression tools at approval

    # Remote-backend mode: another site's submission page posts jobs here.
    "remote_api_enabled": "false",
    "remote_api_token": "",            # bearer token for /api/jobs/*
    "remote_callback_url": "",         # their server receives signed webhooks here
    "remote_callback_secret": "",      # HMAC secret for webhook signatures
    # Partner-integration choices (defaults preserve the original pipeline):
    "remote_auth_header": "either",    # either | bearer | x_token
    "remote_callback_events": "both",  # both | processed | reviewed | none
    "remote_require_external_id": "false",  # true = partner must send a job id
    "remote_file_delivery": "fetch",   # fetch (GET .../file) | url (direct file_url in payload)

    # How submitter identity is established.
    # typed = trust a typed Twitch username | twitch_oauth = this site's Twitch
    # sign-in | trusted_assertion = their page already logged the user in with
    # Twitch and signs an assertion we verify (remote jobs only).
    "auth_mode": "typed",
    "trusted_assertion_secret": "",

    # Security
    "session_ttl_days": "7",
    "login_max_attempts": "5",
    "login_lockout_minutes": "15",
}

# Keys the admin is allowed to edit from the settings form.
EDITABLE_KEYS = set(DEFAULTS.keys())

# ---------------------------------------------------------------------------
# Deployment profiles: one-click presets over the module toggles above.
# The full SpeedOfSound site is the default; `remote_backend` is the same
# pipeline hosted separately from the streamer's own submission page;
# `batch` trims the web UI down to processing + archiving. Choosing
# "custom" keeps whatever the individual toggles say.
# ---------------------------------------------------------------------------
PROFILE_PRESETS: Dict[str, Dict[str, str]] = {
    "full": {
        "module_public_form": "true",
        "module_review": "true",
        "module_exports": "true",
        "module_spreadsheet": "true",
        "module_bot_index": "true",
        "intake_upload_enabled": "true",
        "intake_url_enabled": "false",
        "edit_tools_enabled": "true",
        "remote_api_enabled": "false",
    },
    "remote_backend": {
        "module_public_form": "false",
        "module_review": "true",
        "module_exports": "true",
        "module_spreadsheet": "false",
        "module_bot_index": "false",
        "intake_upload_enabled": "true",
        "intake_url_enabled": "true",
        "edit_tools_enabled": "true",
        "remote_api_enabled": "true",
    },
    "batch": {
        "module_public_form": "false",
        "module_review": "false",
        "module_exports": "true",
        "module_spreadsheet": "false",
        "module_bot_index": "false",
        "intake_upload_enabled": "true",
        "intake_url_enabled": "true",
        "edit_tools_enabled": "true",
        "remote_api_enabled": "true",
    },
}

_MODULE_KEYS = (
    "module_public_form",
    "module_review",
    "module_exports",
    "module_spreadsheet",
    "module_bot_index",
    "intake_upload_enabled",
    "intake_url_enabled",
    "edit_tools_enabled",
    "remote_api_enabled",
    "discord_bot_enabled",
)


def setting_on(settings: dict, key: str, default: bool = False) -> bool:
    """True when a settings dict/shorthand value is truthy ('1/true/yes/on')."""
    if key not in settings:
        return default
    return str(settings.get(key, "")).strip().lower() in ("1", "true", "yes", "on")


def apply_deployment_profile(settings: dict, profile: str) -> dict:
    """Return a copy of `settings` with the profile preset applied.

    Unknown/custom profiles return the dict unchanged (individual toggles
    rule). The `deployment_profile` key itself is set to the chosen value.
    """
    merged = dict(settings)
    preset = PROFILE_PRESETS.get((profile or "").strip().lower())
    if preset:
        merged.update(preset)
        merged["deployment_profile"] = (profile or "").strip().lower()
    return merged


def effective_modules(settings: dict) -> Dict[str, bool]:
    """Resolved on/off map for every toggleable module (defaults applied)."""
    merged = dict(DEFAULTS)
    merged.update(settings or {})
    out: Dict[str, bool] = {}
    for key in _MODULE_KEYS:
        out[key] = setting_on(merged, key, DEFAULTS.get(key, "false") == "true")
    # Back-compat: the bot-index module also respects its original switch.
    out["module_bot_index"] = out["module_bot_index"] and setting_on(
        merged, "bot_index_enabled", True
    )
    return out


def data_dir() -> str:
    """Base directory for all runtime data (DB, uploads, outputs)."""
    env = os.environ.get("SOUNDTST_DATA_DIR")
    if env:
        return os.path.abspath(env)
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    return os.path.join(root, "data")


def resolve_path(path: str) -> str:
    """Resolve a possibly-relative path against the data dir."""
    if not path:
        return path
    if os.path.isabs(path):
        return path
    return os.path.join(data_dir(), path)


def get_setting(key: str, default: str | None = None) -> str:
    with get_conn() as conn:
        row = conn.execute("SELECT value FROM settings WHERE key = ?", (key,)).fetchone()
    if row is not None:
        return row["value"]
    if default is not None:
        return default
    return DEFAULTS.get(key, "")


def get_all() -> Dict[str, str]:
    with get_conn() as conn:
        rows = conn.execute("SELECT key, value FROM settings").fetchall()
    stored = {r["key"]: r["value"] for r in rows}
    merged = dict(DEFAULTS)
    merged.update(stored)
    return merged


def set_settings(updates: Dict[str, str]) -> None:
    """Persist admin edits; unknown keys are ignored."""
    updates = {k: v for k, v in updates.items() if k in EDITABLE_KEYS}
    with get_conn() as conn:
        for key, value in updates.items():
            conn.execute(
                "INSERT INTO settings(key, value) VALUES(?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (key, str(value)),
            )


def ensure_defaults() -> None:
    """Insert any missing default settings (does not overwrite existing)."""
    with get_conn() as conn:
        for key, value in DEFAULTS.items():
            conn.execute(
                "INSERT OR IGNORE INTO settings(key, value) VALUES(?, ?)",
                (key, value),
            )


# ---------------------------------------------------------------------------
# Typed accessors
# ---------------------------------------------------------------------------
def get_int(key: str, default: int) -> int:
    try:
        return int(get_setting(key, str(default)))
    except ValueError:
        return default


def get_float(key: str, default: float) -> float:
    try:
        return float(get_setting(key, str(default)))
    except ValueError:
        return default


def get_bool(key: str, default: bool) -> bool:
    return get_setting(key, "true" if default else "false").strip().lower() in ("1", "true", "yes", "on")
