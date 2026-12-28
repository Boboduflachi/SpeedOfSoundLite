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
import re
import threading
import uuid
from typing import Dict, Optional

from . import audio, indexing, remote, spreadsheet, storage
from .config import effective_modules, get_all, resolve_path, setting_on
from .database import get_conn, now_iso

_NAME_RE = re.compile(r"^[a-z0-9_-]{1,32}$")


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


def name_is_valid(name: str) -> bool:
    return bool(_NAME_RE.match(name))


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
    if _edit_on(raw, "silence_trim"):
        out["silence_trim"] = True
    for key in ("eq_low", "eq_mid", "eq_high"):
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
        "silence_trim": get("edit_silence_trim"),
        "eq_low": get("edit_eq_low"),
        "eq_mid": get("edit_eq_mid"),
        "eq_high": get("edit_eq_high"),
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
    }
    return clean_edits(raw)


def _notify_remote(row: dict, settings: dict, event: str) -> None:
    """Fire the signed webhook for remote jobs (best-effort, off-thread)."""
    if not row or not row.get("external_id"):
        return
    if not (settings.get("remote_callback_url") or "").strip():
        return
    if not remote.callback_event_enabled(settings, event):
        return
    snapshot = dict(row)

    def _send():
        remote.send_callback(snapshot, settings, event=event)

    threading.Thread(target=_send, daemon=True, name="remote-callback").start()


