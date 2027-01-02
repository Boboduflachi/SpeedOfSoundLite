"""Submission orchestration: validate → process audio → store → record.

Every submission goes through the same fully-automated pipeline:
1. validate fields, size, extension
2. probe duration (runtime check)
3. decode test (playback check)
4. loudness-equalize to the admin's target + encode to the target format
5. verify the result (decode, duration, loudness)
6. store the file (local disk or S3)
7. write the submission row to the database
8. sync the spreadsheet and the bot-ready index

Anything that fails gets an `error` field with the reason; the row still
appears in the spreadsheet so the admin can see it.
"""
from __future__ import annotations

import datetime
import json
import os
import queue
import re
import threading
import time
import uuid
from typing import Dict, Optional

from . import audio, indexing, remote, spreadsheet, storage
from .config import effective_modules, get_all, resolve_path, setting_on
from .database import get_conn, now_iso

_NAME_RE = re.compile(r"^[a-z0-9_-]+$")


def slugify(name: str) -> str:
    """Normalize a sound name to a bot-friendly slug."""
    slug = (
        name.strip().lower()
        .replace(" ", "-")
        .replace("!", "")
        .replace("#", "")
    )
    slug = re.sub(r"[^a-z0-9_-]+", "-", slug)
    slug = re.sub(r"-{2,}", "-", slug).strip("-_")
    return slug


def name_is_valid(name: str, max_len: int = 32) -> bool:
    return bool(_NAME_RE.match(name)) and len(name) <= max_len


def configured_name_max(settings: Optional[dict]) -> int:
    """The configured sound-name length cap, clamped to 1..64 (default 20)."""
    try:
        value = int((settings or {}).get("max_name_length") or 20)
    except (TypeError, ValueError):
        value = 20
    return max(1, min(64, value))


def unique_name(conn, name: str) -> str:
    """Ensure the sound name is unique (append -2, -3, ... if taken)."""
    base = name
    counter = 2
    while conn.execute("SELECT 1 FROM submissions WHERE name = ?", (name,)).fetchone():
        name = f"{base}-{counter}"
        counter += 1
    return name


def get_by_external_id(external_id: str) -> Optional[dict]:
    """Fetch a submission by the partner site's job id (remote mode)."""
    if not external_id:
        return None
    with get_conn() as conn:
        row = conn.execute(
            "SELECT * FROM submissions WHERE external_id = ?", (str(external_id),)
        ).fetchone()
    return dict(row) if row is not None else None


# ---------------------------------------------------------------------------
# Manual edit settings (applied non-destructively at approval time)
# ---------------------------------------------------------------------------
def _edit_num(raw: dict, key: str, default: float = 0.0) -> float:
    try:
        value = raw.get(key, default)
        return default if value in (None, "") else float(value)
    except (TypeError, ValueError):
        return default


def _edit_on(raw: dict, key: str) -> bool:
    value = raw.get(key)
    if isinstance(value, bool):
        return value
    return str(value or "").strip().lower() in ("1", "true", "yes", "on")


def _clamp(value: float, low: float, high: float) -> float:
    return max(low, min(high, value))


def _clean_segment_list(raw) -> list:
    """Validate kept-range segments from the review form.

    Accepts a JSON string or a list of [start, end] second pairs; returns
    sorted, merged, rounded ranges (possibly empty). Invalid entries are
    dropped rather than failing the whole review.
    """
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except (ValueError, TypeError):
            return []
    if not isinstance(raw, (list, tuple)):
        return []
    ranges = []
    for item in raw:
        try:
            start = max(0.0, float(item[0]))
            end = float(item[1])
        except (TypeError, ValueError, IndexError, KeyError):
            continue
        if end > start:
            ranges.append((start, end))
    if not ranges:
        return []
    ranges.sort()
    merged = [list(ranges[0])]
    for start, end in ranges[1:]:
        if start <= merged[-1][1]:
            merged[-1][1] = max(merged[-1][1], end)
        else:
            merged.append([start, end])
    return [[round(s, 3), round(e, 3)] for s, e in merged]


def clean_edits(raw: Optional[dict]) -> dict:
    """Validate/clamp raw edit settings into the engine's edit dict.

    Only meaningful (non-default) entries are kept, so `bool(clean_edits(x))`
    means "the admin actually changed something". Raises ValueError for
    contradictory input (trim end before trim start).
    """
    raw = raw or {}
    if not isinstance(raw, dict):
        return {}
    out: dict = {}
    trim_start = max(0.0, _edit_num(raw, "trim_start"))
    trim_end = None
    if raw.get("trim_end") not in (None, ""):
        trim_end = _edit_num(raw, "trim_end")
        if trim_end <= trim_start:
            raise ValueError("Trim end must be later than trim start.")
    if trim_start > 0:
        out["trim_start"] = trim_start
    if trim_end is not None:
        out["trim_end"] = trim_end
    segments = _clean_segment_list(raw.get("segments"))
    if segments:
        out["segments"] = segments
    if _edit_on(raw, "silence_trim"):
        out["silence_trim"] = True
    for key in ("eq_low", "eq_mid", "eq_high", "eq_60", "eq_250", "eq_1k", "eq_4k", "eq_12k"):
        value = _clamp(_edit_num(raw, key), -12.0, 12.0)
        if abs(value) > 0.01:
            out[key] = value
    if _edit_on(raw, "comp_enabled"):
        out["comp_enabled"] = True
        out["comp_threshold"] = _clamp(_edit_num(raw, "comp_threshold", -18.0), -60.0, 0.0)
        out["comp_ratio"] = _clamp(_edit_num(raw, "comp_ratio", 3.0) or 3.0, 1.0, 20.0)
        out["comp_attack"] = _clamp(_edit_num(raw, "comp_attack", 20.0) or 20.0, 0.1, 1000.0)
        out["comp_release"] = _clamp(_edit_num(raw, "comp_release", 200.0) or 200.0, 1.0, 5000.0)
    if _edit_on(raw, "limiter_enabled"):
        out["limiter_enabled"] = True
        out["limiter_ceiling"] = _clamp(_edit_num(raw, "limiter_ceiling", -1.5), -12.0, 0.0)
    gain = _clamp(_edit_num(raw, "gain_db"), -24.0, 24.0)
    if abs(gain) > 0.01:
        out["gain_db"] = gain
    for key in ("fade_in_ms", "fade_out_ms"):
        value = _clamp(_edit_num(raw, key), 0.0, 10000.0)
        if value > 0:
            out[key] = value
    hp_freq = _clamp(_edit_num(raw, "hp_freq"), 0.0, 2000.0)
    if hp_freq > 0:
        out["hp_freq"] = hp_freq
    lp_freq = _clamp(_edit_num(raw, "lp_freq"), 0.0, 20000.0)
    if lp_freq > 0:
        out["lp_freq"] = lp_freq
    if _edit_on(raw, "noise_enabled"):
        out["noise_enabled"] = True
        out["noise_nr"] = _clamp(_edit_num(raw, "noise_nr", 12.0), 0.0, 97.0)
        out["noise_floor"] = _clamp(_edit_num(raw, "noise_floor", -50.0), -80.0, -20.0)
    if _edit_on(raw, "gate_enabled"):
        out["gate_enabled"] = True
        out["gate_threshold"] = _clamp(_edit_num(raw, "gate_threshold", -45.0), -80.0, -20.0)
        out["gate_ratio"] = _clamp(_edit_num(raw, "gate_ratio", 4.0) or 4.0, 1.0, 20.0)
        out["gate_attack"] = _clamp(_edit_num(raw, "gate_attack", 10.0), 0.0, 2000.0)
        out["gate_release"] = _clamp(_edit_num(raw, "gate_release", 250.0) or 250.0, 1.0, 5000.0)
    speed = _clamp(_edit_num(raw, "speed", 1.0), 0.5, 2.0)
    if abs(speed - 1.0) > 0.001:
        out["speed"] = speed
    return out


