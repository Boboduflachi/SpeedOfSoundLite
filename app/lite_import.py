"""Lite import: feed an external submission DB file into the review queue.

The admin's own site already collected the submissions; its DB file
(spreadsheet/JSON/SQLite) is imported here instead of users uploading
through this app. Flow:

1. Detect + parse the file (CSV/TSV/XLSX/JSON/SQLite, or a ZIP bundle
   containing one) — headers and rows are read as-is.
2. The admin confirms the layout: each original column is mapped to a
   standard field (or kept as a preserved extra column), headers can be
   renamed, and review-generated fields are appended on export.
3. Files are fetched 5 at a time from the locations recorded in the DB
   (URLs, absolute paths, or paths relative to a configured base) and run
   through the normal processing pipeline into the review queue.
4. On approval the final rendered file is uploaded back to the
   destination configured in Lite options (local directory or HTTP PUT),
   and an export DB file (original layout + review results) is generated.

Standard column mapping is by header-name aliases (the external file is
expected to look much like our own exports, but any headers work — they
are preserved as extra columns when unmapped).
"""
from __future__ import annotations

import csv
import io
import math
import json
import os
import re
import sqlite3
import tempfile
import urllib.parse
import urllib.request
import uuid
import wave
import zipfile
from typing import Dict, List, Optional, Tuple

from . import processing, storage
from .config import get_all, resolve_path
from .database import get_conn, now_iso
from .exports import FIELDS, FIELD_LABELS, FIELD_NAMES, FORMAT_EXT, FORMAT_MIME

MAX_ROWS = 5000
FETCH_BATCH = 5

#: Review-generated fields offered as export appends (skipped when the
#: original layout already maps a column to the same field).
APPEND_FIELDS = [
    "status", "file_url", "error", "review_note", "command",
    "duration_seconds", "loudness_lufs", "reviewed_at", "reviewed_by",
]

_LOCATION_FIELDS = ("file_url", "file_path", "file_key")

#: Canonical fields that exist on submission rows but not in the export
#: catalogue — offered in the import mapping so a DB carrying e.g. the
#: submitter's Twitch ID keeps it (and the one-primary-per-viewer rule
#: can key off the name that sits beside it).
IMPORT_FIELDS = [
    ("twitch_id", "Twitch User ID"),
    ("discord_id", "Discord User ID"),
]

_ALIASES = {
    "id": {"id", "idx", "rowid", "number", "no", "soundid", "entryid"},
    "name": {"name", "soundname", "title", "sound", "soundtitle"},
    "command": {"command", "trigger", "triggerword", "botcommand"},
    "original_name": {"originalfilename", "originalfile"},
    "submitter": {"submitter", "submittername", "username", "user", "twitch",
                  "twitchusername", "twitchname", "twitchuser", "author",
                  "submittedby", "viewer"},
    "description": {"description", "desc", "details", "notes", "note",
                    "comment", "comments"},
    "visibility": {"visibility", "visible", "access", "publicprivate"},
    "status": {"status", "state", "result", "decision"},
    "error": {"error", "errorreason", "failure", "processingerror"},
    "review_note": {"reviewnote", "rejectreason", "rejectedreason", "reason"},
    "file_url": {"fileurl", "playlink", "link", "url", "audiourl", "filelink",
                 "downloadurl", "streamurl", "audiourl", "playurl"},
    "file_path": {"filepath", "filelocation", "location", "path", "audiopath",
                  "soundpath", "audio", "audiofile", "soundfile", "soundlink"},
    "file_key": {"filekey", "storedfile", "storagekey"},
    "source_url": {"sourceurl", "originallink", "sourcelink"},
    "external_id": {"externalid", "jobid", "externaljobid", "remoteid"},
    "duration_seconds": {"durationseconds", "length", "lengths", "duration", "len"},
    "loudness_lufs": {"loudnesslufs", "loudness"},
    "created_at": {"createdat", "submitted", "submittedat", "date", "timestamp"},
    "reviewed_at": {"reviewedat", "approvedat", "reviewdate"},
    "reviewed_by": {"reviewedby", "reviewer", "approvedby"},
    "citb": {"citb"},
    "edits_json": {"editsjson", "edits"},
    "twitch_id": {"twitchid", "twitchuserid", "userid", "viewerid", "uid", "broadcasterid"},
    "discord_id": {"discordid", "discorduserid", "discorduid"},
}
# Reverse map normalized alias -> canonical field (first field wins).
_ALIAS_TO_FIELD: Dict[str, str] = {}
for _field, _aliases in _ALIASES.items():
    for _a in _aliases:
        _ALIAS_TO_FIELD.setdefault(_a, _field)
# Header names like "Length (s)" / "Loudness (LUFS)" normalize to these.
_ALIAS_TO_FIELD.update({"lengths": "duration_seconds", "loudnesslufs": "loudness_lufs",
                        "durationseconds": "duration_seconds"})


