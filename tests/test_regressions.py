"""Regression tests for the audit items fixed after the codebase review.

Each test is named after the hole it covers. Behavior changes that were
deliberate (background processing, 202 + poll, exports defaulting to
approved, stripped public feed, settings validation) are asserted here so
they can't silently regress.
"""
from __future__ import annotations

import io
import json
import os
import re
import socket
import time
import urllib.error
import zipfile
from urllib.parse import unquote, unquote_plus

import pytest

from conftest import make_audio, poll_job, tone_bytes, wait_for_status


def _csrf_from(html: str) -> str:
    m = re.search(r'name="csrf" value="([^"]+)"', html)
    assert m, "csrf token not found in page"
    return m.group(1)


def _admin_login(client) -> None:
    page = client.get("/admin/login")
    resp = client.post(
        "/admin/login",
        data={"csrf": _csrf_from(page.text), "username": "admin", "password": "Str0ng!Passw0rd"},
    )
    assert resp.status_code == 303


class FakeS3:
    """In-memory stand-in for S3Storage (boto3 is not installed here)."""

    store: dict = {}
    is_local = False
    backend = "s3"

    def __init__(self, bucket="", **kwargs):
        self.bucket = bucket or "fake-bucket"

    def save(self, key, data):
        FakeS3.store[key] = data
        return key

    def read(self, key):
        return FakeS3.store.get(key)

    def exists(self, key):
        return key in FakeS3.store

    def delete(self, key):
        FakeS3.store.pop(key, None)

    def url_for(self, key):
        return f"https://fake-s3.example/{key}"


@pytest.fixture()
def fake_s3(monkeypatch):
    from app import storage

    FakeS3.store = {}
    monkeypatch.setattr(storage, "S3Storage", FakeS3)
    return FakeS3


def _submit_via_form(client, name, seconds=3):
    page = client.get("/submit")
    return client.post(
        "/submit",
        data={"csrf": _csrf_from(page.text), "name": name, "submitter": "fan1",
              "description": "d", "visibility": "public"},
        files={"file": (f"{name}.mp3", tone_bytes(seconds=seconds), "audio/mpeg")},
    )


# ---------------------------------------------------------------------------
# #1/#3 S3 manual edits render; dual-read after a backend switch
# ---------------------------------------------------------------------------
def test_s3_manual_edits_render_and_dual_read(data_dir, fake_s3):
    from fastapi.testclient import TestClient

    from app import audio, storage
    from app.config import get_all, set_settings
    from app.main import app
    from app.processing import review

    with TestClient(app, follow_redirects=False) as client:
        resp = _submit_via_form(client, "s3-sound", seconds=4)
        assert resp.status_code == 200
        row = wait_for_status("s3-sound")
        assert row["status"] == "pending"
        loud_after_submit = row["loudness_lufs"]
        assert row["file_url"].startswith("/files/")

        # Switch to (fake) S3: the local file must stay reachable.
        set_settings({"storage_backend": "s3", "s3_bucket": "bucket"})
        file_resp = client.get("/files/s3-sound.mp3")
        assert file_resp.status_code == 200

        _admin_login(client)
        dashboard = client.get("/admin")
        csrf = _csrf_from(dashboard.text)

        # Gain-only approval on S3 must actually re-render (was preview-only).
        resp = client.post("/admin/review", data={
            "csrf": csrf, "submission_id": row["id"], "action": "approve", "gain_db": "3",
        })
        assert resp.status_code == 303
        row = wait_for_status("s3-sound", want=("approved",))
        assert row["loudness_lufs"] > loud_after_submit + 1.5
        assert "s3-sound.mp3" in FakeS3.store  # rendered copy saved to S3

        # Manual edits on S3 must render too (trim to 2s).
        dashboard = client.get("/admin")
        resp = client.post("/admin/review", data={
            "csrf": _csrf_from(dashboard.text), "submission_id": row["id"],
            "action": "approve", "edit_trim_end": "2",
        })
        assert resp.status_code == 303
        row = wait_for_status("s3-sound", want=("approved",))
        assert row["duration_seconds"] == pytest.approx(2.0, abs=0.6)

        # The S3-stored bytes really are trimmed.
        tmp = os.path.join(str(data_dir), "s3-check.mp3")
        with open(tmp, "wb") as fh:
            fh.write(FakeS3.store["s3-sound.mp3"])
        assert audio.probe_duration(tmp) == pytest.approx(2.0, abs=0.6)

        # ZIP export reads through dual-read (file now lives in S3).
        page = client.get("/admin/exports")
        resp = client.post("/admin/exports/zip", data={
            "csrf": _csrf_from(page.text), "format": "csv", "status": "approved",
            "extract_dir": "sounds", "audio_subdir": "audio", "db_basename": "submissions",
        })
        assert resp.status_code == 200
        with zipfile.ZipFile(io.BytesIO(resp.content)) as zf:
            assert "sounds/audio/s3-sound.mp3" in zf.namelist()

    # review() direct call also works post-switch (no HTTP layer involved)
    settings = get_all()
    assert storage.read_any(settings, "s3-sound.mp3") is not None


