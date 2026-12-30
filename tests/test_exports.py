"""Tests for the export system: layouts, formats, filters, and ZIP bundles."""
from __future__ import annotations

import csv
import io
import json
import os
import re
import zipfile

import pytest

from conftest import make_audio, poll_job, tone_bytes, wait_for_status


# ---------------------------------------------------------------------------
# Layouts
# ---------------------------------------------------------------------------
def test_default_layouts_exist(data_dir):
    from app import exports

    exports.ensure_default_layouts()
    layouts = exports.list_layouts()
    defaults = {l["format"]: l for l in layouts if l["is_default"]}
    assert set(defaults.keys()) == set(exports.EXPORT_FORMATS)
    for fmt in exports.EXPORT_FORMATS:
        cols, name = exports.get_layout_for(fmt)
        assert cols, f"default layout for {fmt} is empty"
        assert name == f"Default {fmt.upper()}"


def test_custom_layout_crud(data_dir):
    from app import exports

    exports.ensure_default_layouts()
    layout_id = exports.save_layout(
        "Bot DB layout", "csv",
        [{"field": "name", "header": "Sound"},
         {"field": "submitter", "header": "User"},
         {"field": "file_path", "header": "Path"}],
    )
    layouts = exports.list_layouts("csv")
    custom = next(l for l in layouts if l["id"] == layout_id)
    assert custom["name"] == "Bot DB layout"
    cols, _ = exports.get_layout_for("csv", layout_id)
    assert cols == [("name", "Sound"), ("submitter", "User"), ("file_path", "Path")]

    # duplicate field → rejected
    with pytest.raises(ValueError):
        exports.save_layout("Bad", "csv", [{"field": "name", "header": "A"},
                                           {"field": "name", "header": "B"}])
    # unknown field → rejected
    with pytest.raises(ValueError):
        exports.save_layout("Bad2", "csv", [{"field": "nope", "header": "A"}])

    # a second custom layout can be deleted
    second_id = exports.save_layout(
        "Temp layout", "csv", [{"field": "name", "header": "Sound"}]
    )
    exports.delete_layout(second_id)
    assert all(l["id"] != second_id for l in exports.list_layouts("csv"))

    # the built-in default cannot be deleted while it is the default
    builtin = next(l for l in exports.list_layouts("csv") if l["name"] == "Default CSV")
    with pytest.raises(ValueError):
        exports.delete_layout(builtin["id"])

    # set default + the new default cannot be deleted either
    exports.set_default(layout_id)
    assert next(l for l in exports.list_layouts("csv") if l["id"] == layout_id)["is_default"] == 1
    with pytest.raises(ValueError):
        exports.delete_layout(layout_id)


# ---------------------------------------------------------------------------
# Formats
# ---------------------------------------------------------------------------
def _subs(tmp_path):
    from app import storage

    storer = storage.LocalStorage("sounds")
    storer.save("airhorn.mp3", b"audio-bytes")
    return [{
        "id": 1, "name": "airhorn", "original_name": "a.mp3", "submitter": "fan",
        "description": "d", "visibility": "public", "status": "approved",
        "error": "", "review_note": None, "file_key": "airhorn.mp3",
        "file_url": "/files/airhorn.mp3", "duration_seconds": 4.0,
        "loudness_lufs": -16.2, "created_at": "2026-01-01T00:00:00+00:00",
        "reviewed_at": "2026-01-01T01:00:00+00:00", "reviewed_by": "admin",
    }]


def test_csv_export_layout(data_dir):
    from app import exports

    subs = _subs(data_dir)
    layout = [("name", "Sound"), ("submitter", "User"), ("file_path", "Path"), ("duration_seconds", "Len")]
    data, filename = exports.export(subs, layout, "csv")
    assert filename == "submissions.csv"
    rows = list(csv.DictReader(io.StringIO(data.decode("utf-8-sig"))))
    assert list(rows[0].keys()) == ["Sound", "User", "Path", "Len"]
    assert rows[0]["Sound"] == "airhorn"
    assert rows[0]["Path"] == "/files/airhorn.mp3"  # non-zip: file_path = playable URL
    assert rows[0]["Len"] == "4.0"