def has_edits(edits: Optional[dict]) -> bool:
    return bool(edits)


def edits_from_form(form) -> dict:
    """Map the review form's `edit_*` fields to a cleaned engine edit dict."""
    def get(key, default=""):
        try:
            value = form.get(key, default)
        except AttributeError:
            return default
        return default if value is None else value

    raw = {
        "trim_start": get("edit_trim_start"),
        "trim_end": get("edit_trim_end"),
        "segments": get("edit_segments"),
        "silence_trim": get("edit_silence_trim"),
        "eq_low": get("edit_eq_low"),
        "eq_mid": get("edit_eq_mid"),
        "eq_high": get("edit_eq_high"),
        "eq_60": get("edit_eq_60"),
        "eq_250": get("edit_eq_250"),
        "eq_1k": get("edit_eq_1k"),
        "eq_4k": get("edit_eq_4k"),
        "eq_12k": get("edit_eq_12k"),
        "comp_enabled": get("edit_comp_enabled"),
        "comp_threshold": get("edit_comp_threshold"),
        "comp_ratio": get("edit_comp_ratio"),
        "comp_attack": get("edit_comp_attack"),
        "comp_release": get("edit_comp_release"),
        "limiter_enabled": get("edit_limiter_enabled"),
        "limiter_ceiling": get("edit_limiter_ceiling"),
        "gain_db": get("edit_gain_db"),
        "fade_in_ms": get("edit_fade_in_ms"),
        "fade_out_ms": get("edit_fade_out_ms"),
        "hp_freq": get("edit_hp_freq"),
        "lp_freq": get("edit_lp_freq"),
        "noise_enabled": get("edit_noise_enabled"),
        "noise_nr": get("edit_noise_nr"),
        "noise_floor": get("edit_noise_floor"),
        "gate_enabled": get("edit_gate_enabled"),
        "gate_threshold": get("edit_gate_threshold"),
        "gate_ratio": get("edit_gate_ratio"),
        "gate_attack": get("edit_gate_attack"),
        "gate_release": get("edit_gate_release"),
        "speed": get("edit_speed"),
    }
    return clean_edits(raw)


def _notify_remote(row: dict, settings: dict, event: str) -> None:
    """Fire the signed webhook for remote jobs (best-effort, off-thread)."""
    if not row or row.get("is_practice"):
        return
    if not row.get("external_id"):
        return
    if not (settings.get("remote_callback_url") or "").strip():
        return
    if not remote.callback_event_enabled(settings, event):
        return
    snapshot = dict(row)

    def _send():
        # One retry after a short pause: webhook threads are daemons, so a
        # transient failure (or a shutdown racing the first attempt) would
        # otherwise lose the callback silently. Polling remains the
        # documented reliable path.
        if not remote.send_callback(snapshot, settings, event=event):
            time.sleep(2)
            remote.send_callback(snapshot, settings, event=event)

    threading.Thread(target=_send, daemon=True, name="remote-callback").start()


def _spec_from_settings(settings: dict) -> dict:
    fmt = (settings.get("output_format") or "mp3").strip().lower()
    if fmt not in audio.OUTPUT_FORMATS:
        fmt = "mp3"
    return {
        "lufs": float(settings.get("loudness_lufs", "-20")),
        "tp": float(settings.get("true_peak_db", "-1.5")),
        "lra": float(settings.get("loudness_range", "11")),
        "bitrate_kbps": int(settings.get("bitrate_kbps", "192")),
        "sample_rate": int(settings.get("sample_rate", "44100")),
        "channels": int(settings.get("channels", "2")),
        "max_duration": float(settings.get("max_duration_seconds", "10")),
        "output_format": fmt,
    }


def validate_submission(
    name: str,
    submitter: str,
    description: str,
    visibility: str,
    filename: str,
    size_bytes: int,
    settings: dict,
) -> list[str]:
    """Return a list of human-readable validation errors (empty = valid)."""
    errors = []
    slug = slugify(name)
    max_name_len = configured_name_max(settings)
    if not name or not slug:
        errors.append("A sound name is required.")
    elif not name_is_valid(slug, max_name_len):
        errors.append(
            f"Sound names must be 1–{max_name_len} characters using only letters, digits, "
            "hyphens and underscores (no spaces or <> brackets)."
        )
    if not submitter or len(submitter.strip()) < 2:
        errors.append("A Twitch username is required.")
    if submitter and len(submitter.strip()) > 64:
        errors.append("Submitter name is too long (max 64 characters).")
    if description and len(description) > 2000:
        errors.append("Description is too long (max 2000 characters).")
    if visibility not in ("public", "private"):
        errors.append("Visibility must be public or private.")
    ext = (filename.rsplit(".", 1)[-1].lower() if "." in filename else "")
    allowed = [e.strip().lower() for e in settings.get("allowed_extensions", "").split(",") if e.strip()]
    if allowed and ext not in allowed:
        errors.append(
            f"Unsupported file type '.{ext}'. Allowed: {', '.join(allowed)}."
        )
    try:
        max_mb = float(settings.get("max_upload_mb", "25"))
    except (TypeError, ValueError):
        max_mb = 5.0
    if size_bytes > max_mb * 1024 * 1024:
        errors.append(f"File is too large (limit {max_mb:g} MB).")
    return errors