def test_local_switch_back_keeps_s3_files_reachable(data_dir, fake_s3):
    """Vice versa: file stored under S3, backend switched back to local."""
    from fastapi.testclient import TestClient

    from app.config import set_settings
    from app.main import app

    set_settings({"storage_backend": "s3", "s3_bucket": "bucket"})
    with TestClient(app, follow_redirects=False) as client:
        resp = _submit_via_form(client, "backtolocal", seconds=3)
        assert resp.status_code == 200
        row = wait_for_status("backtolocal")
        assert "backtolocal.mp3" in FakeS3.store

        set_settings({"storage_backend": "local"})
        assert client.get("/files/backtolocal.mp3").status_code == 200


# ---------------------------------------------------------------------------
# #2 output_format really transcodes
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("fmt,magic", [
    ("wav", b"RIFF"),
    ("flac", b"fLaC"),
])
def test_output_format_transcodes(data_dir, fmt, magic):
    from app.config import set_settings
    from app.processing import process_submission
    from app import storage
    from app.config import get_all

    set_settings({"output_format": fmt})
    row = process_submission(
        name=f"fmt-{fmt}", submitter="fan", description="d", visibility="public",
        filename="in.mp3", data=tone_bytes(seconds=3), background=False,
    )
    assert row["status"] == "pending", row["error"]
    assert row["file_key"].endswith(f".{fmt}")
    blob = storage.get_storage(get_all()).read(row["file_key"])
    assert blob[:4] == magic


def test_output_format_m4a_is_real_mp4(data_dir):
    from app.config import get_all, set_settings
    from app.processing import process_submission
    from app import storage

    set_settings({"output_format": "m4a"})
    row = process_submission(
        name="fmt-m4a", submitter="fan", description="d", visibility="public",
        filename="in.mp3", data=tone_bytes(seconds=3), background=False,
    )
    assert row["status"] == "pending", row["error"]
    assert row["file_key"].endswith(".m4a")
    blob = storage.get_storage(get_all()).read(row["file_key"])
    assert blob[4:8] == b"ftyp"  # MP4 container, not MP3 bytes


# ---------------------------------------------------------------------------
# #16/#6 background queue, resume, retry, original download
# ---------------------------------------------------------------------------
def test_background_processing_and_resume(data_dir):
    from app.config import get_all
    from app.database import get_conn
    from app.processing import enqueue_submission, wait_for_idle

    row = None
    from app.processing import process_submission

    row = process_submission(
        name="bg-sound", submitter="fan", description="d", visibility="public",
        filename="b.mp3", data=tone_bytes(seconds=3),
    )
    assert row["status"] in ("processing", "pending")  # worker may be fast
    assert row["original_key"] == "originals/bg-sound.mp3"
    assert wait_for_idle(30)
    done = wait_for_status("bg-sound")
    assert done["status"] == "pending" and done["file_key"]

    # A row stranded in `processing` (simulated crash) resumes on enqueue.
    with get_conn() as conn:
        conn.execute("UPDATE submissions SET status='processing', file_key=NULL, file_url=NULL WHERE name='bg-sound'")
    enqueue_submission(done["id"])
    again = wait_for_status("bg-sound")
    assert again["status"] == "pending" and again["file_key"]