def test_tsv_export(data_dir):
    from app import exports

    subs = _subs(data_dir)
    data, _ = exports.export(subs, exports.DEFAULT_LAYOUTS["tsv"], "tsv")
    text = data.decode("utf-8-sig")
    assert "\t" in text
    header = text.splitlines()[0].split("\t")
    assert "Sound Name" in header


def test_json_export(data_dir):
    from app import exports

    subs = _subs(data_dir)
    data, _ = exports.export(subs, exports.DEFAULT_LAYOUTS["json"], "json")
    rows = json.loads(data.decode("utf-8"))
    assert isinstance(rows, list) and len(rows) == 1
    row = rows[0]
    assert row["Sound Name"] == "airhorn"
    assert row["ID"] == 1                      # native int
    assert row["Length (s)"] == 4.0           # native float


def test_xlsx_export(data_dir):
    from app import exports
    import openpyxl

    subs = _subs(data_dir)
    data, _ = exports.export(subs, exports.DEFAULT_LAYOUTS["xlsx"], "xlsx")
    wb = openpyxl.load_workbook(io.BytesIO(data))
    ws = wb.active
    header = [c.value for c in ws[1]]
    assert "Sound Name" in header
    assert ws.cell(row=2, column=header.index("Sound Name") + 1).value == "airhorn"


def test_filters(data_dir):
    from app import exports

    subs = _subs(data_dir) + [
        {**_subs(data_dir)[0], "name": "secret", "visibility": "private", "status": "pending"},
    ]
    assert len(exports.filter_submissions(subs)) == 2
    assert len(exports.filter_submissions(subs, status="approved")) == 1
    assert len(exports.filter_submissions(subs, visibility="private")) == 1
    assert len(exports.filter_submissions(subs, query="sec")) == 1
    assert exports.filter_submissions(subs, query="nope") == []


def test_filter_submissions_multiple_statuses(data_dir):
    from app import exports

    base = _subs(data_dir)[0]
    subs = [
        base,
        {**base, "name": "waiting", "status": "pending"},
        {**base, "name": "held", "status": "backup"},
        {**base, "name": "broken", "status": "error"},
    ]
    names = lambda rows: [r["name"] for r in rows]
    assert names(exports.filter_submissions(subs, status=["approved", "backup"])) == ["airhorn", "held"]
    assert names(exports.filter_submissions(subs, status="pending,error")) == ["waiting", "broken"]
    assert len(exports.filter_submissions(subs, status=[])) == 4  # empty = all


# ---------------------------------------------------------------------------
# ZIP bundles
# ---------------------------------------------------------------------------
def test_zip_bundle_structure(data_dir):
    from app import exports, storage

    subs = _subs(data_dir)
    layout = [("name", "Sound"), ("submitter", "User"), ("file_path", "Path")]
    zip_bytes, error = exports.build_zip(
        subs, layout, "csv",
        extract_dir="sounds", audio_subdir="audio",
        db_basename="submissions",
        storage_settings={"storage_backend": "local", "storage_local_path": "sounds"},
    )
    assert error == ""
    with zipfile.ZipFile(io.BytesIO(zip_bytes)) as zf:
        names = set(zf.namelist())
        # DB file extracts into the configured directory
        assert "sounds/submissions.csv" in names
        # sound file extracts into the configured directory + audio subdir
        assert "sounds/audio/airhorn.mp3" in names
        # DB's File Path column lines up with the ZIP's internal layout
        db_text = zf.read("sounds/submissions.csv").decode("utf-8-sig")
        row = next(csv.DictReader(io.StringIO(db_text)))
        assert row["Path"] == "audio/airhorn.mp3"
        assert zf.read("sounds/audio/airhorn.mp3") == b"audio-bytes"


def test_zip_skips_submissions_without_files(data_dir):
    from app import exports

    broken = {**_subs(data_dir)[0], "name": "broken", "file_key": None, "file_url": None,
              "status": "error", "error": "decode failed"}
    subs = _subs(data_dir) + [broken]
    zip_bytes, error = exports.build_zip(
        subs, [("name", "Sound"), ("file_path", "Path")], "csv",
        extract_dir="sounds", audio_subdir="audio", db_basename="submissions",
        storage_settings={"storage_backend": "local", "storage_local_path": "sounds"},
    )
    assert error == ""
    with zipfile.ZipFile(io.BytesIO(zip_bytes)) as zf:
        names = set(zf.namelist())
        assert "sounds/submissions.csv" in names
        assert "sounds/audio/airhorn.mp3" in names
        assert not any(n.endswith("broken.mp3") for n in names)
        db_text = zf.read("sounds/submissions.csv").decode("utf-8-sig")
        rows = list(csv.DictReader(io.StringIO(db_text)))
        broken = next(r for r in rows if r["Sound"] == "broken")
        assert broken["Path"] == ""