def _preserve_original(storer, name: str, filename: str, data: bytes):
    """Store the untouched upload under originals/ so approval-time edits
    (and admin retries) always have the source audio. Returns
    (original_key_or_None, error_message_or_None). Never raises: callers
    decide how visible a failure must be — it is always logged, and the
    review card shows submissions whose original is missing.
    """
    if not data:
        return None, "no audio data"
    in_ext = re.sub(
        r"[^a-z0-9]", "",
        (filename.rsplit(".", 1)[-1].lower() if "." in filename else "mp3"),
    ) or "mp3"
    key = f"originals/{name}.{in_ext}"
    try:
        storer.save(key, data)
        return key, None
    except Exception as exc:  # noqa: BLE001
        print(f"[soundtst] WARNING: could not preserve original for '{name}': {exc}")
        return None, str(exc)


def probe_upload_duration(data: bytes, filename: str) -> Optional[float]:
    """Header-first duration probe of in-memory upload bytes.

    Returns seconds, or None when the duration cannot be determined
    (unreadable/corrupt input) — callers treat None as "let the normal
    pipeline/recorded-error path deal with it". Never raises, stores
    nothing; the temp file is removed immediately.
    """
    if not data:
        return None
    in_ext = re.sub(
        r"[^a-z0-9]", "",
        (filename.rsplit(".", 1)[-1].lower() if "." in filename else "mp3"),
    ) or "mp3"
    path = processed_path(f"{uuid.uuid4().hex}.{in_ext}")
    try:
        with open(path, "wb") as fh:
            fh.write(data)
        return audio.probe_duration(path)
    except Exception:  # noqa: BLE001 - probe is best-effort preflight only
        return None
    finally:
        if os.path.exists(path):
            os.remove(path)


def _run_pipeline(filename: str, data: bytes, settings: dict) -> dict:
    """Run the ffmpeg pipeline over in-memory audio bytes.

    Returns {ok, error, duration_seconds, loudness_lufs, processed_bytes}.
    """
    spec = _spec_from_settings(settings)
    staged = staged_path(filename)
    processed = processed_path(f"{uuid.uuid4().hex}.{spec['output_format']}")
    try:
        with open(staged, "wb") as fh:
            fh.write(data)
        result = audio.process_file(staged, processed, spec)
        processed_bytes = None
        if result["ok"]:
            with open(processed, "rb") as fh:
                processed_bytes = fh.read()
        return {
            "ok": bool(result["ok"]),
            "error": result["error"] or "",
            "duration_seconds": result["duration_seconds"],
            "loudness_lufs": result["loudness_lufs"],
            "processed_bytes": processed_bytes,
            "output_format": spec["output_format"],
        }
    finally:
        for path in (staged, processed):
            if os.path.exists(path):
                os.remove(path)



def _setting_on(settings: dict, key: str) -> bool:
    return str((settings or {}).get(key, "")).strip().lower() in ("1", "true", "yes", "on")


def user_key(submitter: str = "", discord_id=None, twitch_id=None) -> str:
    """Identity bucket for the one-sound/backups rule: the Twitch account
    (username) on every surface — the Discord bot requires a Twitch
    username, remote jobs assert one, and the web form takes a typed name
    or the signed-in Twitch login. (discord_id/twitch_id kept in the
    signature for call-site compatibility; not used for keying.)"""
    return f"name:{(submitter or '').strip().lower()}"


def user_key_for_row(row: dict) -> str:
    return user_key(row.get("submitter", ""), row.get("discord_id"), row.get("twitch_id"))


def _submission_is_backup(key: str, rows: list) -> bool:
    """True when a new submission from this user must be held as a backup:
    a primary is already live (processing/pending/approved), or backups
    are already waiting their turn."""
    for r in rows:
        if user_key_for_row(r) != key:
            continue
        if r.get("is_backup") and r.get("status") in ("processing", "backup"):
            return True
        if not r.get("is_backup") and r.get("status") in ("processing", "pending", "approved"):
            return True
    return False


def _live_primary_exists(key: str, rows=None, exclude_id=None) -> bool:
    """True when the user already has a live primary sound (processing,
    pending or approved, not a backup). At most one may exist at a time —
    every path that creates/moves a primary checks this first."""
    rows = rows if rows is not None else get_submissions()
    for r in rows:
        if exclude_id is not None and r.get("id") == exclude_id:
            continue
        if r.get("is_backup"):
            continue
        if user_key_for_row(r) == key and r.get("status") in ("processing", "pending", "approved"):
            return True
    return False


def _max_live_per_user(settings) -> int:
    try:
        cap = int(float((settings or {}).get("max_live_per_user") or 10))
    except (TypeError, ValueError):
        cap = 10
    return max(0, min(1000, cap))


def _live_count(key: str, rows=None) -> int:
    """Sounds of this viewer's currently in flight (processing, pending
    review, or held backup) — the anti-flood budget."""
    rows = rows if rows is not None else get_submissions()
    return sum(1 for r in rows
               if user_key_for_row(r) == key
               and r.get("status") in ("processing", "pending", "backup"))


def earliest_viable_backup(key: str, rows=None):
    """Oldest held backup that processed cleanly (status 'backup')."""
    rows = rows if rows is not None else get_submissions()
    cands = [r for r in rows if r.get("is_backup") and r.get("status") == "backup"
             and user_key_for_row(r) == key]
    return min(cands, key=lambda r: r["id"]) if cands else None


def promote_earliest_backup(key: str, settings=None, practice=None):
    """Move the user's earliest viable backup into the review queue as
    their primary sound. Returns the promoted row, or None.

    Refuses when the user already has a live primary — repeated Promote
    clicks (or a retry racing an auto-promotion) must never leave a
    viewer with two sounds in the queue at once. `practice` scopes the
    live-primary/backup lookup to the same world (practice backups only
    ever promote for practice primaries, and vice versa)."""
    settings = settings or get_all()
    if not _setting_on(settings, "backups_enabled"):
        return None
    with _INTAKE_LOCK:
        if _live_primary_exists(key, rows=get_submissions(practice=practice)):
            return None
        cand = earliest_viable_backup(key, rows=get_submissions(practice=practice))
        if cand is None:
            return None
        return _promote_row(cand["id"], settings)


