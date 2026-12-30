"""Export system: configurable layouts + CSV/XLSX/JSON/TSV exports + ZIP bundles.

The admin can export the submission database in several formats (CSV, XLSX,
JSON, TSV). Every format ships with a **default layout**; the admin can also
create **custom layouts** (choose fields, reorder them, rename headers) so the
export matches whatever column layout their downstream database expects.

ZIP bundles combine an exported DB file with the matching sound files, laid
out so the files line up with the DB:

    <extract_dir>/submissions.csv          <- generated DB file
    <extract_dir>/<audio_subdir>/airhorn.mp3
    <extract_dir>/<audio_subdir>/hype-clap.mp3

The DB file's `file_path` column contains the audio path relative to the DB
file's directory (i.e. `<audio_subdir>/<file_key>`), so a database import can
resolve each sound.
"""
from __future__ import annotations

import csv
import io
import json
import os
import re
import zipfile
from typing import Dict, List, Optional, Tuple

from .config import get_all, resolve_path
from .database import get_conn, now_iso

# ---------------------------------------------------------------------------
# Field catalogue and default layouts
# ---------------------------------------------------------------------------
FIELDS: List[Tuple[str, str]] = [
    ("id", "ID"),
    ("name", "Sound Name"),
    ("command", "Command"),
    ("original_name", "Original Filename"),
    ("submitter", "Submitter (Twitch)"),
    ("description", "Description"),
    ("visibility", "Visibility"),
    ("citb", "CITB"),
    ("source", "Source"),
    ("source_url", "Source URL"),
    ("external_id", "External Job ID"),
    ("edits_json", "Edits (JSON)"),
    ("status", "Status"),
    ("error", "Error"),
    ("review_note", "Review Note"),
    ("file_url", "File URL"),
    ("file_path", "File Path"),
    ("file_key", "File Key"),
    ("duration_seconds", "Length (s)"),
    ("loudness_lufs", "Loudness (LUFS)"),
    ("created_at", "Submitted"),
    ("reviewed_at", "Reviewed"),
    ("reviewed_by", "Reviewed By"),
]
FIELD_NAMES = [f for f, _ in FIELDS]
FIELD_LABELS = {f: h for f, h in FIELDS}

EXPORT_FORMATS = ("csv", "xlsx", "json", "tsv")
FORMAT_EXT = {"csv": "csv", "xlsx": "xlsx", "json": "json", "tsv": "tsv"}

_PLAIN_NUMBER_RE = re.compile(r"^[+-]?(\d+\.?\d*|\.\d+)([eE][+-]?\d+)?$")


def escape_formula_cell(value):
    """Neutralize spreadsheet formula injection in a text cell.

    Viewer-controlled text (names, submitters, descriptions) flows into
    CSV/XLSX/Google Sheets files the admin opens; a value starting with
    =, +, -, @ (or tab/CR) can be interpreted as a formula. Prefix such
    values with a single quote so they stay inert text. Genuine numbers
    (e.g. negative loudness like "-16.0") are left alone.
    """
    if not isinstance(value, str) or not value:
        return value
    if _PLAIN_NUMBER_RE.match(value.strip()):
        return value
    if value[0] in ("=", "+", "-", "@", "\t", "\r"):
        return "'" + value
    return value

FORMAT_MIME = {
    "csv": "text/csv",
    "xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    "json": "application/json",
    "tsv": "text/tab-separated-values",
    "zip": "application/zip",
}

# Base columns shared by the default layout of every format.
_BASE_COLUMNS = [
    c for c in FIELDS
    if c[0] not in (
        "original_name", "file_key", "reviewed_by", "command", "citb",
        "source", "source_url", "external_id", "edits_json",
    )
]
DEFAULT_LAYOUTS: Dict[str, List[Tuple[str, str]]] = {
    fmt: list(_BASE_COLUMNS) for fmt in EXPORT_FORMATS
}


# ---------------------------------------------------------------------------
# Layout CRUD
# ---------------------------------------------------------------------------
def ensure_default_layouts() -> None:
    """Create the default layout for each format if missing."""
    with get_conn() as conn:
        for fmt, columns in DEFAULT_LAYOUTS.items():
            exists = conn.execute(
                "SELECT 1 FROM export_layouts WHERE format = ? AND is_default = 1", (fmt,)
            ).fetchone()
            if exists:
                continue
            defn = json.dumps([{"field": f, "header": h} for f, h in columns])
            conn.execute(
                "INSERT INTO export_layouts(name, format, definition, is_default, created_at) "
                "VALUES(?, ?, ?, 1, ?)",
                (f"Default {fmt.upper()}", fmt, defn, now_iso()),
            )