# ---------------------------------------------------------------------------
# Endpoints
# ---------------------------------------------------------------------------
def _csrf(html: str) -> str:
    m = re.search(r'name="csrf" value="([^"]+)"', html)
    assert m
    return m.group(1)


def test_export_endpoints(data_dir):
    from fastapi.testclient import TestClient

    from app.main import app

    with TestClient(app, follow_redirects=False) as client:
        # unauthenticated access is redirected
        assert client.get("/admin/exports").status_code == 303

        # submit + approve a real sound
        page = client.get("/submit")
        resp = client.post("/submit", data={"csrf": _csrf(page.text), "name": "export-me",
                                            "submitter": "fan", "visibility": "public"},
                           files={"file": ("e.mp3", tone_bytes(seconds=3), "audio/mpeg")})
        assert resp.status_code == 200 and "processing" in resp.text
        wait_for_status("export-me")
        login_page = client.get("/admin/login")
        client.post("/admin/login", data={"csrf": _csrf(login_page.text),
                                          "username": "admin", "password": "Str0ng!Passw0rd"})
        dashboard = client.get("/admin")
        csrf = _csrf(dashboard.text)
        sid = 1
        client.post("/admin/review", data={"csrf": csrf, "submission_id": sid, "action": "approve"})

        # exports page loads
        page = client.get("/admin/exports")
        assert page.status_code == 200
        assert "Export database" in page.text and "ZIP bundle" in page.text
        # Status filters are checkbox groups (DB export + ZIP bundle).
        assert page.text.count('name="status_form"') == 2
        assert 'type="checkbox" name="status"' in page.text
        csrf = _csrf(page.text)

        # CSV export download
        resp = client.post("/admin/exports/generate",
                           data={"csrf": csrf, "format": "csv", "status": "approved",
                                 "db_basename": "submissions"})
        assert resp.status_code == 200
        assert resp.headers["content-type"].startswith("text/csv")
        assert "export-me" in resp.text

        # JSON export download
        resp = client.post("/admin/exports/generate",
                           data={"csrf": csrf, "format": "json", "status": "approved"})
        assert resp.status_code == 200
        assert json.loads(resp.content)[0]["Sound Name"] == "export-me"

        # ZIP download
        resp = client.post("/admin/exports/zip",
                           data={"csrf": csrf, "format": "csv", "status": "approved",
                                 "extract_dir": "sounds", "audio_subdir": "audio",
                                 "db_basename": "submissions"})
        assert resp.status_code == 200
        assert resp.headers["content-type"] == "application/zip"
        with zipfile.ZipFile(io.BytesIO(resp.content)) as zf:
            names = set(zf.namelist())
            assert "sounds/submissions.csv" in names
            assert "sounds/audio/export-me.mp3" in names

        # layout save + set default
        resp = client.post("/admin/exports/layouts", data={
            "csrf": csrf, "layout_name": "Custom Layout", "layout_format": "csv",
            "f_field": ["name", "submitter"], "f_header": ["Sound", "User"],
        })
        assert resp.status_code == 303
        page = client.get("/admin/exports")
        csrf = _csrf(page.text)
        assert "Custom Layout" in page.text
        m = re.search(r'data-layout-id="(\d+)" data-name="Custom Layout"', page.text)
        layout_id = m.group(1)
        resp = client.post("/admin/exports/layouts/default",
                           data={"csrf": csrf, "layout_id": layout_id})
        assert resp.status_code == 303
        resp = client.post("/admin/exports/layouts/delete",
                           data={"csrf": csrf, "layout_id": layout_id})
        assert resp.status_code == 303

        # generated files list + download
        page = client.get("/admin/exports")
        assert "submissions.zip" in page.text
        m = re.search(r'/admin/exports/download/([^"]+)', page.text)
        assert m
        resp = client.get(f"/admin/exports/download/{m.group(1)}")
        assert resp.status_code == 200
        assert resp.headers["content-disposition"].startswith("attachment")