def _norm(header: str) -> str:
    return re.sub(r"[^a-z0-9]", "", str(header or "").strip().lower())


def _cell_str(value) -> str:
    if value is None:
        return ""
    if isinstance(value, bool):
        return "yes" if value else "no"
    if isinstance(value, float):
        return str(int(value)) if value.is_integer() else repr(value)
    if isinstance(value, (dict, list)):
        return json.dumps(value, ensure_ascii=False)
    text = str(value)
    return text


def _dedupe_headers(raw_headers) -> List[str]:
    out: List[str] = []
    seen: Dict[str, int] = {}
    for i, raw in enumerate(raw_headers):
        header = str(raw if raw is not None else "").strip() or f"Column {i + 1}"
        if header in seen:
            seen[header] += 1
            header = f"{header} ({seen[header]})"
            while header in seen:
                seen[header] = seen.get(header, 1) + 1
                header = f"{header} ({seen[header]})"
        seen[header] = 1
        out.append(header)
    return out


def suggest_mapping(headers: List[str]) -> Dict[str, str]:
    """Best-guess canonical field per original header ('' = keep as extra)."""
    result: Dict[str, str] = {h: "" for h in headers}
    used: set[str] = set()
    # Pass 1: exact field-name matches ("name", "file_url", ...).
    _candidates = FIELD_NAMES + [f for f, _ in IMPORT_FIELDS]
    for h in headers:
        n = _norm(h)
        for field in _candidates:
            if _norm(field) == n and field not in used:
                result[h] = field
                used.add(field)
                break
    # Pass 2: aliases ("Sound Name", "Play / Link", "Length (s)", ...).
    for h in headers:
        if result[h]:
            continue
        field = _ALIAS_TO_FIELD.get(_norm(h), "")
        if field and field not in used:
            result[h] = field
            used.add(field)
    return result


# ---------------------------------------------------------------------------
# Detection + parsing
# ---------------------------------------------------------------------------
def _rows_from_table(table) -> Tuple[List[str], List[Dict[str, str]]]:
    """(headers, rows) from a list-of-lists table whose first row is headers."""
    rows = [r for r in table if r is not None and any(
        (c is not None and str(c).strip() != "") for c in r)]
    if not rows:
        return [], []
    headers = _dedupe_headers(rows[0])
    out = []
    for r in rows[1:]:
        values = [_cell_str(c) for c in list(r)[: len(headers)]]
        values += [""] * (len(headers) - len(values))
        out.append(dict(zip(headers, values)))
    return headers, out[:MAX_ROWS]


def _parse_delimited(text: str, delimiter: str) -> Tuple[List[str], List[Dict[str, str]]]:
    reader = csv.reader(io.StringIO(text), delimiter=delimiter)
    return _rows_from_table(list(reader))


def _sniff_delimiter(text: str, ext: str) -> str:
    if ext == "tsv":
        return "\t"
    for line in text.splitlines():
        if line.strip():
            counts = {d: line.count(d) for d in (",", "\t", ";", "|")}
            best = max(counts.items(), key=lambda kv: kv[1])
            return best[0] if best[1] > 0 else ","
    return ","


def _parse_json(data: bytes) -> Tuple[List[str], List[Dict[str, str]]]:
    obj = json.loads(data.decode("utf-8-sig"))
    rows_data = obj
    if isinstance(obj, dict):
        for key in ("rows", "data", "submissions", "items", "results", "sounds"):
            if isinstance(obj.get(key), list):
                rows_data = obj[key]
                break
        else:
            rows_data = [obj] if obj else []
    if not isinstance(rows_data, list):
        raise ValueError("JSON file does not contain a list of entries.")
    if rows_data and all(isinstance(r, list) for r in rows_data):
        return _rows_from_table(rows_data)
    headers: List[str] = []
    dict_rows = []
    for r in rows_data:
        if not isinstance(r, dict):
            continue
        dict_rows.append(r)
        for k in r.keys():
            h = str(k)
            if h not in headers:
                headers.append(h)
    if not dict_rows:
        raise ValueError("JSON file contains no entry objects.")
    headers = _dedupe_headers(headers)
    # Keys were already unique strings; dedupe only matters for blank keys.
    out = [{str(k): _cell_str(v) for k, v in r.items()} for r in dict_rows]
    return headers, out[:MAX_ROWS]


def _parse_xlsx(data: bytes) -> Tuple[List[str], List[Dict[str, str]]]:
    import openpyxl

    wb = openpyxl.load_workbook(io.BytesIO(data), read_only=True, data_only=True)
    try:
        for ws in wb.worksheets:
            table = [list(row) for row in ws.iter_rows(values_only=True)]
            headers, rows = _rows_from_table(table)
            if headers:
                return headers, rows
        return [], []
    finally:
        wb.close()