def _promote_row(submission_id: int, settings: dict):
    """Flip one held backup into the review queue. Caller holds the lock
    and has already checked that no live primary exists."""
    cand = get_submission(submission_id)
    if cand is None or cand.get("status") != "backup" or not cand.get("is_backup"):
        return None
    with get_conn() as conn:
        conn.execute(
            "UPDATE submissions SET is_backup = 0, status = 'pending' WHERE id = ?",
            (cand["id"],),
        )
    row = get_submission(cand["id"])
    sync_recording(settings)
    if row is not None:
        _notify_remote(row, settings, "submission.processed")
    return row


# Serialises the check-then-insert sequence that decides whether a new
# submission is its viewer's primary or a backup (and the external-id
# dedupe), so two near-simultaneous submissions from one viewer can never
# both become primaries. Held only around intake/promotion bookkeeping;
# background ffmpeg work runs on the worker thread outside it.
_INTAKE_LOCK = threading.Lock()


def process_submission(
    name: str,
    submitter: str,
    description: str,
    visibility: str,
    filename: str,
    data: bytes,
    settings: Optional[dict] = None,
    citb: bool = False,
    discord_id: Optional[str] = None,
    source: str = "upload",
    source_url: Optional[str] = None,
    external_id: Optional[str] = None,
    twitch_id: Optional[str] = None,
    background: bool = True,
    practice: bool = False,
) -> dict:
    with _INTAKE_LOCK:
        return _process_submission_locked(
            name, submitter, description, visibility, filename, data,
            settings=settings, citb=citb, discord_id=discord_id, source=source,
            source_url=source_url, external_id=external_id, twitch_id=twitch_id,
            background=background, practice=practice,
        )


def _process_submission_locked(
    name: str,
    submitter: str,
    description: str,
    visibility: str,
    filename: str,
    data: bytes,
    settings: Optional[dict] = None,
    citb: bool = False,
    discord_id: Optional[str] = None,
    source: str = "upload",
    source_url: Optional[str] = None,
    external_id: Optional[str] = None,
    twitch_id: Optional[str] = None,
    background: bool = True,
    practice: bool = False,
) -> dict:
    """Validate and process a submission. Returns the submission row.

    With `background=True` (the default for web/bot/remote intake) the row
    is recorded in `processing` state — original audio preserved — and the
    ffmpeg pipeline runs on the worker thread so slow files never hold the
    request open. Poll the row (or the admin queue) for `pending`/`error`.

    Remote jobs (partner site) pass `external_id`: replays of the same job
    id return the existing row untouched instead of processing twice, and a
    signed webhook fires when processing finishes. The raw upload is
    preserved (`original_key`) so manual edits at approval always render
    from the original, never from an already-processed copy.
    """
    settings = settings or get_all()
    external_id = str(external_id).strip() if external_id else None
    if external_id:
        existing = get_by_external_id(external_id)
        if existing is not None:
            return existing

    # Anti-flood bound (all surfaces): refuse new work beyond the per-viewer
    # live cap BEFORE anything is stored — error rows would still burn disk.
    _cap = _max_live_per_user(settings)
    _key = user_key(submitter, discord_id, twitch_id)
    if _cap > 0 and _live_count(_key, rows=get_submissions(practice=practice)) >= _cap:
        raise ValueError(
            f"You already have {_cap} sounds waiting — please wait until "
            "some are reviewed before submitting more."
        )

    # One-sound rule: if this user already has a live primary (or backups
    # waiting), this submission is held as a backup instead of joining
    # the review queue. Earliest backup is promoted first when the
    # primary fails: automatically on processing errors, manually (admin
    # button) after rejections.
    is_backup = _setting_on(settings, "backups_enabled") and _submission_is_backup(_key, get_submissions(practice=practice))

    errors = validate_submission(name, submitter, description, visibility, filename, len(data), settings)
    if errors:
        # Keep the audio (size-capped by intake) so the admin can listen,
        # download it, or retry after fixing whatever failed validation.
        original_key = None
        if data:
            try:
                storer = storage.get_storage(settings)
                original_key, _err = _preserve_original(
                    storer, slugify(name) or "unnamed", filename, data
                )
            except Exception:  # noqa: BLE001 - the error row matters most
                original_key = None
        row = _insert_row(
            settings,
            name=slugify(name) if name else "",
            original_name=filename,
            submitter=submitter,
            description=description,
            visibility=visibility,
            status="error",
            error="; ".join(errors),
            citb=1 if citb else 0,
            is_backup=1 if is_backup else 0,
            is_practice=1 if practice else 0,
            discord_id=discord_id,
            source=source,
            source_url=source_url,
            external_id=external_id,
            twitch_id=str(twitch_id) if twitch_id else None,
            original_key=original_key,
        )
        _notify_remote(row, settings, "submission.processed")
        return row

    with get_conn() as conn:
        name = unique_name(conn, slugify(name))

    storer = storage.get_storage(settings)

    if background:
        original_key, preserve_err = _preserve_original(storer, name, filename, data)
        if original_key is None:
            row = _insert_row(
                settings,
                name=name,
                original_name=filename,
                submitter=submitter,
                description=description,
                visibility=visibility,
                status="error",
                error=f"The original audio could not be stored ({preserve_err}); the submission cannot be processed or retried. Ask the submitter to resend it.",
                citb=1 if citb else 0,
            is_backup=1 if is_backup else 0,
            is_practice=1 if practice else 0,
                discord_id=discord_id,
                source=source,
                source_url=source_url,
                external_id=external_id,
                twitch_id=str(twitch_id) if twitch_id else None,
            )
            _notify_remote(row, settings, "submission.processed")
            return row
        row = _insert_row(
            settings,
            name=name,
            original_name=filename,
            submitter=submitter,
            description=description,
            visibility=visibility,
            status="processing",
            citb=1 if citb else 0,
            is_backup=1 if is_backup else 0,
            is_practice=1 if practice else 0,
            discord_id=discord_id,
            source=source,
            source_url=source_url,
            external_id=external_id,
            twitch_id=str(twitch_id) if twitch_id else None,
            original_key=original_key,
        )
        enqueue_submission(row["id"])
        return row

    # Synchronous path (tests / scripts): process now, record the outcome.
    try:
        result = _run_pipeline(filename, data, settings)
        original_key, preserve_err = _preserve_original(storer, name, filename, data)
        if result["ok"]:
            key = storage.safe_key(name, result["output_format"])
            storer.save(key, result["processed_bytes"])
            file_url = storer.url_for(key)
            status, error = ("backup" if is_backup else "pending"), ""
            if original_key is None:
                error = f"Warning: the original audio could not be preserved ({preserve_err}); manual edits will render from the processed file."
        else:
            key, file_url = None, None
            status, error = "error", result["error"]
        row = _insert_row(
            settings,
            name=name,
            original_name=filename,
            submitter=submitter,
            description=description,
            visibility=visibility,
            status=status,
            error=error or None,
            file_key=key,
            file_url=file_url,
            duration_seconds=result["duration_seconds"],
            loudness_lufs=result["loudness_lufs"],
            citb=1 if citb else 0,
            is_backup=1 if is_backup else 0,
            is_practice=1 if practice else 0,
            discord_id=discord_id,
            source=source,
            source_url=source_url,
            external_id=external_id,
            twitch_id=str(twitch_id) if twitch_id else None,
            original_key=original_key,
        )
        _notify_remote(row, settings, "submission.processed")
        return row
    except Exception as exc:  # noqa: BLE001 - surface any failure to the admin
        original_key, _err = _preserve_original(storer, name, filename, data)
        row = _insert_row(
            settings,
            name=name,
            original_name=filename,
            submitter=submitter,
            description=description,
            visibility=visibility,
            status="error",
            error=f"Processing failed: {exc}",
            citb=1 if citb else 0,
            is_backup=1 if is_backup else 0,
            is_practice=1 if practice else 0,
            discord_id=discord_id,
            source=source,
            source_url=source_url,
            external_id=external_id,
            twitch_id=str(twitch_id) if twitch_id else None,
            original_key=original_key,
        )
        _notify_remote(row, settings, "submission.processed")
        return row