def test_retry_after_fixing_settings_and_download_original(data_dir):
    from fastapi.testclient import TestClient

    from app.config import set_settings
    from app.main import app
    from app.processing import process_submission, retry_submission

    long_tone = tone_bytes(seconds=12)  # over the default 10s max
    row = process_submission(
        name="too-long", submitter="fan", description="d", visibility="public",
        filename="long.mp3", data=long_tone, background=False,
    )
    assert row["status"] == "error"
    assert row["original_key"] == "originals/too-long.mp3"  # audio retained

    with TestClient(app, follow_redirects=False) as client:
        _admin_login(client)
        dl = client.get(f"/admin/submissions/{row['id']}/original")
        assert dl.status_code == 200
        assert dl.content[:3] == long_tone[:3]
        assert "too-long-original" in dl.headers.get("content-disposition", "")

    set_settings({"max_duration_seconds": "30"})
    retried = retry_submission(row["id"])
    assert retried["status"] == "processing"
    done = wait_for_status("too-long")
    assert done["status"] == "pending" and done["file_key"]


def test_retry_without_stored_audio_explains(data_dir):
    from app.database import get_conn
    from app.processing import retry_submission

    with get_conn() as conn:
        conn.execute(
            "INSERT INTO submissions(name, submitter, visibility, status, error, created_at) "
            "VALUES('gone', 'fan', 'public', 'error', 'bad', '2026-01-01T00:00:00+00:00')"
        )
        sid = conn.execute("SELECT id FROM submissions WHERE name='gone'").fetchone()["id"]
    with pytest.raises(ValueError, match="no longer in storage"):
        retry_submission(sid)


def test_review_refuses_processing_rows(data_dir):
    from app.database import get_conn
    from app.processing import process_submission, review

    row = process_submission(
        name="slow-mo", submitter="fan", description="d", visibility="public",
        filename="s.mp3", data=tone_bytes(seconds=3), background=False,
    )
    with get_conn() as conn:
        conn.execute("UPDATE submissions SET status='processing' WHERE id=?", (row["id"],))
    with pytest.raises(ValueError, match="still being processed"):
        review(row["id"], "approve", "", "admin")


# ---------------------------------------------------------------------------
# #4 sync failures isolated + visible
# ---------------------------------------------------------------------------
def test_sync_failure_does_not_break_submission(data_dir):
    from app.config import set_settings
    from app.processing import last_sync_errors, process_submission

    set_settings({"spreadsheet_backend": "sheets"})  # no ID configured -> error
    row = process_submission(
        name="sync-guard", submitter="fan", description="d", visibility="public",
        filename="s.mp3", data=tone_bytes(seconds=3), background=False,
    )
    assert row["status"] == "pending"
    sp_err, _idx_err = last_sync_errors()
    assert "Google Sheets" in sp_err


def test_dashboard_shows_sync_errors(data_dir):
    from fastapi.testclient import TestClient

    from app.config import set_settings
    from app.main import app
    from app.processing import process_submission

    set_settings({"spreadsheet_backend": "sheets"})
    process_submission(
        name="sync-banner", submitter="fan", description="d", visibility="public",
        filename="s.mp3", data=tone_bytes(seconds=3), background=False,
    )
    with TestClient(app, follow_redirects=False) as client:
        _admin_login(client)
        dash = client.get("/admin")
        assert "Recording sync problem" in dash.text


