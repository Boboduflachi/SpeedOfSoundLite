"""Pluggable spreadsheet recording of every submission.

Backends (selected by the admin in settings):
- csv   : rewrites a CSV file (Excel-friendly, UTF-8 BOM)
- xlsx  : rewrites an Excel workbook with a playable hyperlink in the link column
- sheets: rewrites a Google Sheet via the Sheets API (optional deps)
- web   : no file — the on-site table (always available in the admin panel)

The whole table is regenerated from the database on every change, so the
spreadsheet is always exactly in sync (deleted/renamed submissions do not
linger). Which columns appear — and in which order — is admin-configurable
via the `spreadsheet_columns` setting (comma-separated field keys from the
Exports field catalogue); the default is the classic 12-column recording.
"""
from __future__ import annotations

import csv
import json
import os
import secrets
import string
from typing import Dict, List

from .config import resolve_path
from .exports import FIELDS, FIELD_LABELS, FIELD_NAMES, escape_formula_cell

#: The classic default recording schema (also the fallback when no valid
#: `spreadsheet_columns` setting is present).
COLUMNS: List[tuple[str, str]] = [
    ("id", "ID"),
    ("name", "Sound Name"),
    ("submitter", "Submitter (Twitch)"),
    ("description", "Description"),
    ("visibility", "Visibility"),
    ("status", "Status"),
    ("error", "Error"),
    ("file_url", "Play / Link"),
    ("duration_seconds", "Length (s)"),
    ("loudness_lufs", "Loudness (LUFS)"),
    ("created_at", "Submitted"),
    ("reviewed_at", "Reviewed"),
]

_LEGACY_LABELS = dict(COLUMNS)


# ---------------------------------------------------------------------------
# Custom fields: admin-defined extra columns. Each definition is
# {"key": "custom_xxxxxxxx", "label": "...", "template": "..."} stored as
# JSON in the spreadsheet_custom_fields setting. Templates render standard
# fields via {field} placeholders (e.g. "!{command}"); an empty template
# yields a blank column (handy for notes typed into the recording).
# ---------------------------------------------------------------------------
def parse_custom_fields(settings: dict) -> List[Dict[str, str]]:
    """Resolve validated custom-field definitions from settings."""
    raw = str((settings or {}).get("spreadsheet_custom_fields") or "").strip()
    if not raw:
        return []
    try:
        data = json.loads(raw)
    except (json.JSONDecodeError, TypeError):
        return []
    if not isinstance(data, list):
        return []
    out: List[Dict[str, str]] = []
    seen: set[str] = set()
    for item in data:
        if not isinstance(item, dict):
            continue
        key = str(item.get("key") or "").strip()
        label = str(item.get("label") or "").strip()
        template = str(item.get("template") or "")
        if not key.startswith("custom_") or len(key) > 80:
            continue
        if any(c.isspace() or c in ",;" for c in key):
            continue
        if key in seen or not label or len(label) > 60 or len(template) > 500:
            continue
        seen.add(key)
        out.append({"key": key, "label": label, "template": template})
    return out


def dump_custom_fields(defs: List[Dict[str, str]]) -> str:
    clean = [
        {"key": str(d.get("key") or ""), "label": str(d.get("label") or ""),
         "template": str(d.get("template") or "")}
        for d in defs
    ]
    return json.dumps(clean, ensure_ascii=False)


def available_fields(settings: dict) -> List[tuple[str, str]]:
    """Standard export-catalogue fields plus admin custom fields."""
    return list(FIELDS) + [(d["key"], d["label"]) for d in parse_custom_fields(settings)]


def make_custom_key(existing) -> str:
    taken = {str(d.get("key")) for d in (existing or [])}
    while True:
        key = "custom_" + secrets.token_hex(4)
        if key not in taken:
            return key


def validate_custom_field(label: str, template: str) -> str:
    if not str(label or "").strip() or len(str(label).strip()) > 60:
        return "Custom field label must be 1-60 characters."
    if len(str(template or "")) > 500:
        return "Custom field template must be at most 500 characters."
    return ""