def _parse_sqlite(data: bytes) -> Tuple[List[str], List[Dict[str, str]]]:
    fd, path = tempfile.mkstemp(suffix=".db")
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
        conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
        try:
            tables = [r[0] for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' "
                "AND name NOT LIKE 'sqlite_%' ORDER BY name"
            ).fetchall()]
            if not tables:
                raise ValueError("SQLite file contains no tables.")
            table = next((t for t in ("submissions", "sounds", "data") if t in tables), tables[0])
            cols = [r[1] for r in conn.execute(f'PRAGMA table_info("{table}")').fetchall()]
            headers = _dedupe_headers(cols)
            raw_rows = conn.execute(f'SELECT * FROM "{table}" LIMIT {MAX_ROWS}').fetchall()
            rows = [{h: _cell_str(v) for h, v in zip(headers, r)} for r in raw_rows]
            return headers, rows
        finally:
            conn.close()
    finally:
        if os.path.exists(path):
            os.remove(path)


def parse_db_bytes(data: bytes, filename: str) -> Tuple[str, List[str], List[Dict[str, str]]]:
    """Detect the format of an imported DB file and parse (format, headers, rows).

    Raises ValueError with a human-readable reason when the file cannot be
    read as any supported type.
    """
    if not data:
        raise ValueError("The uploaded file is empty.")
    ext = (filename.rsplit(".", 1)[-1].lower() if "." in filename else "")
    # SQLite magic.
    if data[:15] == b"SQLite format 3" or ext in ("db", "sqlite", "sqlite3"):
        try:
            headers, rows = _parse_sqlite(data)
            return "sqlite", headers, rows
        except Exception as exc:  # noqa: BLE001
            raise ValueError(f"Could not read this file as a SQLite database: {exc}") from exc
    # ZIP (XLSX workbook, or a bundle containing a DB file).
    if data[:2] == b"PK":
        try:
            headers, rows = _parse_xlsx(data)
            if headers:
                return "xlsx", headers, rows
        except Exception:  # noqa: BLE001 - fall through to bundle handling
            pass
        try:
            with zipfile.ZipFile(io.BytesIO(data)) as zf:
                inner = [n for n in zf.namelist()
                         if not n.endswith("/") and n.rsplit(".", 1)[-1].lower()
                         in ("csv", "tsv", "json", "xlsx")]
                if not inner:
                    raise ValueError("ZIP file contains no CSV/TSV/JSON/XLSX database file.")
                inner.sort(key=lambda n: (n.count("/"), n))
                fmt, headers, rows = parse_db_bytes(zf.read(inner[0]), inner[0])
                return fmt, headers, rows
        except ValueError:
            raise
        except Exception as exc:  # noqa: BLE001
            raise ValueError(f"Could not read this ZIP file: {exc}") from exc
    # JSON by content.
    stripped = data.lstrip()
    if ext == "json" or stripped[:1] in (b"{", b"["):
        try:
            headers, rows = _parse_json(data)
            return "json", headers, rows
        except ValueError:
            raise
        except Exception as exc:  # noqa: BLE001
            raise ValueError(f"Could not read this file as JSON: {exc}") from exc
    # Excel by extension (non-ZIP path above missed it) or delimited text.
    if ext == "xlsx":
        try:
            headers, rows = _parse_xlsx(data)
            return "xlsx", headers, rows
        except Exception as exc:  # noqa: BLE001
            raise ValueError(f"Could not read this file as an Excel workbook: {exc}") from exc
    if b"\x00" in data[:8192]:
        raise ValueError("Unrecognized file type — expected CSV, TSV, XLSX, JSON or SQLite.")
    try:
        text = data.decode("utf-8-sig")
    except UnicodeDecodeError:
        text = data.decode("latin-1")
    headers, rows = _parse_delimited(text, _sniff_delimiter(text, ext))
    fmt = "tsv" if _sniff_delimiter(text, ext) == "\t" else "csv"
    if not headers:
        raise ValueError("No header row found — the file does not look like a database/spreadsheet.")
    return fmt, headers, rows


# ---------------------------------------------------------------------------
# Import storage
# ---------------------------------------------------------------------------
def create_import(filename: str, detected_format: str, headers: List[str],
                  rows: List[Dict[str, str]], practice: bool = False) -> int:
    with get_conn() as conn:
        cur = conn.execute(
            "INSERT INTO lite_imports(filename, detected_format, headers_json, is_practice, created_at) "
            "VALUES(?, ?, ?, ?, ?)",
            (filename, detected_format, json.dumps(headers, ensure_ascii=False),
             1 if practice else 0, now_iso()),
        )
        import_id = cur.lastrowid
        conn.executemany(
            "INSERT INTO lite_rows(import_id, row_index, raw_json) VALUES(?, ?, ?)",
            [(import_id, i, json.dumps(r, ensure_ascii=False)) for i, r in enumerate(rows)],
        )
    return int(import_id)