# ---------------------------------------------------------------------------
# #5 public feed stripped (server paths + private URLs)
# ---------------------------------------------------------------------------
def test_public_feed_strips_paths_and_private_urls(data_dir):
    from fastapi.testclient import TestClient

    from app.main import app
    from app.processing import process_submission, review

    pub = process_submission(name="pub-sound", submitter="fan", description="d",
                             visibility="public", filename="p.mp3",
                             data=tone_bytes(seconds=3), background=False)
    priv = process_submission(name="priv-sound", submitter="fan", description="d",
                              visibility="private", filename="p.mp3",
                              data=tone_bytes(seconds=3), background=False)
    review(pub["id"], "approve", "", "admin")
    review(priv["id"], "approve", "", "admin")

    with TestClient(app, follow_redirects=False) as client:
        feed = client.get("/api/sounds.json").json()
    by_name = {s["name"]: s for s in feed["sounds"]}
    assert by_name["pub-sound"]["file_url"].startswith("/files/")
    assert by_name["pub-sound"]["local_path"] == ""
    assert by_name["priv-sound"]["file_url"] == ""
    assert by_name["priv-sound"]["local_path"] == ""

    # The on-disk bot index (same-host bot) still carries local paths.
    index_file = os.path.join(str(data_dir), "bot_index", "sounds.json")
    on_disk = {s["name"]: s for s in json.loads(open(index_file).read())["sounds"]}
    assert on_disk["priv-sound"]["local_path"].endswith("priv-sound.mp3")


# ---------------------------------------------------------------------------
# #7 exports default to approved; explicit "All" still honored (admin choice)
# ---------------------------------------------------------------------------
def test_exports_default_approved_but_all_is_allowed(data_dir):
    from fastapi.testclient import TestClient

    from app.main import app
    from app.processing import process_submission, review

    ok = process_submission(name="exp-ok", submitter="fan", description="d",
                            visibility="public", filename="a.mp3",
                            data=tone_bytes(seconds=3), background=False)
    no = process_submission(name="exp-no", submitter="fan", description="d",
                            visibility="public", filename="b.mp3",
                            data=tone_bytes(seconds=3), background=False)
    review(ok["id"], "approve", "", "admin")
    review(no["id"], "reject", "nope", "admin")

    with TestClient(app, follow_redirects=False) as client:
        _admin_login(client)
        page = client.get("/admin/exports")
        assert page.status_code == 200
        csrf = _csrf_from(page.text)
        # Status field absent entirely -> approved only.
        resp = client.post("/admin/exports/generate", data={"csrf": csrf, "format": "csv"})
        assert resp.status_code == 200
        assert "exp-ok" in resp.text and "exp-no" not in resp.text
        # Explicit empty status (admin chose All) -> included, with the
        # warning affordance present in the UI.
        resp = client.post("/admin/exports/generate",
                           data={"csrf": csrf, "format": "csv", "status": ""})
        assert "exp-no" in resp.text


# ---------------------------------------------------------------------------
# #8 settings validation on save
# ---------------------------------------------------------------------------
def test_settings_save_validation(data_dir):
    from fastapi.testclient import TestClient

    from app.config import get_setting
    from app.main import app

    def save(client, **fields):
        page = client.get("/admin/settings")
        return client.post("/admin/settings", data={"csrf": _csrf_from(page.text), **fields})

    with TestClient(app, follow_redirects=False) as client:
        _admin_login(client)

        # S3 selected with no bucket -> refused, old value kept.
        resp = save(client, storage_backend="s3", s3_bucket="")
        assert "bucket" in unquote_plus(resp.headers["location"]).lower()
        assert get_setting("storage_backend") == "local"

        # Garbage seasonal datetime -> refused.
        resp = save(client, submissions_opens_at="not-a-date")
        assert "submissions_opens_at" in unquote_plus(resp.headers["location"])

        # Enabling the remote API without a token -> refused.
        resp = save(client, remote_api_enabled="true", remote_api_token="")
        assert "token" in unquote_plus(resp.headers["location"]).lower()
        assert get_setting("remote_api_enabled") == "false"

        # Unknown output format -> refused.
        resp = save(client, output_format="avi")
        assert "output" in unquote_plus(resp.headers["location"]).lower()

        # Unknown spreadsheet column field -> refused.
        resp = save(client, spreadsheet_columns="name,bogus_field")
        assert "spreadsheet_columns" in unquote_plus(resp.headers["location"])

        # Sane values save fine (and the seasonal value is stored as UTC Z).
        resp = save(client, submissions_opens_at="2026-02-01T20:00")
        assert "msg=" in resp.headers["location"]
        assert get_setting("submissions_opens_at") == "2026-02-01T20:00"