def _render_custom_template(sub: dict, template: str) -> str:
    """Render a custom-field template against one submission row.

    Placeholders reference standard fields ({name}, {submitter},
    {command}, ...); unknown placeholders render empty. Never raises.
    """
    if not template:
        return ""
    values = {field: _format_value(sub, field) for field in FIELD_NAMES}
    out = []
    try:
        parsed = list(string.Formatter().parse(template))
    except ValueError:
        return template
    for literal, field_name, format_spec, conversion in parsed:
        out.append(literal)
        if field_name is None:
            continue
        base = field_name.split(".")[0].split("[")[0].strip()
        value = values.get(base, "")
        if conversion == "r":
            value = repr(value)
        elif conversion == "a":
            value = ascii(value)
        elif conversion == "s":
            value = str(value)
        if format_spec:
            try:
                value = format(value, format_spec)
            except (TypeError, ValueError):
                pass
        out.append(str(value))
    return "".join(out)


def parse_columns(settings: dict) -> List[tuple[str, str]]:
    """Resolve the configured spreadsheet columns [(field, header), ...]."""
    raw = str((settings or {}).get("spreadsheet_columns") or "").strip()
    if not raw:
        return list(COLUMNS)
    labels = dict(FIELD_LABELS)
    for defn in parse_custom_fields(settings):
        labels[defn["key"]] = defn["label"]
    cols: List[tuple[str, str]] = []
    seen: set[str] = set()
    for token in raw.replace(";", ",").split(","):
        key = token.strip()
        if not key or key in seen:
            continue
        label = _LEGACY_LABELS.get(key) or labels.get(key)
        if label is None:
            continue  # unknown field: settings validation rejects these
        seen.add(key)
        cols.append((key, label))
    return cols or list(COLUMNS)


def column_letter(index: int) -> str:
    """1-based column index → spreadsheet letters (1='A', 27='AA')."""
    import openpyxl.utils

    return openpyxl.utils.get_column_letter(index)


def _format_value(sub: dict, key: str, custom_map=None) -> str:
    if custom_map and key in custom_map:
        return _render_custom_template(sub, str(custom_map[key].get("template") or ""))
    if key == "command":
        return str(sub.get("command") or sub.get("name") or "")
    if key == "citb":
        return "yes" if sub.get("citb") else "no"
    if key == "file_path":
        return str(sub.get("file_url") or "")
    val = sub.get(key)
    if key in ("duration_seconds", "loudness_lufs") and val is not None:
        try:
            return f"{float(val):.1f}"
        except (TypeError, ValueError):
            return str(val)
    return "" if val is None else str(val)


def format_row(sub: dict, cols: List[tuple[str, str]] | None = None,
               custom_fields=None) -> Dict[str, str]:
    cols = cols if cols is not None else COLUMNS
    if isinstance(custom_fields, dict):
        custom_map = custom_fields
    elif custom_fields:
        custom_map = {str(d.get("key")): d for d in custom_fields if isinstance(d, dict)}
    else:
        custom_map = None
    return {
        key: escape_formula_cell(_format_value(sub, key, custom_map)) for key, _label in cols
    }


def build_rows(submissions: List[dict], cols: List[tuple[str, str]] | None = None,
               custom_fields=None) -> List[Dict[str, str]]:
    return [format_row(s, cols, custom_fields) for s in submissions]


# ---------------------------------------------------------------------------
# Backends
# ---------------------------------------------------------------------------
def write_csv(path: str, rows: List[Dict[str, str]], cols: List[tuple[str, str]] | None = None) -> None:
    cols = cols if cols is not None else COLUMNS
    os.makedirs(os.path.dirname(resolve_path(path)) or ".", exist_ok=True)
    with open(resolve_path(path), "w", newline="", encoding="utf-8-sig") as fh:
        writer = csv.DictWriter(fh, fieldnames=[k for k, _ in cols], extrasaction="ignore")
        writer.writeheader()
        writer.writerows(rows)


def write_xlsx(path: str, rows: List[Dict[str, str]], cols: List[tuple[str, str]] | None = None) -> None:
    import openpyxl
    from openpyxl.styles import Font

    cols = cols if cols is not None else COLUMNS
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Submissions"
    headers = [label for _k, label in cols]
    ws.append(headers)
    for cell in ws[1]:
        cell.font = Font(bold=True)
    keys = [k for k, _ in cols]
    for row in rows:
        ws.append([row.get(k, "") for k in keys])
        if "file_url" in keys and row.get("file_url"):
            # Make the link cell a clickable, playable hyperlink.
            cell = ws.cell(row=ws.max_row, column=keys.index("file_url") + 1)
            cell.hyperlink = row["file_url"]
            cell.style = "Hyperlink"
    for i, header in enumerate(headers, start=1):
        width = max(12, len(str(header)) + 3)
        ws.column_dimensions[column_letter(i)].width = width
    os.makedirs(os.path.dirname(resolve_path(path)) or ".", exist_ok=True)
    wb.save(resolve_path(path))