def get_import(import_id: int) -> Optional[dict]:
    with get_conn() as conn:
        row = conn.execute("SELECT * FROM lite_imports WHERE id = ?", (import_id,)).fetchone()
    if row is None:
        return None
    rec = dict(row)
    rec["headers"] = json.loads(rec.get("headers_json") or "[]")
    rec["layout"] = json.loads(rec["layout_json"]) if rec.get("layout_json") else None
    with get_conn() as conn:
        rec["total_rows"] = conn.execute(
            "SELECT COUNT(*) FROM lite_rows WHERE import_id = ?", (import_id,)).fetchone()[0]
        rec["fetched_rows"] = conn.execute(
            "SELECT COUNT(*) FROM lite_rows WHERE import_id = ? AND submission_id IS NOT NULL",
            (import_id,)).fetchone()[0]
    return rec


def list_imports(practice: Optional[bool] = None) -> List[dict]:
    """Imports, newest first. practice=None returns both worlds;
    True/False scopes to practice imports only / real imports only."""
    where = ""
    args: tuple = ()
    if practice is not None:
        where = "WHERE COALESCE(i.is_practice, 0) = ? "
        args = (1 if practice else 0,)
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT i.*, COUNT(r.row_index) AS total_rows, "
            "SUM(CASE WHEN r.submission_id IS NOT NULL THEN 1 ELSE 0 END) AS fetched_rows "
            "FROM lite_imports i LEFT JOIN lite_rows r ON r.import_id = i.id "
            + where +
            "GROUP BY i.id ORDER BY i.id DESC",
            args,
        ).fetchall()
    out = []
    for r in rows:
        d = dict(r)
        d["fetched_rows"] = d.get("fetched_rows") or 0
        d["export_filename"] = export_filename_for(d)
        out.append(d)
    return out


def confirmed_batches_pending(practice: Optional[bool] = None) -> List[dict]:
    """Confirmed imports with unfetched rows left (for the dashboard banner)."""
    where = "i.status = 'confirmed'"
    args: list = []
    if practice is not None:
        where += " AND COALESCE(i.is_practice, 0) = ?"
        args.append(1 if practice else 0)
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT i.id AS import_id, i.filename, i.output_format, "
            "COUNT(r.row_index) AS total, "
            "SUM(CASE WHEN r.submission_id IS NULL THEN 1 ELSE 0 END) AS remaining "
            "FROM lite_imports i JOIN lite_rows r ON r.import_id = i.id "
            f"WHERE {where} GROUP BY i.id "
            "HAVING remaining > 0 ORDER BY i.id",
            args,
        ).fetchall()
    return [dict(r) for r in rows]


def layout_or_default(rec: dict) -> dict:
    """Confirmed layout if saved, else the suggested mapping as a draft."""
    if rec.get("layout"):
        return rec["layout"]
    headers = rec.get("headers") or []
    suggested = suggest_mapping(headers)
    return {
        "columns": [
            {"header": h, "label": h, "field": suggested.get(h, ""), "include": True}
            for h in headers
        ],
        "append_fields": list(APPEND_FIELDS),
        "backup_rule": "settings",
    }


def first_row_sample(rec: dict):
    with get_conn() as conn:
        row = conn.execute(
            "SELECT raw_json FROM lite_rows WHERE import_id = ? ORDER BY row_index LIMIT 1",
            (rec["id"],)).fetchone()
    if not row:
        return []
    raw = json.loads(row[0])
    return [raw.get(h, "") for h in rec.get("headers") or []]


def save_layout(import_id: int, layout: dict, source_base_path: str = "",
                source_base_url: str = "", output_format: str = "csv") -> dict:
    columns = layout.get("columns") or []
    included = [c for c in columns if c.get("include")]
    if not included:
        raise ValueError("Pick at least one column to keep in the exported DB file.")
    clean_cols = []
    for c in columns:
        field = str(c.get("field") or "").strip()
        if field and field not in FIELD_NAMES and field not in dict(IMPORT_FIELDS):
            raise ValueError(f"Unknown field mapping: {field}")
        label = str(c.get("label") or "").strip() or str(c.get("header") or "Column")
        clean_cols.append({
            "header": str(c.get("header") or label),
            "label": label,
            "field": field,
            "include": bool(c.get("include")),
        })
    append_fields = [f for f in (layout.get("append_fields") or []) if f in FIELD_NAMES]
    backup_rule = str(layout.get("backup_rule") or "settings").strip().lower()
    if backup_rule not in ("settings", "on", "off"):
        backup_rule = "settings"
    if output_format not in FORMAT_EXT:
        output_format = "csv"
    doc = {"columns": clean_cols, "append_fields": append_fields, "backup_rule": backup_rule}
    with get_conn() as conn:
        conn.execute(
            "UPDATE lite_imports SET layout_json = ?, status = 'confirmed', "
            "source_base_path = ?, source_base_url = ?, output_format = ?, confirmed_at = ? "
            "WHERE id = ?",
            (json.dumps(doc, ensure_ascii=False), (source_base_path or "").strip(),
             (source_base_url or "").strip(), output_format, now_iso(), import_id),
        )
    return doc