def list_layouts(fmt: Optional[str] = None) -> List[dict]:
    query, args = "SELECT * FROM export_layouts", []
    if fmt:
        query += " WHERE format = ?"
        args.append(fmt)
    query += " ORDER BY is_default DESC, id ASC"
    with get_conn() as conn:
        rows = conn.execute(query, args).fetchall()
    return [dict(r) for r in rows]


def get_layout(layout_id: int) -> Optional[dict]:
    with get_conn() as conn:
        row = conn.execute("SELECT * FROM export_layouts WHERE id = ?", (layout_id,)).fetchone()
    return dict(row) if row else None


def get_layout_for(fmt: str, layout_id: Optional[int] = None) -> Tuple[List[Tuple[str, str]], str]:
    """Resolve a layout (by id or the format default) to a column list."""
    if layout_id:
        layout = get_layout(layout_id)
        if layout and layout["format"] == fmt:
            return _parse_definition(layout["definition"]), layout["name"]
    with get_conn() as conn:
        row = conn.execute(
            "SELECT definition, name FROM export_layouts WHERE format = ? AND is_default = 1", (fmt,)
        ).fetchone()
    if row:
        return _parse_definition(row["definition"]), row["name"]
    return list(DEFAULT_LAYOUTS[fmt]), f"Default {fmt.upper()}"


def _parse_definition(definition: str) -> List[Tuple[str, str]]:
    try:
        data = json.loads(definition)
    except json.JSONDecodeError:
        return list(DEFAULT_LAYOUTS.get("csv", _BASE_COLUMNS))
    cols = []
    for item in data:
        field = str(item.get("field", "")).strip()
        if field in FIELD_NAMES:
            cols.append((field, str(item.get("header", FIELD_LABELS.get(field, field)) or field)))
    return cols or list(_BASE_COLUMNS)


def validate_definition(definition: List[dict]) -> List[Tuple[str, str]]:
    """Validate a submitted layout definition; raises ValueError on problems."""
    if not definition:
        raise ValueError("A layout needs at least one field.")
    cols: List[Tuple[str, str]] = []
    seen = set()
    for item in definition:
        field = str(item.get("field", "")).strip()
        header = str(item.get("header", "")).strip()
        if field not in FIELD_NAMES:
            raise ValueError(f"Unknown field selected: {field}")
        if field in seen:
            raise ValueError(f"Field '{field}' is used twice.")
        seen.add(field)
        header = header or FIELD_LABELS[field]
        cols.append((field, header))
    return cols


def save_layout(name: str, fmt: str, definition: List[dict], make_default: bool = False) -> int:
    name = name.strip()
    if not name:
        raise ValueError("Layout name is required.")
    if fmt not in EXPORT_FORMATS:
        raise ValueError(f"Unknown format: {fmt}")
    cols = validate_definition(definition)
    defn = json.dumps([{"field": f, "header": h} for f, h in cols])
    with get_conn() as conn:
        existing = conn.execute("SELECT id FROM export_layouts WHERE name = ?", (name,)).fetchone()
        if existing:
            conn.execute(
                "UPDATE export_layouts SET format = ?, definition = ? WHERE id = ?",
                (fmt, defn, existing["id"]),
            )
            layout_id = existing["id"]
        else:
            cur = conn.execute(
                "INSERT INTO export_layouts(name, format, definition, is_default, created_at) "
                "VALUES(?, ?, ?, 0, ?)",
                (name, fmt, defn, now_iso()),
            )
            layout_id = cur.lastrowid
        if make_default:
            _set_default(conn, layout_id, fmt)
    return layout_id


def _set_default(conn, layout_id: int, fmt: str) -> None:
    conn.execute("UPDATE export_layouts SET is_default = 0 WHERE format = ?", (fmt,))
    conn.execute("UPDATE export_layouts SET is_default = 1 WHERE id = ?", (layout_id,))


def set_default(layout_id: int) -> None:
    layout = get_layout(layout_id)
    if layout is None:
        raise ValueError("Layout not found.")
    with get_conn() as conn:
        _set_default(conn, layout_id, layout["format"])


