"""Submit page and spreadsheet recording: sndup http→https upgrade, CITB
disabled, spreadsheet own page, settings multi-select pickers."""
import re
import socket
import urllib.error

import pytest

from conftest import tone_bytes, wait_for_status


def _csrf_from(html: str) -> str:
    m = re.search(r'name="csrf" value="([^"]+)"', html)
    assert m, "csrf token not found in page"
    return m.group(1)


def _admin_login(client) -> None:
    page = client.get("/admin/login")
    resp = client.post("/admin/login", data={
        "csrf": _csrf_from(page.text), "username": "admin",
        "password": "Str0ng!Passw0rd"})
    assert resp.status_code == 303


class _Resp:
    def __init__(self, data=b"audio-bytes", headers=None, status=200):
        self._data = data
        self.headers = headers or {}
        self.status = status

    def read(self, n=-1):
        out, self._data = self._data[:n] if n >= 0 else self._data, b""
        return out

    def close(self):
        pass


def _resolver(host, port, proto=0, *a, **kw):
    return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", port))]


# ---------------------------------------------------------------------------
# sndup http links are upgraded to https (sndup only)
# ---------------------------------------------------------------------------
def test_sndup_http_link_upgraded_to_https():
    from app.intake import download_url

    settings = {"intake_url_hosts": "sndup.net", "max_upload_mb": "5"}
    calls = []

    def opener(request, timeout=0):
        calls.append(request.full_url)
        return _Resp(b"fake-mp3", headers={"Content-Type": "audio/mpeg"})

    filename, data = download_url("http://sndup.net/hrbbm", settings,
                                  opener=opener, resolver=_resolver)
    assert data == b"fake-mp3"
    assert calls == ["https://sndup.net/hrbbm"]


def test_sndup_http_redirect_hop_also_upgraded():
    from app.intake import download_url

    settings = {"intake_url_hosts": "sndup.net", "max_upload_mb": "5"}
    calls = []

    def opener(request, timeout=0):
        calls.append(request.full_url)
        if len(calls) == 1:
            raise urllib.error.HTTPError(
                request.full_url, 302, "Found",
                {"Location": "http://sndup.net/final.mp3"}, None)
        return _Resp(b"final", headers={"Content-Type": "audio/mpeg"})

    _fn, data = download_url("http://sndup.net/a", settings,
                             opener=opener, resolver=_resolver)
    assert data == b"final"
    assert calls == ["https://sndup.net/a", "https://sndup.net/final.mp3"]


def test_non_sndup_http_still_rejected():
    from app.intake import IntakeError, download_url

    settings = {"intake_url_hosts": "example.com", "max_upload_mb": "5"}
    with pytest.raises(IntakeError, match="Only https"):
        download_url("http://example.com/x.mp3", settings,
                     opener=lambda req, timeout=0: _Resp(), resolver=_resolver)


# ---------------------------------------------------------------------------
# Submit page: no card, tooltips, FAQ button, intake choice together
# ---------------------------------------------------------------------------
def test_submit_page_structure_both_intakes(data_dir):
    from fastapi.testclient import TestClient

    from app.config import set_settings
    from app.main import app

    set_settings({"intake_upload_enabled": "true", "intake_url_enabled": "true"})
    with TestClient(app, follow_redirects=False) as client:
        page = client.get("/submit").text
    assert "What happens next" not in page
    assert 'href="/faq"' in page and "Read the FAQ" in page
    assert 'name="intake_method"' in page  # upload / paste-a-link choice
    assert "Upload a file" in page and "Paste a link" in page
    assert 'name="file"' in page and 'name="audio_url"' in page
    assert 'class="tip"' in page  # field tooltips present


def test_submit_page_url_only_mode_is_first_class(data_dir):
    from fastapi.testclient import TestClient

    from app.config import set_settings
    from app.main import app

    set_settings({"intake_upload_enabled": "false", "intake_url_enabled": "true"})
    with TestClient(app, follow_redirects=False) as client:
        page = client.get("/submit").text
    assert 'name="audio_url"' in page
    assert 'name="file"' not in page
    assert 'name="intake_method" value=' not in page  # no choice needed
    assert "Link to your sound" in page