def _mapped_values(raw: dict, columns: List[dict]) -> Dict[str, str]:
    mapped: Dict[str, str] = {}
    for c in columns:
        field = c.get("field") or ""
        if field and field not in mapped:
            mapped[field] = raw.get(c.get("header", ""), "") or ""
    return mapped


def _extras_for(raw: dict, columns: List[dict]) -> Dict[str, str]:
    return {c.get("header", ""): raw.get(c.get("header", ""), "")
            for c in columns if not (c.get("field") or "")}


def _choose_location(mapped: Dict[str, str]) -> str:
    for field in _LOCATION_FIELDS:
        if (mapped.get(field) or "").strip():
            return mapped[field].strip()
    for field in ("original_name", "source_url"):
        value = (mapped.get(field) or "").strip()
        if value and ("/" in value or "\\" in value or "://" in value):
            return value
    return ""


def _norm_visibility(value: str) -> str:
    v = (value or "").strip().lower()
    return "private" if ("private" in v or v.startswith("#")) else "public"


def _download_cap(settings: dict) -> int:
    try:
        mb = float(settings.get("max_upload_mb") or 5)
    except (TypeError, ValueError):
        mb = 5.0
    return max(int(mb * 1024 * 1024), 1024 * 1024)


def _read_capped_stream(stream, cap: int) -> bytes:
    chunks, total = [], 0
    while True:
        chunk = stream.read(min(64 * 1024, cap + 1 - total))
        if not chunk:
            break
        chunks.append(chunk)
        total += len(chunk)
        if total > cap:
            raise ValueError(f"File is too large (limit {cap // (1024 * 1024)} MB).")
    return b"".join(chunks)


def _fetch_local(path: str, cap: int) -> bytes:
    if os.path.getsize(path) > cap:
        raise ValueError(f"File is too large (limit {cap // (1024 * 1024)} MB).")
    with open(path, "rb") as fh:
        return fh.read()


def fetch_location_bytes(location: str, rec: dict, settings: dict) -> bytes:
    """Download/read one recorded file location (URL, absolute or relative path)."""
    cap = _download_cap(settings)
    loc = (location or "").strip()
    if not loc:
        raise ValueError("No file location recorded for this row.")
    if loc.startswith("file://"):
        path = urllib.request.url2pathname(urllib.parse.urlparse(loc).path)
        return _fetch_local(path, cap)
    if loc.startswith(("http://", "https://")):
        req = urllib.request.Request(loc, headers={"User-Agent": "soundtst-lite-import"})
        with urllib.request.urlopen(req, timeout=30) as resp:  # noqa: S310 - admin-supplied DB
            return _read_capped_stream(resp, cap)
    if os.path.isabs(loc):
        return _fetch_local(loc, cap)
    # Relative location: base URL first, then base directory, then data dir.
    base_url = (rec.get("source_base_url") or "").strip()
    if base_url:
        url = urllib.parse.urljoin(base_url if base_url.endswith("/") else base_url + "/", loc)
        req = urllib.request.Request(url, headers={"User-Agent": "soundtst-lite-import"})
        with urllib.request.urlopen(req, timeout=30) as resp:  # noqa: S310
            return _read_capped_stream(resp, cap)
    candidates = []
    base_path = (rec.get("source_base_path") or "").strip()
    if base_path:
        candidates.append(os.path.join(resolve_path(base_path), loc))
    candidates.append(resolve_path(loc))
    candidates.append(loc)
    for path in candidates:
        if os.path.isfile(path):
            return _fetch_local(path, cap)
    raise FileNotFoundError(
        "File not found (looked in: " + "; ".join(candidates) + "). "
        "Set the files base directory/URL when confirming the layout."
    )


def _filename_for(location: str, mapped: Dict[str, str]) -> str:
    raw_name = (mapped.get("original_name") or "").strip()
    for candidate in (raw_name, location):
        base = os.path.basename(urllib.parse.unquote(urllib.parse.urlparse(candidate).path or candidate))
        if base and "." in base:
            return base
    ext = ""
    if raw_name and "." in raw_name:
        ext = raw_name.rsplit(".", 1)[-1]
    return f"sound.{ext or 'mp3'}"


def _insert_error_row(settings: dict, mapped: Dict[str, str], filename: str,
                      location: str, message: str, practice: bool = False) -> dict:
    name_seed = (mapped.get("name") or "").strip() or os.path.splitext(filename)[0]
    slug = processing.slugify(name_seed) or "sound"
    with get_conn() as conn:
        name = processing.unique_name(conn, slug)
    return processing._insert_row(
        settings,
        name=name,
        original_name=filename,
        submitter=(mapped.get("submitter") or "").strip() or "unknown",
        description=mapped.get("description") or "",
        visibility=_norm_visibility(mapped.get("visibility") or ""),
        status="error",
        error=message,
        is_practice=1 if practice else 0,
        source="lite",
        source_url=location if location.startswith(("http://", "https://")) else None,
        created_at=now_iso(),
    )