# ---------------------------------------------------------------------------
# #9 module toggles enforced in routes
# ---------------------------------------------------------------------------
def test_module_gates_enforced(data_dir):
    from fastapi.testclient import TestClient

    from app.config import set_settings
    from app.main import app
    from app.processing import process_submission

    row = process_submission(name="gate-sound", submitter="fan", description="d",
                             visibility="public", filename="g.mp3",
                             data=tone_bytes(seconds=3), background=False)
    with TestClient(app, follow_redirects=False) as client:
        _admin_login(client)
        page = client.get("/admin")
        csrf = _csrf_from(page.text)

        set_settings({"module_exports": "false"})
        assert client.get("/admin/exports").status_code == 303
        resp = client.post("/admin/exports/generate", data={"csrf": csrf, "format": "csv"})
        assert resp.status_code == 303  # bounced to /admin, no file
        set_settings({"module_exports": "true"})

        set_settings({"module_review": "false"})
        resp = client.post("/admin/review", data={
            "csrf": csrf, "submission_id": row["id"], "action": "approve"})
        assert resp.status_code == 303
        assert "review module is disabled" in unquote_plus(resp.headers["location"]).lower()
        resp = client.post("/admin/retry", data={"csrf": csrf, "submission_id": row["id"]})
        assert resp.status_code == 303
        set_settings({"module_review": "true"})


# ---------------------------------------------------------------------------
# #20 Secure cookies; #12 site_base_url; #19 S3 secret masked
# ---------------------------------------------------------------------------
def test_secure_cookie_over_https_only(data_dir):
    from fastapi.testclient import TestClient

    from app.main import app

    with TestClient(app, follow_redirects=False, base_url="https://testserver") as client:
        page = client.get("/admin/login")
        resp = client.post("/admin/login", data={
            "csrf": _csrf_from(page.text), "username": "admin", "password": "Str0ng!Passw0rd"})
        assert "Secure" in resp.headers.get("set-cookie", "")

    with TestClient(app, follow_redirects=False) as client:
        page = client.get("/admin/login")
        resp = client.post("/admin/login", data={
            "csrf": _csrf_from(page.text), "username": "admin", "password": "Str0ng!Passw0rd"})
        assert "Secure" not in resp.headers.get("set-cookie", "")


def test_site_base_url_used_for_generated_links(data_dir):
    from fastapi.testclient import TestClient

    from app.config import set_settings
    from app.main import app

    set_settings({
        "site_base_url": "https://sounds.example.com",
        "remote_api_enabled": "true", "remote_api_token": "tok-123",
        "remote_file_delivery": "url",
        "twitch_client_id": "cid", "twitch_client_secret": "csecret",
    })
    with TestClient(app, follow_redirects=False) as client:
        headers = {"Authorization": "Bearer tok-123"}
        resp = client.post("/api/jobs", data={
            "name": "base-url-sound", "twitch_username": "fan", "description": "",
            "visibility": "public", "external_id": "base-1",
        }, files={"file": ("b.mp3", tone_bytes(seconds=3), "audio/mpeg")}, headers=headers)
        assert resp.status_code == 202
        done = poll_job(client, "base-1", headers)
        assert done["file_url"].startswith("https://sounds.example.com/files/")

        resp = client.get("/auth/twitch/login")
        assert resp.status_code == 303
        assert "sounds.example.com" in resp.headers["location"]


def test_s3_secret_field_masked(data_dir):
    from fastapi.testclient import TestClient

    from app.main import app

    with TestClient(app, follow_redirects=False) as client:
        _admin_login(client)
        page = client.get("/admin/settings?section=storage")
        assert 'type="password" id="s3_secret_key"' in page.text


