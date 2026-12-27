"""Pluggable spreadsheet recording of every submission.

Backends (selected by the admin in settings):
- csv   : rewrites a CSV file (Excel-friendly, UTF-8 BOM)
- xlsx  : rewrites an Excel workbook with a playable hyperlink in the link column
- sheets: upserts rows into a Google Sheet via the Sheets API (optional deps)
- web   : no file — the on-site table (always available in the admin panel)

The whole table is regenerated from the database on every change, so the
spreadsheet is always exactly in sync.
"""
from __future__ import annotations

import csv
import os
from typing import Dict, List

from .config import resolve_path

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


def format_row(sub: dict) -> Dict[str, str]:
    row = {}
    for key, _label in COLUMNS:
        val = sub.get(key)
        if key == "duration_seconds" and val is not None:
            val = f"{float(val):.1f}"
        if key == "loudness_lufs" and val is not None:
            val = f"{float(val):.1f}"
        row[key] = "" if val is None else str(val)
    return row


def build_rows(submissions: List[dict]) -> List[Dict[str, str]]:
    return [format_row(s) for s in submissions]


# ---------------------------------------------------------------------------
# Backends
# ---------------------------------------------------------------------------
def write_csv(path: str, rows: List[Dict[str, str]]) -> None:
    os.makedirs(os.path.dirname(resolve_path(path)) or ".", exist_ok=True)
    with open(resolve_path(path), "w", newline="", encoding="utf-8-sig") as fh:
        writer = csv.DictWriter(fh, fieldnames=[k for k, _ in COLUMNS])
        writer.writeheader()
        writer.writerows(rows)


def write_xlsx(path: str, rows: List[Dict[str, str]]) -> None:
    import openpyxl
    from openpyxl.styles import Font

    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Submissions"
    headers = [label for _k, label in COLUMNS]
    ws.append(headers)
    for cell in ws[1]:
        cell.font = Font(bold=True)
    for row in rows:
        ws.append([row[k] for k, _ in COLUMNS])
        if row.get("file_url"):
            # Make the link cell a clickable, playable hyperlink.
            cell = ws.cell(row=ws.max_row, column=[k for k, _ in COLUMNS].index("file_url") + 1)
            cell.hyperlink = row["file_url"]
            cell.style = "Hyperlink"
    widths = [6, 26, 22, 40, 10, 11, 30, 34, 10, 12, 20, 20]
    for i, w in enumerate(widths, start=1):
        ws.column_dimensions[openpyxl.utils.get_column_letter(i)].width = w
    os.makedirs(os.path.dirname(resolve_path(path)) or ".", exist_ok=True)
    wb.save(resolve_path(path))


def write_google_sheets(settings: dict, rows: List[Dict[str, str]]) -> str:
    """Upsert rows into a Google Sheet. Returns an error message, or ''."""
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
    values = [[row[k] for k, _ in COLUMNS] for row in rows]

    # Upsert: find rows where the Sound Name column matches, else append.
    result = service.spreadsheets().values().get(
        spreadsheetId=sheet_id, range=f"{title}!A:L"
    ).execute()
    existing = result.get("values") or []
    name_col = [k for k, _ in COLUMNS].index("name")
    existing_names = {r[name_col] for r in existing[1:] if len(r) > name_col}

    new_rows = [r for r in values if r[name_col] not in existing_names]
    updates = {r[name_col]: r for r in values if r[name_col] in existing_names}
    body = {"values": new_rows}
    if new_rows:
        service.spreadsheets().values().append(
            spreadsheetId=sheet_id, range=f"{title}!A1", valueInputOption="RAW", body=body
        ).execute()
    for idx, row in enumerate(existing[1:], start=2):
        if row and row[name_col] in updates:
            service.spreadsheets().values().update(
                spreadsheetId=sheet_id,
                range=f"{title}!A{idx}",
                valueInputOption="RAW",
                body={"values": [updates[row[name_col]]], "majorDimension": "ROWS"},
            ).execute()
    return ""


def sync(settings: dict, submissions: List[dict]) -> str:
    """Write all submissions to the configured spreadsheet backend.
    Returns an error message, or '' on success."""
    rows = build_rows(submissions)
    backend = (settings.get("spreadsheet_backend") or "csv").strip().lower()
    try:
        if backend == "csv":
            write_csv(settings.get("csv_path", "data/sounds.csv"), rows)
        elif backend == "xlsx":
            write_xlsx(settings.get("xlsx_path", "data/sounds.xlsx"), rows)
        elif backend == "sheets":
            return write_google_sheets(settings, rows)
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