# ---------------------------------------------------------------------------
# Background processing queue (single worker thread; clips are small)
# ---------------------------------------------------------------------------
_queue: "queue.Queue[int]" = queue.Queue()
_worker_started = False
_worker_lock = threading.Lock()


def ensure_worker() -> None:
    global _worker_started
    with _worker_lock:
        if _worker_started:
            return
        _worker_started = True
    thread = threading.Thread(target=_worker_loop, daemon=True, name="soundtst-worker")
    thread.start()


def _worker_loop() -> None:
    while True:
        submission_id = _queue.get()
        try:
            _process_queued(submission_id)
        except Exception as exc:  # noqa: BLE001 - a bad job must not kill the worker
            print(f"[soundtst] Worker failed on submission {submission_id}: {exc}")
            try:
                with get_conn() as conn:
                    conn.execute(
                        "UPDATE submissions SET status = 'error', "
                        "error = 'Processing was interrupted unexpectedly. Use Retry.' "
                        "WHERE id = ? AND status = 'processing'",
                        (submission_id,),
                    )
            except Exception:  # noqa: BLE001 - best effort; startup resume is the backstop
                pass
        finally:
            _queue.task_done()


def enqueue_submission(submission_id: int) -> None:
    ensure_worker()
    _queue.put(int(submission_id))


def wait_for_idle(timeout: float = 60.0) -> bool:
    """Block until the queue drains (tests/scripts). Returns False on timeout."""
    deadline = time.time() + timeout
    while time.time() < deadline:
        if _queue.unfinished_tasks == 0:
            return True
        time.sleep(0.05)
    return _queue.unfinished_tasks == 0


def resume_processing() -> None:
    """Re-enqueue rows left in `processing` by a previous run/crash."""
    with get_conn() as conn:
        ids = [r[0] for r in conn.execute(
            "SELECT id FROM submissions WHERE status = 'processing' ORDER BY id"
        ).fetchall()]
    for submission_id in ids:
        enqueue_submission(submission_id)


def get_submission(submission_id: int) -> Optional[dict]:
    with get_conn() as conn:
        row = conn.execute(
            "SELECT * FROM submissions WHERE id = ?", (submission_id,)
        ).fetchone()
    return dict(row) if row is not None else None


def _process_queued(submission_id: int) -> None:
    """Worker body: run the pipeline for one `processing` row."""
    row = get_submission(submission_id)
    if row is None or row.get("status") != "processing":
        return
    settings = get_all()
    filename = row.get("original_name") or "upload.bin"
    try:
        data = storage.read_any(settings, row.get("original_key") or "")
        if data is None:
            raise ValueError(
                "The preserved original audio is missing from storage, so this "
                "submission cannot be processed. Ask the submitter to resend it."
            )
        result = _run_pipeline(filename, data, settings)
        if not result["ok"]:
            _finish_queued(submission_id, status="error", error=result["error"])
            return
        storer = storage.get_storage(settings)
        key = storage.safe_key(row["name"], result["output_format"])
        storer.save(key, result["processed_bytes"])
        _finish_queued(
            submission_id,
            status="backup" if row.get("is_backup") else "pending",
            error=None,
            file_key=key,
            file_url=storer.url_for(key),
            duration_seconds=result["duration_seconds"],
            loudness_lufs=result["loudness_lufs"],
        )
    except Exception as exc:  # noqa: BLE001
        _finish_queued(submission_id, status="error", error=f"Processing failed: {exc}")


def _finish_queued(submission_id: int, **fields) -> None:
    """Write the worker's outcome — only while the row is still `processing`
    (an admin may have deleted it meanwhile). Then sync + notify."""
    columns = ", ".join(f"{k} = ?" for k in fields)
    with get_conn() as conn:
        cur = conn.execute(
            f"UPDATE submissions SET {columns} WHERE id = ? AND status = 'processing'",
            [*fields.values(), submission_id],
        )
        updated = submission_id if cur.rowcount else None
    if updated is None:
        return
    row = get_submission(submission_id)
    sync_recording()
    if row is not None:
        _notify_remote(row, get_all(), "submission.processed")
    # A primary that dies in processing hands its slot to the user's
    # earliest viable backup automatically. (Admin rejections promote
    # manually via the dashboard button instead.)
    if fields.get("status") == "error" and row is not None and not row.get("is_backup"):
        promote_earliest_backup(user_key_for_row(row), practice=bool(row.get("is_practice")))