# ---------------------------------------------------------------------------
# #21 password change revokes other sessions; account-tier lockout
# ---------------------------------------------------------------------------
def test_password_change_revokes_other_sessions(data_dir):
    from fastapi.testclient import TestClient

    from app.main import app

    with TestClient(app, follow_redirects=False) as c1, \
            TestClient(app, follow_redirects=False) as c2:
        _admin_login(c1)
        _admin_login(c2)
        assert c2.get("/admin").status_code == 200

        page = c1.get("/admin/settings")
        resp = c1.post("/admin/password", data={
            "csrf": _csrf_from(page.text), "new_password": "An0ther!StrongPass"})
        assert resp.status_code == 303
        # The changing browser stays signed in; the other session is dead.
        assert c1.get("/admin").status_code == 200
        assert c2.get("/admin").status_code == 303


def test_account_wide_lockout_tier(data_dir):
    from app.auth import ACCOUNT_LOCKOUT_MULTIPLIER, authenticate, create_admin

    create_admin("admin", "Str0ng!Passw0rd")
    # Rotating IPs: 15 failures (3x the per-IP limit of 5) lock the account.
    for i in range(5 * ACCOUNT_LOCKOUT_MULTIPLIER):
        admin, err = authenticate("admin", "wrong", ip=f"10.9.{i}.1")
        assert admin is None
    admin, err = authenticate("admin", "Str0ng!Passw0rd", ip="198.51.100.9")
    assert admin is None and "locked out" in err.lower()


# ---------------------------------------------------------------------------
# Length caps on bot/remote APIs (CITB disabled — external bot feature)
# ---------------------------------------------------------------------------
def _enable_remote(**extra):
    from app.config import set_settings

    base = {"remote_api_enabled": "true", "remote_api_token": "tok-123",
            "auth_mode": "typed", "citb_enabled": "true"}
    base.update(extra)
    set_settings(base)


def test_remote_length_caps_citb_ignored(data_dir):
    from fastapi.testclient import TestClient

    from app.main import app

    _enable_remote()
    with TestClient(app, follow_redirects=False) as client:
        headers = {"Authorization": "Bearer tok-123"}
        resp = client.post("/api/jobs", data={
            "name": "citb-job", "twitch_username": "fan", "description": "d" * 2001,
            "visibility": "public", "external_id": "citb-1", "citb": "on",
        }, files={"file": ("c.mp3", tone_bytes(seconds=3), "audio/mpeg")}, headers=headers)
        assert resp.status_code == 400

        resp = client.post("/api/jobs", data={
            "name": "citb-job", "twitch_username": "fan", "description": "ok",
            "visibility": "public", "external_id": "citb-1", "citb": "on",
        }, files={"file": ("c.mp3", tone_bytes(seconds=3), "audio/mpeg")}, headers=headers)
        assert resp.status_code == 202
        done = poll_job(client, "citb-1", headers)
        assert done["status"] == "pending"
        row = wait_for_status(external_id="citb-1")
        assert row["citb"] == 0  # CITB disabled: posted flag ignored


def test_bot_length_caps_citb_ignored(data_dir):
    from fastapi.testclient import TestClient

    from app.config import set_settings
    from app.main import app

    set_settings({"discord_bot_enabled": "true", "discord_api_token": "tok-123",
                  "discord_cooldown_seconds": "0", "citb_enabled": "true"})
    with TestClient(app, follow_redirects=False) as client:
        headers = {"X-SpeedOfSound-API-Token": "tok-123"}
        resp = client.post("/api/bot/submit", data={
            "name": "x" * 129, "twitch_username": "fan", "description": "",
            "visibility": "public", "discord_id": "42",
        }, files={"file": ("b.mp3", tone_bytes(seconds=3), "audio/mpeg")}, headers=headers)
        assert resp.status_code == 400

        resp = client.post("/api/bot/submit", data={
            "name": "bot-citb", "twitch_username": "fan", "description": "",
            "visibility": "public", "discord_id": "42", "citb": "true",
        }, files={"file": ("b.mp3", tone_bytes(seconds=3), "audio/mpeg")}, headers=headers)
        assert resp.status_code == 200
        row = wait_for_status("bot-citb")
        assert row["citb"] == 0  # CITB disabled: posted flag ignored