def _spec_from_settings(settings: dict) -> dict:
    return {
        "lufs": float(settings.get("loudness_lufs", "-20")),
        "tp": float(settings.get("true_peak_db", "-1.5")),
        "lra": float(settings.get("loudness_range", "11")),
        "bitrate_kbps": int(settings.get("bitrate_kbps", "192")),
        "sample_rate": int(settings.get("sample_rate", "44100")),
        "channels": int(settings.get("channels", "2")),
        "max_duration": float(settings.get("max_duration_seconds", "10")),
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
    if not name or not slug:
        errors.append("A sound name is required.")
    elif not name_is_valid(slug):
        errors.append(
            "Sound names must be 1–32 characters using only letters, digits, "
            "hyphens and underscores (no spaces or <> brackets)."
        )
    if not submitter or len(submitter.strip()) < 2:
        errors.append("A Twitch username is required.")
    if visibility not in ("public", "private"):
        errors.append("Visibility must be public or private.")
    ext = (filename.rsplit(".", 1)[-1].lower() if "." in filename else "")
    allowed = [e.strip().lower() for e in settings.get("allowed_extensions", "").split(",") if e.strip()]
    if allowed and ext not in allowed:
        errors.append(
            f"Unsupported file type '.{ext}'. Allowed: {', '.join(allowed)}."
        )
    max_mb = float(settings.get("max_upload_mb", "25"))
    if size_bytes > max_mb * 1024 * 1024:
        errors.append(f"File is too large (limit {max_mb:g} MB).")
    return errors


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
) -> dict:
    """Run the full automated pipeline. Returns the created submission row.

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

    errors = validate_submission(name, submitter, description, visibility, filename, len(data), settings)
    if errors:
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
            discord_id=discord_id,
            source=source,
            source_url=source_url,
            external_id=external_id,
            twitch_id=str(twitch_id) if twitch_id else None,
        )
        _notify_remote(row, settings, "submission.processed")
        return row

    with get_conn() as conn:
        name = unique_name(conn, slugify(name))

    staged = staged_path(filename)
    processed = processed_path(f"{uuid.uuid4().hex}.mp3")
    try:
        with open(staged, "wb") as fh:
            fh.write(data)

        result = audio.process_file(staged, processed, _spec_from_settings(settings))
        original_key = None
        if result["ok"]:
            ext = (settings.get("output_format") or "mp3").strip().lower()
            key = storage.safe_key(name, ext)
            storer = storage.get_storage(settings)
            with open(processed, "rb") as fh:
                storer.save(key, fh.read())
            file_url = storer.url_for(key)
            status, error = "pending", ""
            # Preserve the untouched upload for non-destructive edit renders
            # at approval. Under originals/ so it is never web-addressable
            # through /files directly on local storage.
            in_ext = re.sub(r"[^a-z0-9]", "", (filename.rsplit(".", 1)[-1].lower() if "." in filename else "mp3")) or "mp3"
            candidate_key = f"originals/{name}.{in_ext}"
            try:
                storer.save(candidate_key, data)
                original_key = candidate_key
            except Exception:  # noqa: BLE001 - edits fall back to the processed file
                original_key = None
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
            error=error,
            file_key=key,
            file_url=file_url,
            duration_seconds=result["duration_seconds"],
            loudness_lufs=result["loudness_lufs"],
            citb=1 if citb else 0,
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
            discord_id=discord_id,
            source=source,
            source_url=source_url,
            external_id=external_id,
            twitch_id=str(twitch_id) if twitch_id else None,
        )
        _notify_remote(row, settings, "submission.processed")
        return row
    finally:
        for path in (staged, processed):
            if os.path.exists(path):
                os.remove(path)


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


def sync_recording(settings: Optional[dict] = None) -> tuple[str, str]:
    """Regenerate the spreadsheet and bot index from the database.
    Returns (spreadsheet_error, index_error)."""
    settings = settings or get_all()
    with get_conn() as conn:
        rows = [dict(r) for r in conn.execute("SELECT * FROM submissions ORDER BY id")]
        storer = storage.get_storage(settings)
        for r in rows:
            if r.get("file_key") and storer.is_local:
                p = storer.local_path(r["file_key"])
                r["_local_path"] = p or ""
    modules = effective_modules(settings)
    sp_err = spreadsheet.sync(settings, rows) if modules["module_spreadsheet"] else ""
    idx_err = indexing.update_index(settings, rows) if modules["module_bot_index"] else ""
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


def _local_source_path(row: dict, storer) -> Optional[str]:
    """Path to render from: the preserved original when available, else the
    currently stored processed file."""
    if row.get("original_key"):
        try:
            original = storer.local_path(row["original_key"])
        except Exception:  # noqa: BLE001
            original = None
        if original and os.path.exists(original):
            return original
    if row.get("file_key"):
        path = storer.local_path(row["file_key"])
        if path and os.path.exists(path):
            return path
    return None


def _render_approved_file(row: dict, edits: dict, gain_db: float, settings: dict) -> dict:
    """Render the approved file from the preserved original + admin edits.

    The edit chain (trim/EQ/compression/limiter/fades) runs first and the
    loudness normalization is always the final pass, so edits never fight
    the loudness target. `gain_db` (the review slider) offsets the target
    relative to the currently stored loudness, matching prior behaviour.
    Returns updated loudness/duration (and the cleaned edits), or {} when
    there is nothing to render / storage is non-local for a gain-only tweak.
    """
    clean = clean_edits(edits or {})
    want_edits = has_edits(clean)
    gain = float(gain_db or 0.0)
    if not want_edits and not gain:
        return {}
    storer = storage.get_storage(settings)
    if not storer.is_local:
        if want_edits:
            raise ValueError(
                "Manual edit rendering needs local storage — this deployment stores files in S3, "
                "so the edits could not be baked in. (The loudness slider preview still works.)"
            )
        return {}
    if not row.get("file_key"):
        raise ValueError("Stored audio file not found; the edits could not be applied.")
    src = _local_source_path(row, storer)
    if not src:
        raise ValueError("Stored audio file not found; the edits could not be applied.")
    spec = _spec_from_settings(settings)
    if gain:
        current = row.get("loudness_lufs")
        base = float(current) if current is not None else spec["lufs"]
        spec["lufs"] = max(-40.0, min(-8.0, base + gain))
    if want_edits:
        spec["edits"] = clean
    ext = row["file_key"].rsplit(".", 1)[-1] if "." in row["file_key"] else "mp3"
    dst = processed_path(f"{uuid.uuid4().hex}.{ext}")
    try:
        result = audio.process_file(src, dst, spec)
        if not result["ok"]:
            raise ValueError(f"Could not apply the edits: {result['error']}")
        with open(dst, "rb") as fh:
            storer.save(row["file_key"], fh.read())
        return {
            "loudness_lufs": result["loudness_lufs"],
            "duration_seconds": result["duration_seconds"],
            "edits": clean,
        }
    finally:
        if os.path.exists(dst):
            os.remove(dst)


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

    settings = get_all()
    if action == "approve":
        final_command = slugify(command) if command else (row.get("command") or row["name"])
        if not name_is_valid(final_command):
            raise ValueError("Trigger word must be 1–32 letters, digits, hyphens or underscores.")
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
                "reviewed_at = ?, reviewed_by = ? WHERE id = ?",
                (
                    final_command,
                    final_visibility,
                    gain if gain else row.get("applied_gain_db"),
                    edits_json,
                    updates.get("loudness_lufs"),
                    updates.get("duration_seconds"),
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


def latest_rejection_for(submitter: str) -> Optional[dict]:
    """Most recent rejected submission for a Twitch username (for the popup)."""
    if not submitter:
        return None
    target = submitter.strip().lower()
    for row in get_submissions(status="rejected"):  # ordered newest first
        if (row.get("submitter") or "").strip().lower() == target:
            return row
    return None


def delete_submission(submission_id: int, settings: Optional[dict] = None) -> None:
    settings = settings or get_all()
    with get_conn() as conn:
        row = conn.execute("SELECT * FROM submissions WHERE id = ?", (submission_id,)).fetchone()
        if row is None:
            return
        storer = storage.get_storage(settings)
        original_key = row["original_key"] if "original_key" in row.keys() else None
        for key in (row["file_key"], original_key):
            if key:
                try:
                    storer.delete(key)
                except Exception:
                    pass  # file may already be gone
        conn.execute("DELETE FROM submissions WHERE id = ?", (submission_id,))
    sync_recording(settings)


def get_submissions(status: Optional[str] = None, visibility: Optional[str] = None) -> list[dict]:
    with get_conn() as conn:
        query, args = "SELECT * FROM submissions", []
        clauses = []
        if status:
            clauses.append("status = ?")
            args.append(status)
        if visibility:
            clauses.append("visibility = ?")
            args.append(visibility)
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
            continue
        if bound.tzinfo is None:
            bound = bound.replace(tzinfo=datetime.timezone.utc)
        if is_open_bound and now < bound:
            return False
        if not is_open_bound and now > bound:
            return False
    return True


def stats() -> dict:
    with get_conn() as conn:
        rows = conn.execute("SELECT status, COUNT(*) AS n FROM submissions GROUP BY status").fetchall()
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