def retry_submission(submission_id: int, settings: Optional[dict] = None) -> dict:
    """Re-run processing for an `error` row from its preserved original.

    Raises ValueError with a human-readable reason when there is nothing to
    retry from. The row goes back to `processing` and finishes on the
    worker thread.
    """
    settings = settings or get_all()
    row = get_submission(submission_id)
    if row is None:
        raise ValueError("Submission not found.")
    if row.get("status") == "processing":
        raise ValueError("This submission is already being processed.")
    if row.get("status") not in ("error", "rejected"):
        raise ValueError("Only errored submissions can be reprocessed.")
    data = None
    data_key = None
    for key in (row.get("original_key"), row.get("file_key")):
        if key:
            data = storage.read_any(settings, key)
            if data is not None:
                data_key = key
                break
    if data is None:
        raise ValueError(
            "The original audio for this submission is no longer in storage, "
            "so it cannot be reprocessed. Ask the submitter to resend it."
        )
    # The worker reads the preserved original; if the surviving bytes came
    # from the processed file (original missing/not set), re-preserve them
    # as the original so the retry has its source.
    if data_key != row.get("original_key"):
        storer = storage.get_storage(settings)
        in_name = data_key.rsplit(".", 1)[-1] if "." in (data_key or "") else "mp3"
        original_key = f"originals/{row['name']}.{in_name}"
        storer.save(original_key, data)
        with get_conn() as conn:
            conn.execute(
                "UPDATE submissions SET original_key = ? WHERE id = ?",
                (original_key, submission_id),
            )
    with _INTAKE_LOCK:
        fresh = get_submission(submission_id)
        if fresh is None:
            raise ValueError("Submission not found.")
        if fresh.get("status") == "processing":
            raise ValueError("This submission is already being processed.")
        if fresh.get("status") not in ("error", "rejected"):
            raise ValueError("Only errored submissions can be reprocessed.")
        if not fresh.get("is_backup") and _live_primary_exists(
                user_key_for_row(fresh),
                rows=get_submissions(practice=bool(fresh.get("is_practice"))),
                exclude_id=submission_id):
            raise ValueError(
                "This viewer already has a sound in the review queue — a "
                "backup was promoted after this one failed. Reject or "
                "delete that sound first, or delete this retry candidate."
            )
        with get_conn() as conn:
            conn.execute(
                "UPDATE submissions SET status = 'processing', error = NULL WHERE id = ?",
                (submission_id,),
            )
    enqueue_submission(submission_id)
    sync_recording(settings)
    return get_submission(submission_id) or row


def _insert_row(settings, **fields) -> dict:
    """Insert a submission row and sync the spreadsheet + bot index."""
    fields.setdefault("created_at", now_iso())
    with get_conn() as conn:
        columns = list(fields.keys())
        placeholders = ", ".join("?" for _ in columns)
        conn.execute(
            f"INSERT INTO submissions({', '.join(columns)}) VALUES({placeholders})",
            [fields[c] for c in columns],
        )
        row = conn.execute("SELECT * FROM submissions WHERE name = ?", (fields["name"],)).fetchone()
    sync_recording(settings)
    return dict(row)


_LAST_SYNC_ERRORS: tuple[str, str] = ("", "")


def last_sync_errors() -> tuple[str, str]:
    """(spreadsheet_error, index_error) from the most recent sync_recording
    call — surfaced on the admin dashboard so failures are visible."""
    return _LAST_SYNC_ERRORS


def sync_recording(settings: Optional[dict] = None) -> tuple[str, str]:
    """Regenerate the spreadsheet and bot index from the database.
    Returns (spreadsheet_error, index_error).

    Never raises: recording sync is best-effort bookkeeping and must not
    turn a successfully recorded submission into a 500. Failures are
    logged and remembered for the admin dashboard (`last_sync_errors`).
    """
    global _LAST_SYNC_ERRORS
    settings = settings or get_all()
    sp_err = ""
    idx_err = ""
    try:
        with get_conn() as conn:
            # Practice sounds never enter the real recording log / bot
            # index, whichever login is practising.
            rows = [dict(r) for r in conn.execute(
                "SELECT * FROM submissions WHERE COALESCE(is_practice, 0) = 0 ORDER BY id")]
        try:
            storer = storage.get_storage(settings)
        except Exception:  # noqa: BLE001 - misconfigured backend must not break intake
            storer = None
        if storer is not None and storer.is_local:
            for r in rows:
                if r.get("file_key"):
                    try:
                        r["_local_path"] = storer.local_path(r["file_key"]) or ""
                    except Exception:  # noqa: BLE001
                        r["_local_path"] = ""
        modules = effective_modules(settings)
        if modules["module_spreadsheet"]:
            try:
                sp_err = spreadsheet.sync(settings, rows) or ""
            except Exception as exc:  # noqa: BLE001 - Sheets API errors etc.
                sp_err = f"Spreadsheet sync failed: {exc}"
        if modules["module_bot_index"]:
            try:
                idx_err = indexing.update_index(settings, rows) or ""
            except Exception as exc:  # noqa: BLE001
                idx_err = f"Bot index sync failed: {exc}"
    except Exception as exc:  # noqa: BLE001 - absolute last resort
        sp_err = sp_err or f"Recording sync failed: {exc}"
    _LAST_SYNC_ERRORS = (sp_err, idx_err)
    if sp_err:
        print(f"[soundtst] Spreadsheet sync error: {sp_err}")
    if idx_err:
        print(f"[soundtst] Bot index sync error: {idx_err}")
    return sp_err, idx_err


def _unique_command(conn, candidate: str, exclude_id: int) -> str:
    """Make sure an approved trigger word is not already in use."""
    base = candidate
    counter = 2
    while True:
        clash = conn.execute(
            "SELECT 1 FROM submissions WHERE id != ? AND status = 'approved' "
            "AND COALESCE(NULLIF(command, ''), name) = ? LIMIT 1",
            (exclude_id, candidate),
        ).fetchone()
        if not clash:
            return candidate
        candidate = f"{base}-{counter}"
        counter += 1