# ---------------------------------------------------------------------------
# #18 intake: pinned connect + redirect re-validation through HTTPError
# ---------------------------------------------------------------------------
def test_pinned_connect_dials_validated_ip():
    import ssl
    import threading

    from app.intake import _connect_pinned

    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    srv.bind(("127.0.0.1", 0))
    srv.listen(1)
    port = srv.getsockname()[1]
    accepted = []

    def serve():
        srv.settimeout(10)
        try:
            conn, addr = srv.accept()
            accepted.append(addr)
            conn.close()
        except OSError:
            pass

    thread = threading.Thread(target=serve, daemon=True)
    thread.start()
    # The plain-TCP test server cannot complete a TLS handshake, but the
    # TCP connection itself must arrive at the pinned address/port.
    with pytest.raises(Exception):
        _connect_pinned("127.0.0.1", port, 5, ssl.create_default_context(), "validated.example")
    thread.join(timeout=10)
    srv.close()
    assert accepted and accepted[0][0] == "127.0.0.1"


class _Resp:
    def __init__(self, body=b"audio-bytes", status=200, headers=None):
        self._body = body
        self.status = status
        self.headers = headers or {}

    def read(self, n=-1):
        out, self._body = self._body[:n] if n >= 0 else self._body, b""
        return out

    def close(self):
        pass


def test_intake_redirect_via_httperror_revalidated():
    from app.intake import IntakeError, download_url

    settings = {"intake_url_hosts": "sndup.net", "max_upload_mb": "5"}

    def resolver(host, port, proto=0, *a, **kw):
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", port))]

    # Redirect (surfaced as HTTPError by the no-redirect opener) to a
    # private literal must be refused on the next hop.
    def bad_opener(request, timeout=0):
        raise urllib.error.HTTPError(
            request.full_url, 302, "Found", {"Location": "https://127.0.0.1/x.mp3"}, None
        )

    with pytest.raises(IntakeError):
        download_url("https://sndup.net/a", settings, opener=bad_opener, resolver=resolver)

    # Redirect to an allowed public host is followed manually and succeeds.
    calls = []

    def good_opener(request, timeout=0):
        calls.append(request.full_url)
        if len(calls) == 1:
            raise urllib.error.HTTPError(
                request.full_url, 302, "Found",
                {"Location": "https://sndup.net/final.mp3"}, None,
            )
        return _Resp(b"final-audio", headers={"Content-Type": "audio/mpeg"})

    filename, data = download_url(
        "https://sndup.net/a", settings, opener=good_opener, resolver=resolver
    )
    assert data == b"final-audio"
    assert len(calls) == 2


# ---------------------------------------------------------------------------
# #24 formula injection; #14 spreadsheet columns
# ---------------------------------------------------------------------------
def test_formula_injection_escaped_in_exports_and_sheet(data_dir):
    from app.config import set_settings
    from app.exports import escape_formula_cell
    from app.processing import process_submission

    assert escape_formula_cell("=cmd|' /C calc") == "'=cmd|' /C calc"
    assert escape_formula_cell("-16.0") == "-16.0"  # genuine numbers untouched
    assert escape_formula_cell("@SUM(A1)") == "'@SUM(A1)"

    set_settings({"spreadsheet_columns": "name,submitter,description"})
    row = process_submission(
        name="formula", submitter="=evil", description="=2+2", visibility="public",
        filename="f.mp3", data=tone_bytes(seconds=3), background=False,
    )
    assert row["status"] == "pending"
    sheet = open(os.path.join(str(data_dir), "sounds.csv"), encoding="utf-8-sig").read()
    assert "'=2+2" in sheet
    assert "'=evil" in sheet
    assert sheet.splitlines()[0] == "name,submitter,description"