def _sheet_range(title: str, rng: str) -> str:
    """Quote a sheet title for A1 notation (titles with spaces/special
    characters otherwise break or mis-target the range)."""
    quoted = "'" + str(title).replace("'", "''") + "'"
    return f"{quoted}!{rng}"


def write_google_sheets(settings: dict, rows: List[Dict[str, str]], cols: List[tuple[str, str]] | None = None) -> str:
    """Rewrite the whole sheet from the database. Returns an error
    message, or ''. Regenerating wholesale (instead of upserting by name)
    means deleted/renamed submissions never linger as stale rows."""
    cols = cols if cols is not None else COLUMNS
    sheet_id = (settings.get("gsheet_id") or "").strip()
    sa_path = (settings.get("gsheet_sa_path") or "").strip()
    if not sheet_id or not sa_path:
        return "Google Sheets selected but no spreadsheet ID or service-account JSON path is configured."
    try:
        from google.oauth2 import service_account
        from googleapiclient import discovery
    except ImportError:
        return "Google Sheets selected but google-api-python-client is not installed (pip install google-api-python-client google-auth)."
    if not os.path.exists(resolve_path(sa_path)):
        return f"Google Sheets service-account file not found at {sa_path}."
    creds = service_account.Credentials.from_service_account_file(
        resolve_path(sa_path), scopes=["https://www.googleapis.com/auth/spreadsheets"]
    )
    service = discovery.build("sheets", "v4", credentials=creds)
    spreadsheet = service.spreadsheets().get(spreadsheetId=sheet_id, fields="sheets.properties.title").execute()
    title = spreadsheet["sheets"][0]["properties"]["title"]
    keys = [k for k, _ in cols]
    last_col = column_letter(len(cols))
    values = [[label for _k, label in cols]] + [[row.get(k, "") for k in keys] for row in rows]
    # Clear a generous area first so rows beyond the new end (from rows
    # deleted since the last sync) do not survive, then write everything.
    service.spreadsheets().values().clear(
        spreadsheetId=sheet_id,
        range=_sheet_range(title, f"A1:{last_col}100000"),
        body={},
    ).execute()
    service.spreadsheets().values().update(
        spreadsheetId=sheet_id,
        range=_sheet_range(title, "A1"),
        valueInputOption="RAW",
        body={"values": values},
    ).execute()
    return ""


def sync(settings: dict, submissions: List[dict], cols: List[tuple[str, str]] | None = None) -> str:
    """Write all submissions to the configured spreadsheet backend.
    Returns an error message, or '' on success."""
    cols = cols if cols is not None else parse_columns(settings)
    rows = build_rows(submissions, cols, parse_custom_fields(settings))
    backend = (settings.get("spreadsheet_backend") or "csv").strip().lower()
    try:
        if backend == "csv":
            write_csv(settings.get("csv_path", "data/sounds.csv"), rows, cols)
        elif backend == "xlsx":
            write_xlsx(settings.get("xlsx_path", "data/sounds.xlsx"), rows, cols)
        elif backend == "sheets":
            return write_google_sheets(settings, rows, cols)
        elif backend == "web":
            return ""  # the on-site table is the source of truth
        else:
            return f"Unknown spreadsheet backend: {backend}"
    except OSError as exc:
        return f"Could not write spreadsheet: {exc}"
    return ""


def backend_status(settings: dict) -> str:
    backend = (settings.get("spreadsheet_backend") or "csv").strip().lower()
    if backend == "csv":
        return f"CSV → {resolve_path(settings.get('csv_path', 'data/sounds.csv'))}"
    if backend == "xlsx":
        return f"Excel → {resolve_path(settings.get('xlsx_path', 'data/sounds.xlsx'))}"
    if backend == "sheets":
        sid = settings.get("gsheet_id", "")
        return f"Google Sheet {sid or '(not configured)'}"
    return "On-site table (always available)"
