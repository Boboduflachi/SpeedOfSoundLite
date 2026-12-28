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
import os
import re
import uuid
from typing import Dict, Optional

from . import audio, indexing, spreadsheet, storage
from .config import get_all, resolve_path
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
) -> dict:
    """Run the full automated pipeline. Returns the created submission row."""
    settings = settings or get_all()

    errors = validate_submission(name, submitter, description, visibility, filename, len(data), settings)
    if errors:
        return _insert_row(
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
        )

    with get_conn() as conn:
        name = unique_name(conn, slugify(name))

    staged = staged_path(filename)
    processed = processed_path(f"{uuid.uuid4().hex}.mp3")
    try:
        with open(staged, "wb") as fh:
            fh.write(data)

        result = audio.process_file(staged, processed, _spec_from_settings(settings))
        if result["ok"]:
            ext = (settings.get("output_format") or "mp3").strip().lower()
            key = storage.safe_key(name, ext)
            storer = storage.get_storage(settings)
            with open(processed, "rb") as fh:
                storer.save(key, fh.read())
            file_url = storer.url_for(key)
            status, error = "pending", ""
        else:
            key, file_url = None, None
            status, error = "error", result["error"]

        return _insert_row(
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
        )
    except Exception as exc:  # noqa: BLE001 - surface any failure to the admin
        return _insert_row(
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
        )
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
    sp_err = spreadsheet.sync(settings, rows)
    idx_err = indexing.update_index(settings, rows)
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


def _apply_gain(row: dict, gain_db: float, settings: dict) -> dict:
    """Re-normalize a locally stored file by `gain_db` relative to its current
    measured loudness. Returns updated loudness/duration, or {} if the file
    lives in non-local storage (preview-only adjustment there)."""
    storer = storage.get_storage(settings)
    if not storer.is_local or not row.get("file_key"):
        return {}
    src = storer.local_path(row["file_key"])
    if not src or not os.path.exists(src):
        raise ValueError("Stored audio file not found; the loudness adjustment could not be applied.")
    spec = _spec_from_settings(settings)
    current = row.get("loudness_lufs")
    base = float(current) if current is not None else spec["lufs"]
    spec["lufs"] = max(-40.0, min(-8.0, base + gain_db))
    ext = row["file_key"].rsplit(".", 1)[-1] if "." in row["file_key"] else "mp3"
    dst = processed_path(f"{uuid.uuid4().hex}.{ext}")
    try:
        result = audio.process_file(src, dst, spec)
        if not result["ok"]:
            raise ValueError(f"Could not apply the loudness adjustment: {result['error']}")
        with open(dst, "rb") as fh:
            storer.save(row["file_key"], fh.read())
        return {
            "loudness_lufs": result["loudness_lufs"],
            "duration_seconds": result["duration_seconds"],
        }
    finally:
        if os.path.exists(dst):
            os.remove(dst)


def review(
    submission_id: int,
    action: str,
    note: str,
    admin_username: str,
    command: Optional[str] = None,
    visibility: Optional[str] = None,
    gain_db: float = 0.0,
) -> dict:
    """Approve or reject a submission.

    On approve the admin may assign the trigger word (`command`, stored on the
    row and used by the bot index), choose `!` (public) or `#` (private) via
    `visibility`, and fine-tune loudness with `gain_db` (re-processed into the
    stored file for local storage). Rejects keep the file and the reason note.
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
        updates = _apply_gain(row, gain, settings) if gain else {}
        with get_conn() as conn:
            conn.execute(
                "UPDATE submissions SET status = 'approved', review_note = NULL, "
                "command = ?, visibility = ?, applied_gain_db = ?, "
                "loudness_lufs = COALESCE(?, loudness_lufs), "
                "duration_seconds = COALESCE(?, duration_seconds), "
                "reviewed_at = ?, reviewed_by = ? WHERE id = ?",
                (
                    final_command,
                    final_visibility,
                    gain if gain else row.get("applied_gain_db"),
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
    sync_recording(settings)
    return dict(updated)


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
        if row["file_key"]:
            try:
                storage.get_storage(settings).delete(row["file_key"])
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