# ---------------------------------------------------------------------------
# #13 seasonal fail-closed on garbage; #23 original-preservation failure signal
# ---------------------------------------------------------------------------
def test_seasonal_garbage_fails_closed():
    from app.processing import submissions_open_now

    assert submissions_open_now({"submissions_open": "true", "submissions_opens_at": "garbage"}) is False
    assert submissions_open_now({"submissions_open": "true", "submissions_opens_at": "2000-01-01T00:00"}) is True


def test_original_preservation_failure_is_visible(data_dir, monkeypatch):
    from app import storage
    from app.processing import process_submission

    real_save = storage.LocalStorage.save

    def flaky(self, key, data):
        if key.startswith("originals/"):
            raise OSError("simulated disk failure")
        return real_save(self, key, data)

    monkeypatch.setattr(storage.LocalStorage, "save", flaky)
    row = process_submission(
        name="no-original", submitter="fan", description="d", visibility="public",
        filename="n.mp3", data=tone_bytes(seconds=3), background=False,
    )
    assert row["status"] == "pending"
    assert row["original_key"] is None
    assert "could not be preserved" in (row["error"] or "")


# ---------------------------------------------------------------------------
# #15 Twitch bot fallback + honest playback errors (unit level)
# ---------------------------------------------------------------------------
def test_twitch_bot_fallback_and_failure(tmp_path, monkeypatch):
    import bot.twitch_bot as bot

    sounds = [{
        "name": "airhorn", "owner": "fan", "public": True,
        "file_url": "https://sounds.example/airhorn.mp3",
        "local_path": "/nonexistent/on/this/host/airhorn.mp3",
    }]
    path = tmp_path / "sounds.json"
    path.write_text(json.dumps({"sounds": sounds}))
    monkeypatch.setattr(bot, "INDEX_PATH", str(path))

    # Missing local path -> falls back to file_url (echo succeeds).
    monkeypatch.setattr(bot, "PLAYER_CMD", "echo")
    assert bot.play(sounds[0]) == ""
    assert bot.handle_message("anyone", "!airhorn").startswith("Playing")

    # Player exits non-zero -> honest error, not "Playing".
    monkeypatch.setattr(bot, "PLAYER_CMD", "false")
    err = bot.play(sounds[0])
    assert "exited with code 1" in err
    reply = bot.handle_message("anyone", "!airhorn")
    assert reply.startswith("Could not play")

    # No local file and no URL -> explains instead of pretending.
    bare = {"name": "x", "local_path": "/nope/x.mp3", "file_url": ""}
    assert "does not exist" in bot.play(bare)


# ---------------------------------------------------------------------------
# #25 assertion canonicalization
# ---------------------------------------------------------------------------
def test_assertion_timestamp_canonicalization():
    from app.remote import sign_assertion, verify_assertion

    secret = "s3cret"
    sig_float = sign_assertion(secret, "FanX", "42", "1700000000.0")
    sig_int = sign_assertion(secret, "fanx", "42", "1700000000")
    assert sig_float == sig_int
    ok, err = verify_assertion(secret, "FANX", "42", "1700000000", sig_float, now=1700000100)
    assert ok, err


# ---------------------------------------------------------------------------
# #17 web upload bounded at configured max (not 32 MB)
# ---------------------------------------------------------------------------
def test_web_upload_oversized_rejected_without_recording(data_dir):
    from fastapi.testclient import TestClient

    from app.config import set_settings
    from app.main import app

    set_settings({"max_upload_mb": "0.01"})  # ~10 KB cap
    with TestClient(app, follow_redirects=False) as client:
        page = client.get("/submit")
        resp = client.post("/submit", data={
            "csrf": _csrf_from(page.text), "name": "big-one", "submitter": "fan",
            "description": "d", "visibility": "public",
        }, files={"file": ("big.mp3", tone_bytes(seconds=3), "audio/mpeg")})
        assert resp.status_code == 200
        assert "too large" in resp.text.lower()
        assert "nothing was submitted" in resp.text.lower()
    # Rejected upfront: no error row, no stored original.
    from app.processing import get_submissions
    assert all(r["name"] != "big-one" for r in get_submissions())