def _render_approved_file(row: dict, edits: dict, gain_db: float, settings: dict) -> dict:
    """Render the approved file from the preserved original + admin edits.

    The edit chain (trim/EQ/compression/limiter/fades) runs first and the
    loudness normalization is always the final pass, so edits never fight
    the loudness target. `gain_db` (the review slider) offsets the target
    relative to the currently stored loudness, matching prior behaviour.

    Works on either storage backend: the source bytes are read from
    whichever backend holds them (dual-read after a switch), rendered to a
    temp file, and saved back under the same key on the *current* backend.
    Returns updated loudness/duration/file_url (and the cleaned edits), or
    {} when there is nothing to render.
    """
    clean = clean_edits(edits or {})
    want_edits = has_edits(clean)
    gain = float(gain_db or 0.0)
    if not want_edits and not gain:
        return {}
    if not row.get("file_key"):
        raise ValueError("Stored audio file not found; the edits could not be applied.")
    data = None
    src_key = row.get("file_key") or ""
    for key in (row.get("original_key"), row.get("file_key")):
        if key:
            data = storage.read_any(settings, key)
            if data is not None:
                src_key = key
                break
    if data is None:
        raise ValueError(
            "Stored audio file not found; the edits could not be applied. "
            "The file may have been removed from storage."
        )
    spec = _spec_from_settings(settings)
    if gain:
        current = row.get("loudness_lufs")
        base = float(current) if current is not None else spec["lufs"]
        spec["lufs"] = max(-40.0, min(-8.0, base + gain))
    if want_edits:
        spec["edits"] = clean
    ext = row["file_key"].rsplit(".", 1)[-1] if "." in row["file_key"] else spec["output_format"]
    src_ext = src_key.rsplit(".", 1)[-1] if "." in src_key else ext
    spec["output_format"] = ext if ext in audio.OUTPUT_FORMATS else "mp3"
    src = processed_path(f"{uuid.uuid4().hex}.{src_ext}")
    dst = processed_path(f"{uuid.uuid4().hex}.{spec['output_format']}")
    try:
        with open(src, "wb") as fh:
            fh.write(data)
        result = audio.process_file(src, dst, spec)
        if not result["ok"]:
            raise ValueError(f"Could not apply the edits: {result['error']}")
        storer = storage.get_storage(settings)
        with open(dst, "rb") as fh:
            storer.save(row["file_key"], fh.read())
        return {
            "loudness_lufs": result["loudness_lufs"],
            "duration_seconds": result["duration_seconds"],
            "edits": clean,
            "file_url": storer.url_for(row["file_key"]),
        }
    finally:
        for path in (src, dst):
            if os.path.exists(path):
                os.remove(path)


def _apply_gain(row: dict, gain_db: float, settings: dict) -> dict:
    """Re-normalize by `gain_db` relative to current loudness (kept for
    compatibility; delegates to the edit-aware renderer)."""
    rendered = _render_approved_file(row, {}, gain_db, settings)
    return {k: rendered[k] for k in ("loudness_lufs", "duration_seconds") if k in rendered}


def review(
    submission_id: int,
    action: str,
    note: str,
    admin_username: str,
    command: Optional[str] = None,
    visibility: Optional[str] = None,
    gain_db: float = 0.0,
    edits: Optional[dict] = None,
) -> dict:
    """Approve or reject a submission.

    On approve the admin may assign the trigger word (`command`, stored on the
    row and used by the bot index), choose `!` (public) or `#` (private) via
    `visibility`, fine-tune loudness with `gain_db`, and apply manual `edits`
    (trim/EQ/compression/limiter/fades — rendered non-destructively from the
    preserved original with final loudnorm last; the cleaned settings are
    stored in `edits_json`). Rejects keep the file and the reason note.
    """
    with get_conn() as conn:
        row = conn.execute("SELECT * FROM submissions WHERE id = ?", (submission_id,)).fetchone()
        if row is None:
            raise ValueError("Submission not found.")
        row = dict(row)
    if row.get("status") == "processing":
        raise ValueError("This submission is still being processed — try again in a moment.")
    if row.get("status") == "backup" and action == "approve":
        raise ValueError(
            "Backup sounds wait outside the review queue — promote this "
            "backup first (or delete it). Approving it directly would leave "
            "the viewer with two sounds."
        )

    settings = get_all()
    if action == "approve":
        final_command = slugify(command) if command else (row.get("command") or row["name"])
        # The length cap applies to trigger words the admin types in now;
        # a name-derived default (possibly lengthened by a "-2" uniqueness
        # suffix at intake) is grandfathered so approval never dead-ends.
        if command and not name_is_valid(final_command, configured_name_max(settings)):
            raise ValueError(
                f"Trigger word must be 1–{configured_name_max(settings)} letters, digits, hyphens or underscores."
            )
        with get_conn() as conn:
            final_command = _unique_command(conn, final_command, submission_id)
        final_visibility = visibility if visibility in ("public", "private") else row["visibility"]
        gain = max(-12.0, min(12.0, float(gain_db or 0.0)))
        clean = clean_edits(edits or {})
        updates = _render_approved_file(row, clean, gain, settings) if (gain or has_edits(clean)) else {}
        edits_json = json.dumps(clean, sort_keys=True) if has_edits(clean) else None
        with get_conn() as conn:
            conn.execute(
                "UPDATE submissions SET status = 'approved', review_note = NULL, "
                "command = ?, visibility = ?, applied_gain_db = ?, "
                "edits_json = COALESCE(?, edits_json), "
                "loudness_lufs = COALESCE(?, loudness_lufs), "
                "duration_seconds = COALESCE(?, duration_seconds), "
                "file_url = COALESCE(?, file_url), "
                "reviewed_at = ?, reviewed_by = ? WHERE id = ?",
                (
                    final_command,
                    final_visibility,
                    gain if gain else row.get("applied_gain_db"),
                    edits_json,
                    updates.get("loudness_lufs"),
                    updates.get("duration_seconds"),
                    updates.get("file_url"),
                    now_iso(),
                    admin_username,
                    submission_id,
                ),
            )
    elif action == "reject":
        with get_conn() as conn:
            conn.execute(
                "UPDATE submissions SET status = 'rejected', review_note = ?, "
                "reviewed_at = ?, reviewed_by = ? WHERE id = ?",
                (note, now_iso(), admin_username, submission_id),
            )
    else:
        raise ValueError(f"Unknown action: {action}")

    with get_conn() as conn:
        updated = conn.execute("SELECT * FROM submissions WHERE id = ?", (submission_id,)).fetchone()
    updated = dict(updated)
    sync_recording(settings)
    _notify_remote(updated, settings, "submission.reviewed")
    return updated