def fetch_next_batch(import_id: int, limit: int = FETCH_BATCH) -> dict:
    """Fetch + auto-process the next `limit` unfetched rows into the review queue."""
    rec = get_import(import_id)
    if rec is None:
        raise ValueError("Import not found.")
    if rec.get("status") != "confirmed":
        raise ValueError("Confirm the import layout before fetching files.")
    layout = layout_or_default(rec)
    columns = layout.get("columns") or []
    is_practice = bool(rec.get("is_practice"))
    settings = get_all()
    proc_settings = dict(settings)
    _backup_rule = str(layout.get("backup_rule") or "settings").strip().lower()
    if _backup_rule == "off":
        proc_settings["backups_enabled"] = "false"
    elif _backup_rule == "on":
        proc_settings["backups_enabled"] = "true"
    # "settings" (default): keep the app's one-primary-per-viewer rule.
    proc_settings.update({
        "max_live_per_user": "0",
        "max_name_length": "64",
        "allowed_extensions": "mp3,wav,m4a,aac,ogg,flac,opus,webm,wma,aiff,m4b",
    })
    with get_conn() as conn:
        pending = conn.execute(
            "SELECT row_index, raw_json FROM lite_rows WHERE import_id = ? "
            "AND submission_id IS NULL ORDER BY row_index LIMIT ?",
            (import_id, int(limit)),
        ).fetchall()
    summary = {"fetched": 0, "ready": 0, "errors": 0, "remaining": 0}
    for row in pending:
        raw = json.loads(row["raw_json"])
        mapped = _mapped_values(raw, columns)
        location = _choose_location(mapped)
        filename = _filename_for(location, mapped)
        name = (mapped.get("name") or "").strip() or os.path.splitext(filename)[0]
        submitter = (mapped.get("submitter") or "").strip() or "unknown"
        description = (mapped.get("description") or "")[:2000]
        visibility = _norm_visibility(mapped.get("visibility") or "")
        submission = None
        if not location:
            submission = _insert_error_row(
                proc_settings, mapped, filename, location,
                "Lite import: no file location recorded for this row — map a column "
                "to File URL / File Path when confirming the layout.",
                practice=is_practice,
            )
        else:
            try:
                data = fetch_location_bytes(location, rec, settings)
            except Exception as exc:  # noqa: BLE001 - per-row failure, keep batch going
                submission = _insert_error_row(
                    proc_settings, mapped, filename, location,
                    f"Lite import: could not download the file from {location}: {exc}",
                    practice=is_practice,
                )
            else:
                try:
                    submission = processing.process_submission(
                        name=name, submitter=submitter, description=description,
                        visibility=visibility, filename=filename, data=data,
                        settings=proc_settings, source="lite",
                        source_url=location if location.startswith(("http://", "https://")) else None,
                        background=False, practice=is_practice,
                    )
                except ValueError as exc:
                    submission = _insert_error_row(
                        proc_settings, mapped, filename, location,
                        f"Lite import: {exc}",
                        practice=is_practice,
                    )
        with get_conn() as conn:
            conn.execute(
                "UPDATE lite_rows SET submission_id = ?, extras_json = ?, "
                "source_location = ?, fetched_at = ? WHERE import_id = ? AND row_index = ?",
                (submission["id"], json.dumps(_extras_for(raw, columns), ensure_ascii=False),
                 location or None, now_iso(), import_id, row["row_index"]),
            )
        summary["fetched"] += 1
        if submission.get("status") == "error":
            summary["errors"] += 1
        else:
            summary["ready"] += 1
    with get_conn() as conn:
        summary["remaining"] = conn.execute(
            "SELECT COUNT(*) FROM lite_rows WHERE import_id = ? AND submission_id IS NULL",
            (import_id,)).fetchone()[0]
    summary["remaining"] = int(summary["remaining"] or 0)
    try:
        summary["export_filename"] = refresh_export_file(import_id)
    except Exception as exc:  # noqa: BLE001 - export refresh must not lose the batch
        summary["export_error"] = f"Could not refresh the export file: {exc}"
    return summary