def delete_layout(layout_id: int) -> None:
    layout = get_layout(layout_id)
    if layout is None:
        return
    if layout["is_default"]:
        raise ValueError("The default layout cannot be deleted.")
    with get_conn() as conn:
        conn.execute("DELETE FROM export_layouts WHERE id = ?", (layout_id,))


# ---------------------------------------------------------------------------
# Filtering
# ---------------------------------------------------------------------------
def filter_submissions(
    submissions: List[dict],
    status="",
    visibility: str = "",
    query: str = "",
) -> List[dict]:
    """Filter by status (single value, comma-separated string, or an
    iterable of values — empty means all statuses), visibility, and a
    name/submitter/description substring query."""
    if isinstance(status, (list, tuple, set)):
        statuses = {str(v).strip() for v in status if str(v).strip()}
    elif status:
        statuses = {t.strip() for t in str(status).split(",") if t.strip()}
    else:
        statuses = set()
    out = []
    for s in submissions:
        if statuses and s.get("status") not in statuses:
            continue
        if visibility and s.get("visibility") != visibility:
            continue
        if query:
            haystack = f"{s.get('name', '')} {s.get('submitter', '')} {s.get('description', '')}".lower()
            if query.lower() not in haystack:
                continue
        out.append(s)
    return out


# ---------------------------------------------------------------------------
# Value rendering
# ---------------------------------------------------------------------------
def _value(sub: dict, field: str, zip_mode: bool = False, audio_subdir: str = "") -> str:
    if field == "file_path":
        if zip_mode:
            # In a ZIP bundle the path must point at the file inside the ZIP;
            # submissions without a stored file get an empty path.
            return f"{audio_subdir}/{sub['file_key']}".lstrip("/") if sub.get("file_key") else ""
        return sub.get("file_url") or ""
    if field == "command":
        return sub.get("command") or sub.get("name") or ""
    if field == "citb":
        return "yes" if sub.get("citb") else "no"
    if field == "duration_seconds" and sub.get("duration_seconds") is not None:
        return f"{float(sub['duration_seconds']):.1f}"
    if field == "loudness_lufs" and sub.get("loudness_lufs") is not None:
        return f"{float(sub['loudness_lufs']):.1f}"
    v = sub.get(field)
    return "" if v is None else str(v)


def _json_value(sub: dict, field: str, zip_mode: bool = False, audio_subdir: str = "") -> object:
    if field == "id":
        return int(sub.get("id") or 0)
    if field == "citb":
        return bool(sub.get("citb"))
    if field == "duration_seconds" and sub.get("duration_seconds") is not None:
        return round(float(sub["duration_seconds"]), 1)
    if field == "loudness_lufs" and sub.get("loudness_lufs") is not None:
        return round(float(sub["loudness_lufs"]), 1)
    return _value(sub, field, zip_mode, audio_subdir)


def build_rows(
    submissions: List[dict],
    layout: List[Tuple[str, str]],
    fmt: str = "csv",
    zip_mode: bool = False,
    audio_subdir: str = "",
) -> List[Dict[str, object]]:
    rows = []
    for sub in submissions:
        row = {}
        for field, header in layout:
            if fmt == "json":
                row[header] = _json_value(sub, field, zip_mode, audio_subdir)
            else:
                row[header] = _value(sub, field, zip_mode, audio_subdir)
        rows.append(row)
    return rows


# ---------------------------------------------------------------------------
# Format rendering
# ---------------------------------------------------------------------------
def render_csv(rows: List[Dict[str, object]], delimiter: str = ",") -> bytes:
    buf = io.StringIO()
    headers = [escape_formula_cell(h) for h in rows[0].keys()] if rows else []
    writer = csv.DictWriter(buf, fieldnames=headers, delimiter=delimiter)
    writer.writeheader()
    for row in rows:
        writer.writerow({
            escape_formula_cell(str(k)): escape_formula_cell(v) for k, v in row.items()
        })
    return buf.getvalue().encode("utf-8-sig")


def render_xlsx(rows: List[Dict[str, object]]) -> bytes:
    import openpyxl
    from openpyxl.styles import Font

    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Submissions"
    headers = list(rows[0].keys()) if rows else []
    ws.append([escape_formula_cell(h) for h in headers])
    for cell in ws[1]:
        cell.font = Font(bold=True)
    for row in rows:
        ws.append([escape_formula_cell(row[h]) for h in headers])
    widths = [max(len(str(h)) for h in headers) + 3 if headers else 12]
    for i, w in enumerate(widths, start=1):
        ws.column_dimensions[openpyxl.utils.get_column_letter(i)].width = w
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def render_json(rows: List[Dict[str, object]]) -> bytes:
    return json.dumps(rows, indent=2, ensure_ascii=False).encode("utf-8")