def return_to_pending(submission_id: int, settings: Optional[dict] = None) -> dict:
    """Send a processed sound (approved/rejected/error) back to the review queue.

    The stored file keeps whatever edits were baked in at the first
    approval; re-approving later re-renders from the preserved original,
    so new edits never stack on top of old ones. The recording sync runs
    afterwards, which drops the row from the approved-only bot index and
    rewrites the spreadsheet with the row back at `pending`.
    """
    settings = settings or get_all()
    with get_conn() as conn:
        row = conn.execute("SELECT * FROM submissions WHERE id = ?", (submission_id,)).fetchone()
        if row is None:
            raise ValueError("Submission not found.")
        row = dict(row)
        if row.get("status") not in ("approved", "rejected", "error"):
            raise ValueError("Only processed sounds can be sent back to the review queue.")
        conn.execute(
            "UPDATE submissions SET status = 'pending', reviewed_at = NULL, "
            "reviewed_by = NULL, review_note = NULL, error = NULL WHERE id = ?",
            (submission_id,),
        )
    with get_conn() as conn:
        updated = conn.execute("SELECT * FROM submissions WHERE id = ?", (submission_id,)).fetchone()
    updated = dict(updated)
    sync_recording(settings)
    _notify_remote(updated, settings, "submission.reviewed")
    return updated


def latest_rejection_for(submitter: str) -> Optional[dict]:
    """Most recent rejected submission for a Twitch username (for the popup)."""
    if not submitter:
        return None
    target = submitter.strip().lower()
    for row in get_submissions(status="rejected", practice=False):  # ordered newest first
        if (row.get("submitter") or "").strip().lower() == target:
            return row
    return None


def delete_submission(submission_id: int, settings: Optional[dict] = None) -> None:
    settings = settings or get_all()
    with get_conn() as conn:
        row = conn.execute("SELECT * FROM submissions WHERE id = ?", (submission_id,)).fetchone()
        if row is None:
            return
        row = dict(row)
        conn.execute("DELETE FROM submissions WHERE id = ?", (submission_id,))
    # Remove stored bytes from whichever backend holds them (a pre-switch
    # backend may still have the only copy). Best-effort: the row is gone
    # either way, and a missing file must not resurrect it.
    for key in (row.get("file_key"), row.get("original_key")):
        if key:
            storage.delete_any(settings, key)
    sync_recording(settings)
    # Optional (default off): deleting an approved primary hands the slot
    # to the user's earliest waiting backup automatically.
    if (not row.get("is_backup") and row.get("status") == "approved"
            and _setting_on(settings, "backup_promote_on_delete")):
        promote_earliest_backup(user_key_for_row(row), settings, practice=bool(row.get("is_practice")))


def get_submissions(status: Optional[str] = None, visibility: Optional[str] = None, practice: Optional[bool] = None) -> list[dict]:
    """Submissions, newest first. practice=None returns both worlds
    (internal bookkeeping); True/False scopes to practice sounds only
    or to the real job only (admin views for a login in/out of
    practice mode)."""
    with get_conn() as conn:
        query, args = "SELECT * FROM submissions", []
        clauses = []
        if status:
            clauses.append("status = ?")
            args.append(status)
        if visibility:
            clauses.append("visibility = ?")
            args.append(visibility)
        if practice is not None:
            clauses.append("COALESCE(is_practice, 0) = ?")
            args.append(1 if practice else 0)
        if clauses:
            query += " WHERE " + " AND ".join(clauses)
        query += " ORDER BY id DESC"
        return [dict(r) for r in conn.execute(query, args).fetchall()]


def submissions_open_now(settings: Optional[dict] = None) -> bool:
    """Whether new submissions are currently accepted.

    Controlled by the `submissions_open` master switch plus optional
    `submissions_opens_at` / `submissions_closes_at` ISO datetimes. Status
    checks and notifications are unaffected — only intake closes.
    """
    settings = settings or get_all()
    if str(settings.get("submissions_open", "true")).strip().lower() not in ("1", "true", "yes", "on"):
        return False
    now = datetime.datetime.now(datetime.timezone.utc)
    for key, is_open_bound in (("submissions_opens_at", True), ("submissions_closes_at", False)):
        raw = (settings.get(key) or "").strip()
        if not raw:
            continue
        try:
            bound = datetime.datetime.fromisoformat(raw.replace("Z", "+00:00"))
        except ValueError:
            # Unparseable window bound: fail closed rather than silently
            # staying open against the admin's intent. (Settings save
            # validates these now, so this only affects legacy values.)
            return False
        if bound.tzinfo is None:
            bound = bound.replace(tzinfo=datetime.timezone.utc)
        if is_open_bound and now < bound:
            return False
        if not is_open_bound and now > bound:
            return False
    return True


def stats(practice: Optional[bool] = None) -> dict:
    with get_conn() as conn:
        if practice is None:
            rows = conn.execute("SELECT status, COUNT(*) AS n FROM submissions GROUP BY status").fetchall()
        else:
            rows = conn.execute(
                "SELECT status, COUNT(*) AS n FROM submissions "
                "WHERE COALESCE(is_practice, 0) = ? GROUP BY status",
                (1 if practice else 0,),
            ).fetchall()
    return {r["status"]: r["n"] for r in rows}


# ---------------------------------------------------------------------------
# staging / processed temp paths (inside the data dir)
# ---------------------------------------------------------------------------
def staging_dir() -> str:
    path = resolve_path("staging")
    os.makedirs(path, exist_ok=True)
    return path


def processed_dir() -> str:
    path = resolve_path("processed")
    os.makedirs(path, exist_ok=True)
    return path


def staged_path(filename: str) -> str:
    ext = filename.rsplit(".", 1)[-1].lower() if "." in filename else "bin"
    return os.path.join(staging_dir(), f"{uuid.uuid4().hex}.{ext}")


def processed_path(filename: str) -> str:
    return os.path.join(processed_dir(), filename)


def recent_processed(limit: int = 10, practice: Optional[bool] = None) -> list[dict]:
    """Last processed submissions (approved/rejected/error), newest first."""
    with get_conn() as conn:
        if practice is None:
            rows = conn.execute(
                "SELECT id, name, submitter, status, review_note, error FROM submissions "
                "WHERE status IN ('approved', 'rejected', 'error') "
                "ORDER BY COALESCE(reviewed_at, created_at) DESC, id DESC LIMIT ?",
                (limit,),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT id, name, submitter, status, review_note, error, COALESCE(is_practice, 0) AS is_practice FROM submissions "
                "WHERE status IN ('approved', 'rejected', 'error') AND COALESCE(is_practice, 0) = ? "
                "ORDER BY COALESCE(reviewed_at, created_at) DESC, id DESC LIMIT ?",
                (1 if practice else 0, limit),
            ).fetchall()
    return [dict(r) for r in rows]
