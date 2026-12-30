"""Application settings.

All runtime configuration lives in the database `settings` table so the
admin can change it from the admin panel without touching code. This module
defines the defaults and the load/save helpers.
"""
from __future__ import annotations

import datetime
import json
import os
import re
from typing import Dict

from .database import get_conn

# ---------------------------------------------------------------------------
# Default settings. Every value is a string in the DB; helpers below coerce.
# ---------------------------------------------------------------------------
DEFAULTS: Dict[str, str] = {
    # Audio pipeline
    "loudness_lufs": "-23",        # perceived-loudness target (LUFS) — quieter default; raise in Audio pipeline settings if too quiet
    "true_peak_db": "-1.5",        # true-peak ceiling (dBFS)
    "loudness_range": "11",        # loudness range for loudnorm
    "bitrate_kbps": "192",         # output bitrate
    "sample_rate": "44100",        # output sample rate (Hz)
    "channels": "2",               # output channels (1 = mono, 2 = stereo)
    "output_format": "mp3",        # mp3 | wav | m4a
    "max_duration_seconds": "10",  # max clip length
    "max_name_length": "20",        # max sound-name (suggested trigger word) length
    "backups_enabled": "true",          # one primary sound per viewer; extras held as backups
    "backup_promote_on_delete": "false", # deleting an approved primary auto-promotes a backup
    "max_live_per_user": "10",          # max sounds waiting per viewer (processing/pending/backup); 0 = unlimited
    "max_upload_mb": "5",          # max raw upload size (a 10s clip fits easily)
    "allowed_extensions": "mp3",  # mp3 only by default; admin can allow more in settings

    # Storage backend: local | s3
    "storage_backend": "local",
    "storage_local_path": "sounds",
    # Read fallbacks, maintained automatically: when the admin changes the
    # local directory or S3 bucket, the previous value is appended here so
    # files stored earlier stay reachable (dual-read). Not form fields.
    "storage_local_path_fallbacks": "",
    "s3_bucket_fallbacks": "",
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
    # Which submission fields the live spreadsheet contains, in order
    # (comma-separated field keys; see the Exports field catalogue).
    "spreadsheet_columns": "id,name,submitter,description,visibility,status,error,file_url,duration_seconds,loudness_lufs,created_at,reviewed_at",
    # Admin-defined extra spreadsheet columns (JSON list of {key,label,template});
    # templates use {field} placeholders from the standard field catalogue.
    "spreadsheet_custom_fields": "",
    "gsheet_id": "",
    "gsheet_sa_path": "",          # service-account JSON path

    # Canonical public base URL of this site (e.g. https://sounds.example.com).
    # Used for generated absolute URLs (Twitch redirect, remote direct file
    # URLs) instead of whatever Host the current request arrived on — set
    # this when running behind a proxy. Blank = derive from the request.
    "site_base_url": "",
    "show_header_branding": "true",  # compact site name in the public header; off = nav only

    # Bot-ready index of approved sounds
    "bot_index_enabled": "false",
    "bot_index_path": "bot_index/sounds.json",

    # Export / ZIP bundles
    "zip_extract_dir": "sounds",       # directory the ZIP extracts into
    "zip_audio_subdir": "sounds",      # subdir inside the ZIP for sound files
    "export_db_basename": "submissions",  # base name of the generated DB file
    "export_dir": "exports",           # where generated export files are stored

    # Submission options
    "citb_enabled": "false",           # show the CITB checkbox on the submit form
    "twitch_auth_required": "false",   # Lite default (classic typed username): Twitch sign-in NOT required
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
    "module_bot_index": "false",       # Twitch bot index generation (off by default)
    "intake_upload_enabled": "true",   # direct file uploads (on by default)
    "intake_url_enabled": "true",      # pasted audio links (e.g. sndup.net) (on by default)
    "intake_url_hosts": "sndup.net",   # comma-separated allowed link hosts
    "edit_tools_enabled": "true",      # manual trim/EQ/compression tools at approval

    # Lite import (admin feeds in an external DB/spreadsheet of submissions;
    # approved finals are uploaded back to the chosen destination)
    "lite_upload_mode": "none",        # none | local | http
    "lite_upload_local_path": "",      # destination directory (local mode)
    "lite_upload_http_url": "",        # PUT endpoint URL (http mode); trailing '/' = directory base
    "lite_upload_http_token": "",      # optional Bearer token for the upload endpoint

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
    "auth_mode": "typed",  # typed | twitch_oauth | trusted_assertion (Lite default: classic typed Twitch username)
    "trusted_assertion_secret": "",

    # First-run tutorial overlay in the admin panel (dismissed for good)
    "tutorial_dismissed": "false",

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
        "module_bot_index": "false",
        "intake_upload_enabled": "true",
        "intake_url_enabled": "true",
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
    # The module toggle is authoritative for the bot index. (The legacy
    # `bot_index_enabled` key is kept in sync on settings save for older
    # tooling, but no longer gates anything.)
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
    """Persist admin edits; unknown keys are ignored.

    Also maintains the storage read fallbacks: when the local storage
    directory or the S3 bucket changes, the previous value is appended to
    its fallback list so files stored earlier stay reachable (dual-read)
    instead of being orphaned by the switch.
    """
    updates = {k: v for k, v in updates.items() if k in EDITABLE_KEYS}
    # Record previous path/bucket as read fallbacks before overwriting.
    for key, fb_key in (("storage_local_path", "storage_local_path_fallbacks"),
                        ("s3_bucket", "s3_bucket_fallbacks")):
        if key in updates and fb_key not in updates:
            new_value = str(updates[key] or "").strip()
            old_value = get_setting(key).strip()
            if old_value and new_value != old_value:
                existing = [v.strip() for v in get_setting(fb_key).split(",") if v.strip()]
                if old_value not in existing:
                    existing.append(old_value)
                updates[fb_key] = ", ".join(existing[-5:])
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


# ---------------------------------------------------------------------------
# Save-time validation
# ---------------------------------------------------------------------------
def _parse_window_datetime(raw: str):
    """Parse an ISO submissions-window datetime. Naive values are read as
    UTC (the settings UI labels them UTC). Returns (datetime|None, error)."""
    text = (raw or "").strip()
    if not text:
        return None, ""
    try:
        bound = datetime.datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None, f"Not a valid date/time: {raw!r}. Use e.g. 2026-01-15T20:00 (UTC)."
    if bound.tzinfo is None:
        bound = bound.replace(tzinfo=datetime.timezone.utc)
    return bound, ""


def normalize_window_datetime(raw: str) -> str:
    """Normalize a window datetime to a naive UTC `YYYY-MM-DDTHH:MM` string.

    Stored naive (not `Z`-suffixed) so the admin form's `datetime-local`
    inputs round-trip the value in every browser; the UI labels the fields
    UTC and the runtime interprets naive values as UTC.
    """
    text = (raw or "").strip()
    if not text:
        return text
    bound, err = _parse_window_datetime(text)
    if err or bound is None:
        return text
    return bound.astimezone(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M")


def validate_settings(updates: Dict[str, str], current: Dict[str, str]) -> str:
    """Validate a settings save. Returns '' when OK, else a human-readable
    error naming the offending field.

    Type/range checks apply to keys present in `updates`; cross-field rules
    apply when any involved key is being saved (so unrelated legacy values
    don't block unrelated edits).
    """
    merged = dict(DEFAULTS)
    merged.update(current or {})
    merged.update(updates or {})

    def on(key: str) -> bool:
        return str(merged.get(key, "")).strip().lower() in ("1", "true", "yes", "on")

    def num_range(key: str, lo: float, hi: float, integer: bool = False):
        if key not in updates:
            return ""
        raw = str(updates.get(key, "")).strip()
        try:
            value = float(raw)
            if integer and not value.is_integer():
                raise ValueError
        except ValueError:
            return f"{key} must be a number (got {raw!r})."
        if not (lo <= value <= hi):
            return f"{key} must be between {lo:g} and {hi:g} (got {value:g})."
        return ""

    def enum(key: str, allowed, label: str):
        if key not in updates:
            return ""
        value = str(updates.get(key, "")).strip().lower()
        if value not in allowed:
            return f"{label} must be one of: {', '.join(sorted(allowed))}."
        return ""

    checks = [
        enum("output_format", {"mp3", "wav", "m4a", "aac", "ogg", "opus", "flac"}, "Output format"),
        enum("storage_backend", {"local", "s3"}, "Storage backend"),
        enum("spreadsheet_backend", {"csv", "xlsx", "sheets", "web"}, "Spreadsheet backend"),
        enum("lite_upload_mode", {"none", "local", "http"}, "Lite upload mode"),
        enum("deployment_profile", {"full", "remote_backend", "batch", "custom"}, "Deployment profile"),
        num_range("loudness_lufs", -70, -5),
        num_range("true_peak_db", -20, 0),
        num_range("loudness_range", 1, 50),
        num_range("bitrate_kbps", 8, 1024, integer=True),
        num_range("sample_rate", 8000, 192000, integer=True),
        num_range("channels", 1, 2, integer=True),
        num_range("max_duration_seconds", 0.1, 3600),
        num_range("max_upload_mb", 0.1, 1024),
        num_range("session_ttl_days", 1, 365, integer=True),
        num_range("login_max_attempts", 1, 100, integer=True),
        num_range("login_lockout_minutes", 1, 1440, integer=True),
        num_range("discord_cooldown_seconds", 0, 86400, integer=True),
        num_range("discord_max_pending", 0, 1000, integer=True),
        num_range("max_name_length", 1, 64, integer=True),
        num_range("max_live_per_user", 0, 1000, integer=True),
    ]
    for problem in checks:
        if problem:
            return problem

    # Seasonal window datetimes must parse (naive = UTC, labelled in the UI).
    bounds = {}
    for key in ("submissions_opens_at", "submissions_closes_at"):
        if key in updates and str(updates.get(key, "")).strip():
            bound, err = _parse_window_datetime(str(updates.get(key, "")))
            if err:
                return f"{key}: {err}"
            bounds[key] = bound
    open_bound = bounds.get("submissions_opens_at")
    close_bound = bounds.get("submissions_closes_at")
    if open_bound is None and str(merged.get("submissions_opens_at", "")).strip():
        open_bound, _ = _parse_window_datetime(str(merged.get("submissions_opens_at", "")))
    if close_bound is None and str(merged.get("submissions_closes_at", "")).strip():
        close_bound, _ = _parse_window_datetime(str(merged.get("submissions_closes_at", "")))
    if open_bound and close_bound and open_bound >= close_bound:
        return "submissions_opens_at must be earlier than submissions_closes_at."

    # URL-shaped fields.
    for key, label in (("site_base_url", "Site base URL"), ("s3_public_base_url", "S3 public base URL"), ("lite_upload_http_url", "Lite upload HTTP URL")):
        if key in updates:
            value = str(updates.get(key, "")).strip()
            if value and not (value.startswith("https://") or value.startswith("http://")):
                return f"{label} must start with https:// or http:// (got {value!r})."
    if "remote_callback_url" in updates:
        value = str(updates.get("remote_callback_url", "")).strip()
        if value and not (
            value.startswith("https://")
            or value.startswith("http://localhost")
            or value.startswith("http://127.0.0.1")
        ):
            return "Remote callback URL must be https:// (signed webhooks leave this server) — http:// is only allowed for localhost."

    # Spreadsheet custom-field definitions (JSON list). Validated here so
    # a hand-posted settings save cannot store a corrupt definition set.
    if "spreadsheet_custom_fields" in updates:
        raw_defs = str(updates.get("spreadsheet_custom_fields") or "").strip()
        try:
            defs = json.loads(raw_defs or "[]")
        except (json.JSONDecodeError, TypeError):
            return "spreadsheet_custom_fields must be valid JSON."
        if not isinstance(defs, list) or len(defs) > 50:
            return "spreadsheet_custom_fields must be a list of at most 50 fields."
        seen_keys = set()
        for defn in defs:
            if not isinstance(defn, dict):
                return "spreadsheet_custom_fields entries must be objects with key/label/template."
            ckey = str(defn.get("key") or "").strip()
            clabel = str(defn.get("label") or "").strip()
            ctemplate = str(defn.get("template") or "")
            if not re.fullmatch(r"custom_[A-Za-z0-9_-]+", ckey):
                return f"spreadsheet_custom_fields has an invalid field key: {ckey!r}."
            if ckey in seen_keys:
                return f"spreadsheet_custom_fields duplicates field {ckey!r}."
            seen_keys.add(ckey)
            if not clabel or len(clabel) > 60:
                return "spreadsheet_custom_fields labels must be 1-60 characters."
            if len(ctemplate) > 500:
                return "spreadsheet_custom_fields templates must be at most 500 characters."

    # Spreadsheet column list must use known fields (standard catalogue
    # plus any admin-defined custom fields).
    if "spreadsheet_columns" in updates:
        from .exports import FIELD_NAMES  # deferred: exports imports config

        custom_keys = set()
        try:
            _defs = json.loads(str(merged.get("spreadsheet_custom_fields") or "[]"))
        except (json.JSONDecodeError, TypeError):
            _defs = []
        if isinstance(_defs, list):
            for _defn in _defs:
                if isinstance(_defn, dict) and str(_defn.get("key") or "").strip():
                    custom_keys.add(str(_defn.get("key")).strip())
        allowed_fields = set(FIELD_NAMES) | custom_keys
        tokens = [t.strip() for t in str(updates.get("spreadsheet_columns", "")).split(",") if t.strip()]
        if not tokens:
            return "spreadsheet_columns needs at least one field."
        unknown = [t for t in tokens if t not in allowed_fields]
        if unknown:
            return f"spreadsheet_columns has unknown field(s): {', '.join(unknown)}."
        if len(set(tokens)) != len(tokens):
            return "spreadsheet_columns lists a field twice."

    def relevant(*keys: str) -> bool:
        return any(k in updates for k in keys)

    # Cross-field rules (only when an involved key is being saved).
    if relevant("storage_backend", "s3_bucket") and str(merged.get("storage_backend", "")).strip().lower() == "s3":
        if not str(merged.get("s3_bucket", "")).strip():
            return "S3 storage is selected but no S3 bucket is set (s3_bucket)."
    # Twitch credential completeness is deliberately NOT validated here:
    # missing Client ID/Secret must never block an admin settings save
    # (admin auth is separate from Twitch). The settings handler shows a
    # warning flash instead, and Twitch sign-in stays inert until the
    # credentials are added.
    if relevant("spreadsheet_backend", "gsheet_id") and str(merged.get("spreadsheet_backend", "")).strip().lower() == "sheets":
        if not str(merged.get("gsheet_id", "")).strip():
            return "Google Sheets is selected but no spreadsheet ID is set (gsheet_id)."
    if relevant("auth_mode", "trusted_assertion_secret"):
        if str(merged.get("auth_mode", "")).strip().lower() == "trusted_assertion" and not str(
            merged.get("trusted_assertion_secret", "")
        ).strip():
            return "Trusted assertion mode is selected but no assertion secret is set (trusted_assertion_secret)."
    if relevant("remote_api_enabled", "remote_api_token"):
        if on("remote_api_enabled") and not str(merged.get("remote_api_token", "")).strip():
            return "The remote job API is enabled but no remote API token is set — every job call would be rejected."
    if relevant("discord_bot_enabled", "discord_api_token"):
        if on("discord_bot_enabled") and not str(merged.get("discord_api_token", "")).strip():
            return "The Discord bot is enabled but no Discord API token is set — the bot could not submit."
    if relevant("intake_url_enabled", "intake_url_hosts"):
        if on("intake_url_enabled") and not str(merged.get("intake_url_hosts", "")).strip():
            return "URL intake is enabled but no allowed hosts are configured (intake_url_hosts)."
    return ""