def render(fmt: str, rows: List[Dict[str, object]]) -> bytes:
    if fmt == "csv":
        return render_csv(rows)
    if fmt == "tsv":
        return render_csv(rows, delimiter="\t")
    if fmt == "xlsx":
        return render_xlsx(rows)
    if fmt == "json":
        return render_json(rows)
    raise ValueError(f"Unknown export format: {fmt}")


def export(
    submissions: List[dict],
    layout: List[Tuple[str, str]],
    fmt: str,
    db_basename: str = "submissions",
    zip_mode: bool = False,
    audio_subdir: str = "",
) -> Tuple[bytes, str]:
    """Return (file_bytes, download_filename) for a database export."""
    rows = build_rows(submissions, layout, fmt, zip_mode, audio_subdir)
    data = render(fmt, rows)
    return data, f"{db_basename}.{FORMAT_EXT[fmt]}"


# ---------------------------------------------------------------------------
# ZIP bundles
# ---------------------------------------------------------------------------
def _read_stored_file(settings: dict, file_key: str) -> Optional[bytes]:
    """Read a stored sound from whichever backend holds it (dual-read:
    the configured backend first, then the other one)."""
    from . import storage

    try:
        return storage.read_any(settings, file_key)
    except Exception:  # noqa: BLE001
        return None


def build_zip(
    submissions: List[dict],
    layout: List[Tuple[str, str]],
    fmt: str,
    extract_dir: str,
    audio_subdir: str,
    db_basename: str,
    storage_settings: dict,
) -> Tuple[Optional[bytes], str]:
    """Build a ZIP with the DB file + matching sound files.

    Returns (zip_bytes, error_message). On success error_message is ''.
    """
    db_bytes, _db_name = export(
        submissions, layout, fmt, db_basename, zip_mode=True, audio_subdir=audio_subdir
    )
    extract_dir = (extract_dir or "").strip("/")
    audio_subdir = (audio_subdir or "").strip("/") or "sounds"

    missing: List[str] = []

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        db_arcname = f"{extract_dir}/{db_basename}.{FORMAT_EXT[fmt]}".lstrip("/")
        zf.writestr(db_arcname, db_bytes)
        for sub in submissions:
            file_key = sub.get("file_key")
            if not file_key:
                continue  # error/rejected submissions with no processed file
            data = _read_stored_file(storage_settings, file_key)
            if data is None:
                missing.append(sub.get("name", file_key))
                continue
            arcname = f"{extract_dir}/{audio_subdir}/{file_key}".lstrip("/")
            zf.writestr(arcname, data)
    if missing:
        return None, "Could not read the stored sound file(s): " + ", ".join(missing)
    return buf.getvalue(), ""


# ---------------------------------------------------------------------------
# Generated-file listing (export directory)
# ---------------------------------------------------------------------------
def export_dir() -> str:
    configured = str(get_all().get("export_dir") or "exports").strip() or "exports"
    path = resolve_path(configured)
    os.makedirs(path, exist_ok=True)
    return path


def list_export_files() -> List[dict]:
    out = []
    for name in sorted(os.listdir(export_dir())):
        path = os.path.join(export_dir(), name)
        if os.path.isfile(path):
            out.append({"name": name, "size": os.path.getsize(path), "mtime": os.path.getmtime(path)})
    return out


def save_export_file(data: bytes, filename: str) -> str:
    """Persist an export to the exports directory with a timestamped name."""
    stamp = now_iso().replace("+", "Z").replace(":", "-")
    safe = re.sub(r"[^A-Za-z0-9._-]", "_", filename)
    path = os.path.join(export_dir(), f"{stamp}-{safe}")
    with open(path, "wb") as fh:
        fh.write(data)
    return path


def export_file_path(name: str) -> Optional[str]:
    """Resolve a download filename to a safe path inside the exports dir."""
    if not re.match(r"^[A-Za-z0-9._-]+$", name or ""):
        return None
    path = os.path.normpath(os.path.join(export_dir(), name))
    if not path.startswith(os.path.normpath(export_dir()) + os.sep):
        return None
    return path if os.path.isfile(path) else None