def test_submit_intake_method_upload_wins_over_url(data_dir):
    from fastapi.testclient import TestClient

    from app.config import set_settings
    from app.main import app

    set_settings({"intake_upload_enabled": "true", "intake_url_enabled": "true"})
    with TestClient(app, follow_redirects=False) as client:
        csrf = _csrf_from(client.get("/submit").text)
        resp = client.post("/submit", data={
            "csrf": csrf, "name": "method-upload", "submitter": "fan",
            "description": "d", "visibility": "public",
            "intake_method": "upload", "audio_url": "https://sndup.net/nope"},
            files={"file": ("m.mp3", tone_bytes(seconds=2), "audio/mpeg")})
        assert resp.status_code == 200
        assert "processing" in resp.text
    row = wait_for_status("method-upload")
    assert row["source"] == "upload"


def test_submit_intake_method_url_requires_link(data_dir):
    from fastapi.testclient import TestClient

    from app.config import set_settings
    from app.database import get_conn
    from app.main import app

    set_settings({"intake_upload_enabled": "true", "intake_url_enabled": "true"})
    with TestClient(app, follow_redirects=False) as client:
        csrf = _csrf_from(client.get("/submit").text)
        resp = client.post("/submit", data={
            "csrf": csrf, "name": "method-url-empty", "submitter": "fan",
            "description": "d", "visibility": "public", "intake_method": "url"},
            files={"file": ("m.mp3", tone_bytes(seconds=2), "audio/mpeg")})
        assert "paste a link" in resp.text.lower()
    with get_conn() as conn:
        row = conn.execute(
            "SELECT * FROM submissions WHERE name = 'method-url-empty'").fetchone()
    assert row is None


# ---------------------------------------------------------------------------
# CITB disabled everywhere user-facing; FAQ absorbed the dropped card
# ---------------------------------------------------------------------------
def test_faq_no_citb_and_has_pipeline_answers(data_dir):
    from fastapi.testclient import TestClient

    from app.main import app

    with TestClient(app, follow_redirects=False) as client:
        page = client.get("/faq").text
    assert "CITB" not in page
    # Content absorbed from the removed "What happens next" card:
    assert "fully decoded" in page
    assert "airhorn" in page  # naming guidance


# ---------------------------------------------------------------------------
# Spreadsheet: own page, picker saves, module gate
# ---------------------------------------------------------------------------
def test_spreadsheet_page_save_picker_and_regenerate(data_dir):
    import os

    from fastapi.testclient import TestClient

    from app.config import get_setting
    from app.main import app

    with TestClient(app, follow_redirects=False) as client:
        _admin_login(client)
        page = client.get("/admin/spreadsheet")
        assert page.status_code == 200
        assert 'name="spreadsheet_columns_pick"' in page.text
        assert 'name="spreadsheet_backend"' in page.text
        resp = client.post("/admin/spreadsheet", data={
            "csrf": _csrf_from(page.text), "spreadsheet_columns_form": "1",
            "spreadsheet_backend": "csv", "csv_path": "sounds.csv",
            "spreadsheet_columns_pick": ["status", "name"]})
        assert resp.status_code == 303
        assert get_setting("spreadsheet_columns") == "status,name"
        csv_file = os.path.join(str(data_dir), "sounds.csv")
        with open(csv_file, encoding="utf-8-sig") as fh:
            header = fh.readline().strip()
        assert header == "status,name"  # CSV header uses field keys, in picker order
        # Regenerate endpoint works.
        page = client.get("/admin/spreadsheet")
        resp = client.post("/admin/spreadsheet/regenerate",
                           data={"csrf": _csrf_from(page.text)})
        assert resp.status_code == 303


def test_spreadsheet_custom_fields(data_dir):
    import json

    from fastapi.testclient import TestClient

    from app import spreadsheet
    from app.config import get_all, get_setting
    from app.main import app

    with TestClient(app, follow_redirects=False) as client:
        _admin_login(client)
        page = client.get("/admin/spreadsheet")
        assert "Custom fields" in page.text
        resp = client.post("/admin/spreadsheet/custom-fields", data={
            "csrf": _csrf_from(page.text), "label": "Chat command",
            "template": "!{command} by {submitter}"})
        assert resp.status_code == 303
        defs = json.loads(get_setting("spreadsheet_custom_fields"))
        assert len(defs) == 1 and defs[0]["label"] == "Chat command"
        key = defs[0]["key"]
        assert key.startswith("custom_")

        # Templates render standard fields; unknown placeholders are empty.
        settings = get_all()
        cols = spreadsheet.parse_columns(
            {**settings, "spreadsheet_columns": f"name,{key}"})
        assert cols[-1] == (key, "Chat command")
        rows = spreadsheet.build_rows(
            [{"name": "horn", "command": "airhorn", "submitter": "fan"}],
            cols, spreadsheet.parse_custom_fields(settings))
        assert rows[0][key] == "!airhorn by fan"

        # The picker accepts the custom key (validation allows it).
        page = client.get("/admin/spreadsheet")
        resp = client.post("/admin/spreadsheet", data={
            "csrf": _csrf_from(page.text), "spreadsheet_columns_form": "1",
            "spreadsheet_backend": "csv", "csv_path": "sounds.csv",
            "spreadsheet_columns_pick": ["name", key]})
        assert resp.status_code == 303
        assert get_setting("spreadsheet_columns") == f"name,{key}"

        # Deleting removes the definition and its column reference.
        page = client.get("/admin/spreadsheet")
        resp = client.post("/admin/spreadsheet/custom-fields/delete", data={
            "csrf": _csrf_from(page.text), "key": key})
        assert resp.status_code == 303
        assert json.loads(get_setting("spreadsheet_custom_fields")) == []
        assert key not in get_setting("spreadsheet_columns")