# ---------------------------------------------------------------------------
# Sample test data (lets the admin try the whole flow with no hosted files)
# ---------------------------------------------------------------------------
def _write_tone_wav(path: str, freq: float, seconds: float = 1.5, rate: int = 22050) -> None:
    frames = b"".join(
        struct_pack(int(12000 * math.sin(2 * math.pi * freq * i / rate)))
        for i in range(int(rate * seconds))
    )
    with wave.open(path, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(rate)
        wf.writeframes(frames)


def struct_pack(value: int) -> bytes:
    import struct as _struct
    return _struct.pack("<h", max(-32767, min(32767, value)))


def _sample_spec():
    headers = ["Sound Name", "Twitch User", "File Path", "Notes"]
    rows = []
    for i in range(1, 8):
        rows.append({
            "Sound Name": f"sample{i}",
            "Twitch User": f"fan{i}",
            "File Path": f"sample{i}.wav",
            "Notes": "Practice sound generated by Lite — approve or reject it freely.",
        })
    return headers, rows


def sample_dir_path() -> str:
    path = resolve_path("lite-sample")
    os.makedirs(path, exist_ok=True)
    return path


def _ensure_sample_files() -> str:
    directory = sample_dir_path()
    for i in range(1, 8):
        path = os.path.join(directory, f"sample{i}.wav")
        if not os.path.exists(path):
            _write_tone_wav(path, freq=330.0 + 55.0 * i)
    return directory


def create_sample_import() -> int:
    """Create a practice import whose files live in data/lite-sample/.

    The layout is pre-saved confirmed with the backup rule OFF: the
    demo submitters (fan1..fan7) quickly gain APPROVED primaries while
    testing, and under the one-primary rule every re-fetched demo
    sound would then be held as a backup forever — never reaching the
    review queue. Practice sounds must always land as pending."""
    directory = _ensure_sample_files()
    headers, rows = _sample_spec()
    import_id = create_import("sample-submissions.csv", "csv", headers, rows, practice=True)
    suggested = suggest_mapping(headers)
    save_layout(
        import_id,
        {
            "columns": [
                {"header": h, "label": h, "field": suggested.get(h, ""), "include": True}
                for h in headers
            ],
            "append_fields": list(APPEND_FIELDS),
            "backup_rule": "off",
        },
        source_base_path=directory,
    )
    return import_id


def build_sample_zip() -> bytes:
    """Downloadable practice pack: sample-submissions.csv + the 7 WAV files."""
    directory = _ensure_sample_files()
    headers, rows = _sample_spec()
    buf = io.StringIO()
    writer = csv.DictWriter(buf, fieldnames=headers)
    writer.writeheader()
    writer.writerows(rows)
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("sample-submissions.csv", buf.getvalue().encode("utf-8-sig"))
        zf.writestr(
            "README.txt",
            "Practice pack for Lite import.\n\n"
            "1. Unzip anywhere.\n"
            "2. In Lite, upload sample-submissions.csv.\n"
            "3. When confirming the layout, set 'Files are in this server directory' "
            "to the folder containing the .wav files (on the same computer that runs the app).\n",
        )
        for i in range(1, 8):
            zf.write(os.path.join(directory, f"sample{i}.wav"), f"sample{i}.wav")
    return out.getvalue()


def _export_stem(rec: dict) -> str:
    stem = os.path.splitext(os.path.basename(rec.get("filename") or "lite-import"))[0] or "lite-import"
    return re.sub(r"[^A-Za-z0-9._-]", "_", stem)


def export_filename_for(rec: dict) -> str:
    fmt = rec.get("output_format") or "csv"
    return f"{_export_stem(rec)}-reviewed.{FORMAT_EXT.get(fmt, 'csv')}"


def refresh_export_file(import_id: int) -> str:
    """Regenerate the import's ONE current DB file (same name, overwritten).

    Called after every fetch batch and every review, so the exported DB
    keeps entering results as the admin goes instead of producing a new
    file per batch. (The snapshot is rebuilt whole each time — XLSX/JSON
    cannot be appended to — but it is always a single up-to-date file.)
    Returns the filename.
    """
    rec = get_import(import_id)
    if rec is None:
        raise ValueError("Import not found.")
    data, filename, _fmt = build_export(import_id)
    from .exports import export_dir

    path = os.path.join(export_dir(), filename)
    with open(path, "wb") as fh:
        fh.write(data)
    return filename


# ---------------------------------------------------------------------------
# Upload-back on approval
# ---------------------------------------------------------------------------
def _upload_http(url: str, token: str, filename: str, data: bytes) -> str:
    target = url + urllib.parse.quote(filename) if url.endswith("/") else url
    req = urllib.request.Request(target, data=data, method="PUT", headers={
        "Content-Type": storage.content_type_for(filename),
        "Content-Length": str(len(data)),
        **({"Authorization": f"Bearer {token}"} if token else {}),
    })
    with urllib.request.urlopen(req, timeout=60) as resp:  # noqa: S310 - admin-configured endpoint
        resp.read()
    return target


def _refresh_quietly(import_id: int) -> None:
    try:
        refresh_export_file(import_id)
    except Exception as exc:  # noqa: BLE001 - the downloadable export rebuilds on demand anyway
        print(f"[soundtst] Lite export refresh failed for import {import_id}: {exc}")


def on_submission_reviewed(row: dict) -> str:
    """Upload an approved lite file back to the configured destination.

    Returns '' on success (or when the row is not a lite import / upload
    mode is none), else a human-readable error (also stored on the row).
    """
    if not row or not row.get("id"):
        return ""
    with get_conn() as conn:
        meta = conn.execute(
            "SELECT import_id, row_index FROM lite_rows WHERE submission_id = ?",
            (row["id"],)).fetchone()
    if meta is None:
        return ""
    if row.get("is_practice"):
        # Practice approvals never upload back anywhere real; the
        # practice import's own export still refreshes quietly.
        _refresh_quietly(meta["import_id"])
        return ""
    if (row.get("status") or "") != "approved":
        _refresh_quietly(meta["import_id"])
        return ""
    settings = get_all()
    mode = (settings.get("lite_upload_mode") or "none").strip().lower()
    if mode == "none":
        _refresh_quietly(meta["import_id"])
        return ""
    import_id, row_index = meta["import_id"], meta["row_index"]

    def _fail(message: str) -> str:
        with get_conn() as conn:
            conn.execute(
                "UPDATE lite_rows SET upload_error = ? WHERE import_id = ? AND row_index = ?",
                (message, import_id, row_index),
            )
        return message

    file_key = row.get("file_key") or ""
    data = storage.read_any(settings, file_key) if file_key else None
    if data is None:
        return _fail("Upload-back failed: the final file is missing from storage.")
    filename = os.path.basename(file_key) or f"sound{uuid.uuid4().hex[:8]}.mp3"
    try:
        if mode == "local":
            dest_dir = resolve_path((settings.get("lite_upload_local_path") or "").strip())
            if not dest_dir:
                return _fail("Upload-back is set to a local directory but no directory is configured.")
            os.makedirs(dest_dir, exist_ok=True)
            path = os.path.join(dest_dir, filename)
            with open(path, "wb") as fh:
                fh.write(data)
            final_location = path
        elif mode == "http":
            url = (settings.get("lite_upload_http_url") or "").strip()
            if not url:
                return _fail("Upload-back is set to HTTP but no upload URL is configured.")
            final_location = _upload_http(
                url, (settings.get("lite_upload_http_token") or "").strip(), filename, data)
        else:
            return ""
    except Exception as exc:  # noqa: BLE001 - recorded on the row, review still succeeds
        return _fail(f"Upload-back failed: {exc}")
    with get_conn() as conn:
        conn.execute(
            "UPDATE lite_rows SET final_location = ?, upload_error = NULL "
            "WHERE import_id = ? AND row_index = ?",
            (final_location, import_id, row_index),
        )
    _refresh_quietly(import_id)
    return ""


# ---------------------------------------------------------------------------
# Export (original layout + review results)
# ---------------------------------------------------------------------------
def _canon_value(sub: Optional[dict], field: str, final_location: str) -> str:
    if sub is None:
        return ""
    if field in ("file_url", "file_path") and final_location:
        return final_location
    from .exports import _value

    return str(_value(sub, field))


def build_export(import_id: int, fmt_override: str = "") -> Tuple[bytes, str, str]:
    rec = get_import(import_id)
    if rec is None:
        raise ValueError("Import not found.")
    layout = layout_or_default(rec)
    columns = [c for c in (layout.get("columns") or []) if c.get("include")]
    mapped_fields = {c.get("field") for c in columns if c.get("field")}
    append_fields = [f for f in (layout.get("append_fields") or [])
                     if f in FIELD_NAMES and f not in mapped_fields]
    headers = [c.get("label") or c.get("header") for c in columns]
    headers += [FIELD_LABELS.get(f, f) for f in append_fields]
    with get_conn() as conn:
        meta_rows = [dict(r) for r in conn.execute(
            "SELECT * FROM lite_rows WHERE import_id = ? ORDER BY row_index",
            (import_id,)).fetchall()]
    rows: List[Dict[str, object]] = []
    for meta in meta_rows:
        raw = json.loads(meta.get("raw_json") or "{}")
        extras = json.loads(meta.get("extras_json") or "{}")
        sub = processing.get_submission(meta["submission_id"]) if meta.get("submission_id") else None
        final_location = meta.get("final_location") or ""
        row: Dict[str, object] = {}
        for c in columns:
            label = c.get("label") or c.get("header")
            field = c.get("field") or ""
            if field:
                row[label] = _canon_value(sub, field, final_location) if sub else raw.get(c.get("header", ""), "")
            else:
                row[label] = extras.get(c.get("header", ""), raw.get(c.get("header", ""), ""))
        for f in append_fields:
            row[FIELD_LABELS.get(f, f)] = _canon_value(sub, f, final_location)
        rows.append(row)
    fmt = fmt_override if fmt_override in FORMAT_EXT else (rec.get("output_format") or "csv")
    if rows:
        from .exports import render

        data = render(fmt, rows)
    elif fmt == "json":
        data = b"[]"
    else:
        buf = io.StringIO()
        writer = csv.writer(buf, delimiter="\t" if fmt == "tsv" else ",")
        writer.writerow(headers)
        data = buf.getvalue().encode("utf-8-sig")
    return data, f"{_export_stem(rec)}-reviewed.{FORMAT_EXT[fmt]}", fmt