def test_spreadsheet_page_module_gate(data_dir):
    from fastapi.testclient import TestClient

    from app.config import set_settings
    from app.main import app

    set_settings({"module_spreadsheet": "false", "deployment_profile": "custom"})
    with TestClient(app, follow_redirects=False) as client:
        _admin_login(client)
        resp = client.get("/admin/spreadsheet")
        assert resp.status_code == 303
        assert "spreadsheet+module+is+disabled" in resp.headers.get("location", "")


def test_spreadsheet_moved_out_of_settings_form(data_dir):
    from fastapi.testclient import TestClient

    from app.main import app

    with TestClient(app, follow_redirects=False) as client:
        _admin_login(client)
        settings_page = client.get("/admin/settings").text
        assert 'name="spreadsheet_backend"' not in settings_page
        assert 'href="/admin/spreadsheet"' in settings_page
        dashboard = client.get("/admin").text
        assert 'href="/admin/spreadsheet"' in dashboard
        assert 'name="citb_enabled"' not in settings_page


# ---------------------------------------------------------------------------
# Settings multi-select assembly
# ---------------------------------------------------------------------------
def test_settings_extensions_picker_assembly(data_dir):
    from fastapi.testclient import TestClient

    from app.config import get_setting
    from app.main import app

    with TestClient(app, follow_redirects=False) as client:
        _admin_login(client)
        page = client.get("/admin/settings")
        resp = client.post("/admin/settings", data={
            "csrf": _csrf_from(page.text), "allowed_extensions_form": "1",
            "allowed_extensions_pick": ["mp3", "wav"],
            "allowed_extensions_other": "kaa, xyz",
        })
        assert resp.status_code == 303
        assert get_setting("allowed_extensions") == "mp3,wav,kaa,xyz"
        # Empty selection is refused, leaving the stored value untouched.
        page = client.get("/admin/settings")
        resp = client.post("/admin/settings", data={
            "csrf": _csrf_from(page.text), "allowed_extensions_form": "1",
            "allowed_extensions_other": "",
        })
        assert resp.status_code == 303
        assert "at+least+one+allowed+file+type" in resp.headers.get("location", "")
        assert get_setting("allowed_extensions") == "mp3,wav,kaa,xyz"


def test_web_submit_too_long_rejected_on_page_nothing_recorded(data_dir):
    from fastapi.testclient import TestClient

    from app.config import set_settings
    from app.main import app
    from app.processing import get_submissions

    set_settings({"max_duration_seconds": "10"})
    with TestClient(app, follow_redirects=False) as client:
        page = client.get("/submit")
        resp = client.post("/submit", data={
            "csrf": _csrf_from(page.text), "name": "too-long",
            "submitter": "fan", "description": "d", "visibility": "public",
        }, files={"file": ("long.mp3", tone_bytes(seconds=13), "audio/mpeg")})
        assert resp.status_code == 200
        body = resp.text.lower()
        assert "nothing was submitted" in body
        assert "limit is 10s" in body
    assert all(r["name"] != "too-long" for r in get_submissions())


def test_web_submit_within_limits_still_accepted(data_dir):
    from fastapi.testclient import TestClient

    from app.main import app

    with TestClient(app, follow_redirects=False) as client:
        page = client.get("/submit")
        resp = client.post("/submit", data={
            "csrf": _csrf_from(page.text), "name": "fits-fine",
            "submitter": "fan", "description": "d", "visibility": "public",
        }, files={"file": ("ok.mp3", tone_bytes(seconds=3), "audio/mpeg")})
        assert resp.status_code == 200
        assert "received" in resp.text.lower()
    row = wait_for_status("fits-fine")
    assert row["status"] == "pending"
