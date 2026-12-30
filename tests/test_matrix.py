"""Settings-matrix tests: every option that can be configured multiple
ways, exercised in combination.

Run alongside test_core/test_exports/test_pipeline_remote/test_fixes.
Where a combination is covered there, this file only adds the matrix
corners (each value of each toggle, each surface, each direction of a
switch).
"""
from __future__ import annotations

import csv
import io
import json
import os
import re
import subprocess
import sys
import time
import types
import zipfile
from urllib.parse import unquote_plus

import pytest

from conftest import ffmpeg_bin, make_audio, poll_job, tone_bytes, wait_for_status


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


def _submit_web(client, name, submitter="fan1", seconds=2, filename=None, data_bytes=None):
    page = client.get("/submit")
    return client.post(
        "/submit",
        data={"csrf": _csrf_from(page.text), "name": name, "submitter": submitter,
              "description": "d", "visibility": "public"},
        files={"file": (filename or f"{name}.mp3",
                        data_bytes if data_bytes is not None else tone_bytes(seconds=seconds),
                        "audio/mpeg")},
    )


def _ffmpeg_streams(path: str) -> str:
    proc = subprocess.run([ffmpeg_bin(), "-i", path], capture_output=True, text=True)
    return proc.stderr


def _sync_row(**kw):
    from app.processing import process_submission

    kw.setdefault("background", False)
    return process_submission(**kw)


# ===========================================================================
# A. Config resolution (no audio)
# ===========================================================================
def test_effective_modules_matrix():
    from app.config import effective_modules

    # Defaults: public form/review/exports/spreadsheet on, bot index off,
    # pasted-link intake on, direct uploads off, remote + discord off.
    from app.config import DEFAULTS

    m = effective_modules({})
    assert m["module_public_form"] and m["module_review"] and m["module_exports"]
    assert m["module_spreadsheet"] and not m["module_bot_index"]
    assert m["intake_url_enabled"] and not m["remote_api_enabled"]
    assert not m["discord_bot_enabled"] and not m["intake_upload_enabled"]
    assert DEFAULTS["intake_url_enabled"] == "true"
    assert DEFAULTS["intake_upload_enabled"] == "false"
    assert DEFAULTS["show_header_branding"] == "true"

    # The legacy bot_index_enabled no longer gates the module (single
    # switch now), in both directions.
    assert effective_modules({"module_bot_index": "true", "bot_index_enabled": "false"})["module_bot_index"] is True
    assert effective_modules({"module_bot_index": "false", "bot_index_enabled": "true"})["module_bot_index"] is False

    # Every toggle flips independently.
    all_off = {k: "false" for k in m}
    # module_spreadsheet etc. read their own keys
    assert not any(effective_modules(all_off).values())


def test_profile_preset_wins_over_toggles_in_same_save(data_dir):
    from fastapi.testclient import TestClient

    from app.config import get_setting
    from app.main import app

    with TestClient(app, follow_redirects=False) as client:
        _admin_login(client)
        page = client.get("/admin/settings")
        # Posting a profile AND a contradicting toggle: preset wins.
        resp = client.post("/admin/settings", data={
            "csrf": _csrf_from(page.text), "deployment_profile": "batch",
            "module_review": "true", "remote_api_token": "tok",
        })
        assert resp.status_code == 303
        assert get_setting("deployment_profile") == "batch"
        assert get_setting("module_review") == "false"  # batch preset
        # Posting no profile keeps individual toggles.
        page = client.get("/admin/settings")
        resp = client.post("/admin/settings", data={
            "csrf": _csrf_from(page.text), "module_review": "true",
        })
        assert get_setting("module_review") == "true"
        assert get_setting("deployment_profile") == "custom"


@pytest.mark.parametrize("updates,expect_bad", [
    ({"loudness_lufs": "-70"}, ""),
    ({"loudness_lufs": "-70.1"}, "loudness"),
    ({"loudness_lufs": "-4"}, "loudness"),
    ({"true_peak_db": "0"}, ""),
    ({"true_peak_db": "0.5"}, "true_peak"),
    ({"channels": "1"}, ""),
    ({"channels": "3"}, "channels"),
    ({"sample_rate": "8000"}, ""),
    ({"sample_rate": "7999"}, "sample_rate"),
    ({"bitrate_kbps": "8"}, ""),
    ({"bitrate_kbps": "7"}, "bitrate"),
    ({"output_format": "opus"}, ""),
    ({"output_format": "webm"}, "Output format"),
    ({"storage_backend": "s3", "s3_bucket": "b"}, ""),
    ({"storage_backend": "s3", "s3_bucket": ""}, "bucket"),
    ({"spreadsheet_backend": "sheets", "gsheet_id": "x"}, ""),
    ({"spreadsheet_backend": "sheets", "gsheet_id": ""}, "spreadsheet ID"),
    ({"remote_api_enabled": "true", "remote_api_token": ""}, "token"),
    ({"remote_api_enabled": "true", "remote_api_token": "t"}, ""),
    ({"discord_bot_enabled": "true", "discord_api_token": ""}, "token"),
    ({"auth_mode": "twitch_oauth", "twitch_client_id": "", "twitch_client_secret": "s"}, ""),
    ({"auth_mode": "twitch_oauth", "twitch_client_id": "i", "twitch_client_secret": "s"}, ""),
    ({"twitch_auth_required": "true", "twitch_client_id": "i", "twitch_client_secret": ""}, ""),
    ({"auth_mode": "trusted_assertion", "trusted_assertion_secret": ""}, "assertion"),
    ({"auth_mode": "trusted_assertion", "trusted_assertion_secret": "s"}, ""),
    ({"intake_url_enabled": "true", "intake_url_hosts": ""}, "allowed hosts"),
    ({"intake_url_enabled": "true", "intake_url_hosts": "sndup.net"}, ""),
    ({"remote_callback_url": "http://partner.example/hook"}, "callback"),
    ({"remote_callback_url": "https://partner.example/hook"}, ""),
    ({"remote_callback_url": "http://localhost:9000/hook"}, ""),
    ({"site_base_url": "sounds.example.com"}, "Site base URL"),
    ({"site_base_url": "https://sounds.example.com/"}, ""),
    ({"submissions_opens_at": "2026-01-01T20:00"}, ""),
    ({"submissions_opens_at": "2026-01-01T20:00Z"}, ""),
    ({"submissions_opens_at": "2026-01-01T20:00+05:00"}, ""),
    ({"submissions_opens_at": "yesterday"}, "submissions_opens_at"),
    ({"submissions_opens_at": "2026-06-01T00:00", "submissions_closes_at": "2026-01-01T00:00"}, "earlier"),
    ({"spreadsheet_columns": "name,status"}, ""),
    ({"spreadsheet_columns": "name,name"}, "twice"),
    ({"spreadsheet_columns": ""}, "at least one"),
    ({"max_upload_mb": "0"}, "max_upload_mb"),
    ({"session_ttl_days": "0"}, "session_ttl_days"),
    ({"login_max_attempts": "101"}, "login_max_attempts"),
])
def test_validate_settings_matrix(data_dir, updates, expect_bad):
    from app.config import get_all, validate_settings

    problem = validate_settings(updates, get_all())
    if expect_bad:
        assert expect_bad.lower() in problem.lower(), (updates, problem)
    else:
        assert problem == "", (updates, problem)


@pytest.mark.parametrize("settings,expected", [
    ({"submissions_open": "true"}, True),
    ({"submissions_open": "false"}, False),
    ({"submissions_open": "true", "submissions_opens_at": "2000-01-01T00:00"}, True),
    ({"submissions_open": "true", "submissions_opens_at": "2999-01-01T00:00"}, False),
    ({"submissions_open": "true", "submissions_closes_at": "2000-01-01T00:00"}, False),
    ({"submissions_open": "true", "submissions_closes_at": "2999-01-01T00:00"}, True),
    ({"submissions_open": "true", "submissions_opens_at": "2000-01-01T00:00Z",
      "submissions_closes_at": "2999-01-01T00:00Z"}, True),
    ({"submissions_open": "true", "submissions_opens_at": "2999-01-01T00:00+02:00"}, False),
    ({"submissions_open": "true", "submissions_opens_at": "garbage"}, False),
    ({"submissions_open": "true", "submissions_closes_at": "garbage"}, False),
    ({"submissions_open": "true", "submissions_opens_at": "2000-01-01T00:00",
      "submissions_closes_at": "garbage"}, False),
])
def test_seasonal_matrix(settings, expected):
    from app.processing import submissions_open_now

    merged = {"submissions_open": "true", "submissions_opens_at": "", "submissions_closes_at": ""}
    merged.update(settings)
    assert submissions_open_now(merged) is expected


def test_fallbacks_recorded_and_capped(data_dir):
    from app.config import get_setting, set_settings

    set_settings({"storage_local_path": "dir-a"})
    assert "sounds" in get_setting("storage_local_path_fallbacks")
    set_settings({"storage_local_path": "dir-b"})
    fbs = [v.strip() for v in get_setting("storage_local_path_fallbacks").split(",") if v.strip()]
    assert fbs[:2] == ["sounds", "dir-a"]
    # Re-setting the same value adds nothing; re-setting an old one dedupes.
    set_settings({"storage_local_path": "dir-b"})
    assert get_setting("storage_local_path_fallbacks").count("dir-b") == 0
    set_settings({"storage_local_path": "sounds"})
    fbs2 = [v.strip() for v in get_setting("storage_local_path_fallbacks").split(",") if v.strip()]
    assert fbs2.count("sounds") == 1


def test_base_url_unit():
    from starlette.requests import Request

    from app.main import _base_url

    scope = {"type": "http", "scheme": "https", "server": ("internal", 443), "headers": []}
    req = Request(scope)
    assert _base_url(req, {}) == "https://internal"
    assert _base_url(req, {"site_base_url": "https://sounds.example.com/"}) == "https://sounds.example.com"
    assert _base_url(req, {"site_base_url": "  "}) == "https://internal"


# ===========================================================================
# B. Audio spec matrix
# ===========================================================================
_FORMAT_MAGIC = {
    "mp3": None,  # ID3 or frame sync, checked separately
    "wav": b"RIFF",
    "flac": b"fLaC",
    "m4a": b"ftyp",
    "ogg": b"OggS",
    "opus": b"OggS",
    "aac": None,  # ADTS sync checked separately
}


@pytest.mark.parametrize("fmt", ["mp3", "wav", "m4a", "aac", "ogg", "opus", "flac"])
def test_output_format_matrix(data_dir, fmt):
    from app import storage
    from app.config import get_all, set_settings

    set_settings({"output_format": fmt})
    row = _sync_row(name=f"of-{fmt}", submitter="fan", description="d",
                    visibility="public", filename="in.mp3", data=tone_bytes(seconds=2))
    assert row["status"] == "pending", row["error"]
    assert row["file_key"].endswith(f".{fmt}")
    blob = storage.get_storage(get_all()).read(row["file_key"])
    assert blob
    if fmt == "mp3":
        assert blob[:3] == b"ID3" or blob[0] == 0xFF
    elif fmt == "m4a":
        assert blob[4:8] == b"ftyp"
    elif fmt == "opus":
        assert b"OpusHead" in blob[:128]
    elif fmt == "aac":
        assert blob[0] == 0xFF and (blob[1] & 0xF6) == 0xF0  # ADTS syncword
    else:
        assert blob[:4] == _FORMAT_MAGIC[fmt]


@pytest.mark.parametrize("channels,word", [("1", "mono"), ("2", "stereo")])
def test_channels_matrix(data_dir, channels, word):
    from app.config import resolve_path, set_settings

    set_settings({"channels": channels})
    row = _sync_row(name=f"ch-{channels}", submitter="fan", description="d",
                    visibility="public", filename="in.mp3", data=tone_bytes(seconds=2))
    assert row["status"] == "pending", row["error"]
    info = _ffmpeg_streams(os.path.join(resolve_path("sounds"), row["file_key"]))
    assert f", {word}" in info, info


@pytest.mark.parametrize("rate", ["22050", "48000"])
def test_sample_rate_matrix(data_dir, rate):
    from app.config import resolve_path, set_settings

    set_settings({"sample_rate": rate})
    row = _sync_row(name=f"sr-{rate}", submitter="fan", description="d",
                    visibility="public", filename="in.mp3", data=tone_bytes(seconds=2))
    assert row["status"] == "pending", row["error"]
    info = _ffmpeg_streams(os.path.join(resolve_path("sounds"), row["file_key"]))
    assert f"{rate} Hz" in info, info


@pytest.mark.parametrize("target", ["-23", "-14", "-20"])
def test_loudness_targets(data_dir, target):
    from app.config import set_settings

    set_settings({"loudness_lufs": target})
    row = _sync_row(name=f"lufs-{target}", submitter="fan", description="d",
                    visibility="public", filename="in.mp3", data=tone_bytes(seconds=3))
    assert row["status"] == "pending", row["error"]
    assert abs(row["loudness_lufs"] - float(target)) < 3


def test_bitrate_affects_size(data_dir):
    from app.config import resolve_path, set_settings

    sizes = {}
    for kbps in ("64", "320"):
        set_settings({"bitrate_kbps": kbps, "output_format": "mp3"})
        row = _sync_row(name=f"br-{kbps}", submitter="fan", description="d",
                        visibility="public", filename="in.mp3", data=tone_bytes(seconds=3))
        assert row["status"] == "pending", row["error"]
        sizes[kbps] = os.path.getsize(os.path.join(resolve_path("sounds"), row["file_key"]))
    assert sizes["320"] > sizes["64"] * 2


def test_max_duration_setting_enforced_with_original_kept(data_dir):
    from app.config import set_settings

    set_settings({"max_duration_seconds": "2"})
    row = _sync_row(name="over-max", submitter="fan", description="d",
                    visibility="public", filename="in.mp3", data=tone_bytes(seconds=5))
    assert row["status"] == "error" and "exceeds" in row["error"]
    assert row["original_key"]


# ===========================================================================
# C. Storage matrix (paths, buckets, backends, public base URL)
# ===========================================================================
class BucketFakeS3:
    """In-memory S3 fake storing per-bucket, like the real thing."""

    stores: dict = {}
    is_local = False
    backend = "s3"

    def __init__(self, bucket="", endpoint="", region="", access_key="",
                 secret_key="", public_base_url=""):
        self.bucket = bucket or "default-bucket"
        self.public_base_url = public_base_url.rstrip("/")
        BucketFakeS3.stores.setdefault(self.bucket, {})

    def save(self, key, data):
        BucketFakeS3.stores[self.bucket][key] = data
        return key

    def read(self, key):
        return BucketFakeS3.stores[self.bucket].get(key)

    def exists(self, key):
        return key in BucketFakeS3.stores[self.bucket]

    def delete(self, key):
        BucketFakeS3.stores[self.bucket].pop(key, None)

    def url_for(self, key):
        if self.public_base_url:
            return f"{self.public_base_url}/{key}"
        return f"/files/{key}"


@pytest.fixture()
def bucket_s3(monkeypatch):
    from app import storage

    BucketFakeS3.stores = {}
    monkeypatch.setattr(storage, "S3Storage", BucketFakeS3)
    return BucketFakeS3


def test_local_path_switch_dual_read(data_dir):
    """Path A -> B -> C: files stay reachable at every step (fallback chain),
    edits render from the fallback original, ZIP still bundles the file."""
    from fastapi.testclient import TestClient

    from app.config import set_settings
    from app.main import app

    set_settings({"storage_local_path": "dir-a"})
    with TestClient(app, follow_redirects=False) as client:
        resp = _submit_web(client, "path-a-sound")
        assert resp.status_code == 200
        row = wait_for_status("path-a-sound")
        assert client.get("/files/path-a-sound.mp3").status_code == 200

        set_settings({"storage_local_path": "dir-b"})
        assert client.get("/files/path-a-sound.mp3").status_code == 200

        resp = _submit_web(client, "path-b-sound")
        wait_for_status("path-b-sound")
        assert os.path.exists(os.path.join(str(data_dir), "dir-b", "path-b-sound.mp3"))

        set_settings({"storage_local_path": "dir-c"})
        assert client.get("/files/path-a-sound.mp3").status_code == 200
        assert client.get("/files/path-b-sound.mp3").status_code == 200

        # Edit render reads the original from dir-a fallback, writes to dir-c.
        _admin_login(client)
        dash = client.get("/admin")
        resp = client.post("/admin/review", data={
            "csrf": _csrf_from(dash.text), "submission_id": row["id"],
            "action": "approve", "edit_trim_end": "1",
        })
        assert resp.status_code == 303
        done = wait_for_status("path-a-sound", want=("approved",))
        assert done["duration_seconds"] == pytest.approx(1.0, abs=0.6)
        assert os.path.exists(os.path.join(str(data_dir), "dir-c", "path-a-sound.mp3"))


def test_bucket_switch_dual_read(data_dir, bucket_s3):
    from fastapi.testclient import TestClient

    from app.config import set_settings
    from app.main import app

    set_settings({"storage_backend": "s3", "s3_bucket": "bucket-one"})
    with TestClient(app, follow_redirects=False) as client:
        resp = _submit_web(client, "bucket-sound")
        assert resp.status_code == 200
        wait_for_status("bucket-sound")
        assert "bucket-sound.mp3" in BucketFakeS3.stores["bucket-one"]

        set_settings({"s3_bucket": "bucket-two"})
        assert client.get("/files/bucket-sound.mp3").status_code == 200
        # New files land in bucket-two; old ones still readable.
        resp = _submit_web(client, "bucket-two-sound")
        wait_for_status("bucket-two-sound")
        assert "bucket-two-sound.mp3" in BucketFakeS3.stores["bucket-two"]
        assert client.get("/files/bucket-sound.mp3").status_code == 200


def test_s3_public_base_url_switches_file_url(data_dir, bucket_s3):
    from app.config import get_setting, set_settings

    set_settings({"storage_backend": "s3", "s3_bucket": "b",
                  "s3_public_base_url": "https://cdn.example.com/sounds"})
    row = _sync_row(name="pub-url", submitter="fan", description="d",
                    visibility="public", filename="in.mp3", data=tone_bytes(seconds=2))
    assert row["file_url"] == "https://cdn.example.com/sounds/pub-url.mp3"

    set_settings({"s3_public_base_url": ""})
    row2 = _sync_row(name="pub-url2", submitter="fan", description="d",
                     visibility="public", filename="in.mp3", data=tone_bytes(seconds=2))
    assert row2["file_url"] == "/files/pub-url2.mp3"
    assert get_setting("storage_backend") == "s3"


def test_absolute_storage_path(data_dir, tmp_path):
    from app.config import resolve_path, set_settings

    target = str(tmp_path / "abs-sounds")
    set_settings({"storage_local_path": target})
    row = _sync_row(name="abs-path", submitter="fan", description="d",
                    visibility="public", filename="in.mp3", data=tone_bytes(seconds=2))
    assert row["status"] == "pending"
    assert os.path.exists(os.path.join(target, "abs-path.mp3"))
    assert resolve_path("sounds") != target  # sanity: absolute passes through


# ===========================================================================
# D. Intake matrix per surface
# ===========================================================================
def test_web_intake_toggle_matrix(data_dir, monkeypatch):
    from fastapi.testclient import TestClient

    import app.intake as intake_mod
    from app.config import set_settings
    from app.main import app

    def fake_download(url, settings, max_bytes=None, **kw):
        return "linked.mp3", tone_bytes(seconds=2)

    monkeypatch.setattr(intake_mod, "download_url", fake_download)

    with TestClient(app, follow_redirects=False) as client:
        # Upload only (defaults): URL submission refused politely.
        page = client.get("/submit")
        resp = client.post("/submit", data={
            "csrf": _csrf_from(page.text), "name": "url-no", "submitter": "fan",
            "description": "d", "visibility": "public",
            "audio_url": "https://sndup.net/x"}, )
        assert "not enabled" in resp.text

        # Both on: URL works.
        set_settings({"intake_url_enabled": "true"})
        page = client.get("/submit")
        resp = client.post("/submit", data={
            "csrf": _csrf_from(page.text), "name": "url-yes", "submitter": "fan",
            "description": "d", "visibility": "public",
            "audio_url": "https://sndup.net/x"})
        assert "processing" in resp.text
        wait_for_status("url-yes")

        # URL only: upload refused with guidance.
        set_settings({"intake_upload_enabled": "false"})
        page = client.get("/submit")
        resp = client.post("/submit", data={
            "csrf": _csrf_from(page.text), "name": "up-no", "submitter": "fan",
            "description": "d", "visibility": "public"},
            files={"file": ("u.mp3", tone_bytes(seconds=2), "audio/mpeg")})
        assert "paste an audio link" in resp.text


def test_remote_intake_toggle_matrix(data_dir, monkeypatch):
    from fastapi.testclient import TestClient

    import app.intake as intake_mod
    from app.config import set_settings
    from app.main import app

    monkeypatch.setattr(intake_mod, "download_url",
                        lambda url, settings, max_bytes=None, **kw: ("linked.mp3", tone_bytes(seconds=2)))
    set_settings({"remote_api_enabled": "true", "remote_api_token": "tok",
                  "intake_url_enabled": "false"})
    headers = {"Authorization": "Bearer tok"}
    with TestClient(app, follow_redirects=False) as client:
        base = {"name": "ri", "twitch_username": "fan", "description": "d",
                "visibility": "public", "external_id": "ri-1"}
        resp = client.post("/api/jobs", data={**base, "audio_url": "https://sndup.net/x"},
                           headers=headers)
        assert resp.status_code == 403  # URL intake disabled

        set_settings({"intake_url_enabled": "true", "intake_upload_enabled": "false"})
        resp = client.post("/api/jobs", data=base, headers=headers,
                           files={"file": ("f.mp3", tone_bytes(seconds=2), "audio/mpeg")})
        assert resp.status_code == 403  # upload intake disabled

        resp = client.post("/api/jobs", data={**base, "external_id": "ri-2",
                                              "audio_url": "https://sndup.net/x"},
                           headers=headers)
        assert resp.status_code == 202
        poll_job(client, "ri-2", headers)


def test_allowed_extensions_matrix(data_dir):
    from fastapi.testclient import TestClient

    from app.config import set_settings
    from app.main import app

    set_settings({"allowed_extensions": "mp3"})
    wav_bytes = make_audio("/tmp/matrix-tone.wav", seconds=2)
    with open(wav_bytes, "rb") as fh:
        wav_data = fh.read()
    with TestClient(app, follow_redirects=False) as client:
        resp = _submit_web(client, "wav-denied", filename="tone.wav", data_bytes=wav_data)
        assert "Unsupported file type" in resp.text
        resp = _submit_web(client, "mp3-allowed")
        assert "processing" in resp.text
        wait_for_status("mp3-allowed")


# ===========================================================================
# E. Identity / seasonal surfaces
# ===========================================================================
def _signed_cookie(username, secret):
    from app.twitch import cookie_value

    return cookie_value(username, secret)


@pytest.mark.parametrize("auth_mode,required,signed_in", [
    ("typed", "false", False),
    ("typed", "true", False),
    ("typed", "true", True),
    ("twitch_oauth", "false", False),
    ("twitch_oauth", "false", True),
    ("twitch_oauth", "true", True),
])
def test_web_identity_matrix(data_dir, auth_mode, required, signed_in):
    from fastapi.testclient import TestClient

    from app.config import set_settings
    from app.main import app

    secret = "test-oauth-secret"
    set_settings({"auth_mode": auth_mode, "twitch_auth_required": required,
                  "twitch_client_id": "cid", "twitch_client_secret": secret})
    gated = required == "true"  # auth_mode alone never gates; Require is the gate
    # Names are slugified (lowercased) on submission; keep the probe name
    # slug-safe so wait_for_status can find the row.
    probe = f"idm-{auth_mode}-{required}-{'signedin' if signed_in else 'anon'}"
    with TestClient(app, follow_redirects=False) as client:
        if signed_in:
            client.cookies.set("soundtst_twitch_user", _signed_cookie("ViewerOne", secret))
        if gated and not signed_in:
            # The form is hidden entirely; the page prompts for sign-in...
            page = client.get("/submit")
            assert "sign in" in page.text.lower()
            # ...and a direct POST (CSRF captured while ungated) is refused
            # server-side too, not just hidden in the UI.
            set_settings({"auth_mode": "typed", "twitch_auth_required": "false"})
            csrf = _csrf_from(client.get("/submit").text)
            set_settings({"auth_mode": auth_mode, "twitch_auth_required": required})
            resp = client.post("/submit", data={
                "csrf": csrf, "name": probe, "submitter": "typed-name",
                "description": "d", "visibility": "public"},
                files={"file": ("x.mp3", tone_bytes(seconds=2), "audio/mpeg")})
            assert "sign in with Twitch" in resp.text
            return
        resp = _submit_web(client, probe, submitter="typed-name")
        assert "processing" in resp.text
        row = wait_for_status(probe)
        if signed_in:
            # Signed-in account is authoritative (logins are lowercased).
            assert row["submitter"].lower() == "viewerone"


def test_remote_identity_modes(data_dir):
    from fastapi.testclient import TestClient

    from app.config import set_settings
    from app.main import app

    headers = {"Authorization": "Bearer tok"}
    set_settings({"remote_api_enabled": "true", "remote_api_token": "tok"})
    with TestClient(app, follow_redirects=False) as client:
        # typed mode: typed username used as-is.
        set_settings({"auth_mode": "typed"})
        resp = client.post("/api/jobs", data={
            "name": "rid-typed", "twitch_username": "TypedFan", "description": "d",
            "visibility": "public", "external_id": "rid-1"}, headers=headers,
            files={"file": ("f.mp3", tone_bytes(seconds=2), "audio/mpeg")})
        assert resp.status_code == 202
        row = wait_for_status(external_id="rid-1")
        assert row["submitter"] == "TypedFan"

        # twitch_oauth mode: remote jobs still accept the typed username
        # (documented: OAuth applies to this site's own form; partners use
        # trusted_assertion for verified identity).
        set_settings({"auth_mode": "twitch_oauth", "twitch_client_id": "cid",
                      "twitch_client_secret": "s"})
        resp = client.post("/api/jobs", data={
            "name": "rid-oauth", "twitch_username": "TypedFan", "description": "d",
            "visibility": "public", "external_id": "rid-2"}, headers=headers,
            files={"file": ("f.mp3", tone_bytes(seconds=2), "audio/mpeg")})
        assert resp.status_code == 202
        poll_job(client, "rid-2", headers)


def test_seasonal_gate_all_surfaces(data_dir):
    from fastapi.testclient import TestClient

    from app.config import set_settings
    from app.main import app

    set_settings({"remote_api_enabled": "true", "remote_api_token": "tok",
                  "discord_bot_enabled": "true", "discord_api_token": "dtok"})
    headers = {"Authorization": "Bearer tok"}
    with TestClient(app, follow_redirects=False) as client:
        resp = client.post("/api/jobs", data={
            "name": "season-job", "twitch_username": "fan", "description": "d",
            "visibility": "public", "external_id": "season-1"}, headers=headers,
            files={"file": ("f.mp3", tone_bytes(seconds=2), "audio/mpeg")})
        assert resp.status_code == 202
        poll_job(client, "season-1", headers)

        # Capture a CSRF token while the form is still shown (it is hidden
        # entirely once submissions close), then close intake everywhere.
        web_csrf = _csrf_from(client.get("/submit").text)
        set_settings({"submissions_open": "false"})
        resp = client.post("/submit", data={
            "csrf": web_csrf, "name": "season-web", "submitter": "fan",
            "description": "d", "visibility": "public"},
            files={"file": ("f.mp3", tone_bytes(seconds=2), "audio/mpeg")})
        assert "closed" in resp.text.lower()
        resp = client.post("/api/bot/submit", data={
            "name": "season-bot", "twitch_username": "fan", "description": "d",
            "visibility": "public", "discord_id": "7"}, headers={"X-SpeedOfSound-API-Token": "dtok"},
            files={"file": ("f.mp3", tone_bytes(seconds=2), "audio/mpeg")})
        assert resp.status_code == 403
        resp = client.post("/api/jobs", data={
            "name": "season-job2", "twitch_username": "fan", "description": "d",
            "visibility": "public", "external_id": "season-2"}, headers=headers,
            files={"file": ("f.mp3", tone_bytes(seconds=2), "audio/mpeg")})
        assert resp.status_code == 403
        # ...but status checks keep working.
        assert client.get("/api/jobs/season-1", headers=headers).status_code == 200
        assert client.get("/api/bot/status", params={"discord_id": "7"},
                          headers={"X-SpeedOfSound-API-Token": "dtok"}).status_code == 200


# ===========================================================================
# F. Remote options matrix
# ===========================================================================
@pytest.mark.parametrize("mode,header_name,value,expect_ok", [
    ("either", "Authorization", "Bearer tok", True),
    ("either", "X-SpeedOfSound-API-Token", "tok", True),
    ("either", "Authorization", "Bearer wrong", False),
    ("bearer", "Authorization", "Bearer tok", True),
    ("bearer", "X-SpeedOfSound-API-Token", "tok", False),
    ("x_token", "X-SpeedOfSound-API-Token", "tok", True),
    ("x_token", "Authorization", "Bearer tok", False),
])
def test_remote_auth_header_matrix(data_dir, mode, header_name, value, expect_ok):
    from fastapi.testclient import TestClient

    from app.config import set_settings
    from app.main import app

    set_settings({"remote_api_enabled": "true", "remote_api_token": "tok",
                  "remote_auth_header": mode})
    with TestClient(app, follow_redirects=False) as client:
        job = f"ah-{mode}-{header_name}-{value}-{expect_ok}"
        resp = client.post("/api/jobs", data={
            "name": "ah", "twitch_username": "fan", "description": "d",
            "visibility": "public", "external_id": job},
            files={"file": ("f.mp3", tone_bytes(seconds=2), "audio/mpeg")},
            headers={header_name: value})
        if expect_ok:
            assert resp.status_code == 202
            poll_job(client, job, {"Authorization": "Bearer tok"} if mode != "x_token"
                     else {"X-SpeedOfSound-API-Token": "tok"})
        else:
            assert resp.status_code == 401


def test_remote_callback_events_matrix(data_dir, monkeypatch):
    from fastapi.testclient import TestClient

    import app.remote as remote_mod
    from app.config import set_settings
    from app.main import app
    from app.processing import review

    sent: list[str] = []

    def recorder(row, settings, event="submission.processed", **kw):
        sent.append(event)
        return True

    monkeypatch.setattr(remote_mod, "send_callback", recorder)
    set_settings({"remote_api_enabled": "true", "remote_api_token": "tok",
                  "remote_callback_url": "https://partner.example/hook"})
    headers = {"Authorization": "Bearer tok"}

    def wait_event(event, timeout=10):
        deadline = time.time() + timeout
        while time.time() < deadline:
            if event in sent:
                return True
            time.sleep(0.1)
        return False

    expectations = {
        "both": (True, True),
        "processed": (True, False),
        "reviewed": (False, True),
        "none": (False, False),
    }
    with TestClient(app, follow_redirects=False) as client:
        for mode, (want_processed, want_reviewed) in expectations.items():
            set_settings({"remote_callback_events": mode})
            sent.clear()
            jid = f"cb-{mode}"
            resp = client.post("/api/jobs", data={
                "name": f"cb-{mode}", "twitch_username": "fan", "description": "d",
                "visibility": "public", "external_id": jid}, headers=headers,
                files={"file": ("f.mp3", tone_bytes(seconds=2), "audio/mpeg")})
            assert resp.status_code == 202
            done = poll_job(client, jid, headers)
            time.sleep(0.3)
            assert wait_event("submission.processed", timeout=3) is want_processed, mode
            sent.clear()
            review(done["submission_id"], "approve", "", "admin")
            assert wait_event("submission.reviewed", timeout=3) is want_reviewed, mode


def test_remote_require_external_id_matrix(data_dir):
    from fastapi.testclient import TestClient

    from app.config import set_settings
    from app.main import app

    headers = {"Authorization": "Bearer tok"}
    set_settings({"remote_api_enabled": "true", "remote_api_token": "tok",
                  "remote_require_external_id": "false"})
    with TestClient(app, follow_redirects=False) as client:
        resp = client.post("/api/jobs", data={
            "name": "noid", "twitch_username": "fan", "description": "d",
            "visibility": "public"}, headers=headers,
            files={"file": ("f.mp3", tone_bytes(seconds=2), "audio/mpeg")})
        assert resp.status_code == 202
        payload = resp.json()
        assert payload["job_id"]  # numeric submission id used as job id
        done = poll_job(client, payload["job_id"], headers)
        assert done["status"] == "pending"

        set_settings({"remote_require_external_id": "true"})
        resp = client.post("/api/jobs", data={
            "name": "noid2", "twitch_username": "fan", "description": "d",
            "visibility": "public"}, headers=headers,
            files={"file": ("f.mp3", tone_bytes(seconds=2), "audio/mpeg")})
        assert resp.status_code == 400
        assert "external_id" in resp.json()["error"]


def test_remote_file_fetch_states(data_dir):
    from fastapi.testclient import TestClient

    from app.config import set_settings
    from app.main import app

    set_settings({"remote_api_enabled": "true", "remote_api_token": "tok",
                  "remote_file_delivery": "fetch"})
    headers = {"Authorization": "Bearer tok"}
    with TestClient(app, follow_redirects=False) as client:
        resp = client.post("/api/jobs", data={
            "name": "fetch-me", "twitch_username": "fan", "description": "d",
            "visibility": "public", "external_id": "fetch-1"}, headers=headers,
            files={"file": ("f.mp3", tone_bytes(seconds=4), "audio/mpeg")})
        assert resp.status_code == 202
        # Not finished yet (or just finished): poll to terminal first when needed.
        done = poll_job(client, "fetch-1", headers)
        assert done["file_delivery"] == "fetch"
        file_resp = client.get("/api/jobs/fetch-1/file", headers=headers)
        assert file_resp.status_code == 200
        assert file_resp.headers["content-type"].startswith("audio/")
        assert len(file_resp.content) > 1000


# ===========================================================================
# G. Spreadsheet / exports / index matrix
# ===========================================================================
def test_spreadsheet_backends_matrix(data_dir):
    from app import spreadsheet
    from app.config import set_settings
    from app.processing import process_submission

    row = process_submission(name="sheet-sound", submitter="fan", description="d",
                             visibility="public", filename="s.mp3",
                             data=tone_bytes(seconds=2), background=False)
    assert row["status"] == "pending"
    rows = spreadsheet.build_rows([row])

    # xlsx: round-trips through openpyxl, header row is labels.
    set_settings({"spreadsheet_backend": "xlsx"})
    from app.config import get_all
    assert spreadsheet.sync(get_all(), [row]) == ""
    import openpyxl
    wb = openpyxl.load_workbook(os.path.join(str(data_dir), "sounds.xlsx"))
    ws = wb.active
    assert ws.cell(row=1, column=2).value == "Sound Name"
    assert ws.cell(row=2, column=2).value == "sheet-sound"

    # web: no file written, no error.
    set_settings({"spreadsheet_backend": "web", "csv_path": "webonly.csv"})
    assert spreadsheet.sync(get_all(), [row]) == ""
    assert not os.path.exists(os.path.join(str(data_dir), "webonly.csv"))

    # unknown backend name -> error string, not an exception.
    set_settings({"spreadsheet_backend": "carrier-pigeon"})
    err = spreadsheet.sync(get_all(), [row])
    assert "Unknown spreadsheet backend" in err


@pytest.mark.parametrize("columns,expected_header_keys", [
    ("id,name,submitter,description,visibility,status,error,file_url,duration_seconds,loudness_lufs,created_at,reviewed_at",
     ["id", "name", "submitter", "description", "visibility", "status", "error",
      "file_url", "duration_seconds", "loudness_lufs", "created_at", "reviewed_at"]),
    ("name", ["name"]),
    ("status,name", ["status", "name"]),
    ("name,command,citb,source,edits_json,file_url,reviewed_by",
     ["name", "command", "citb", "source", "edits_json", "file_url", "reviewed_by"]),
])
def test_spreadsheet_columns_matrix(data_dir, columns, expected_header_keys):
    from app.config import set_settings
    from app.processing import process_submission

    set_settings({"spreadsheet_columns": columns})
    row = process_submission(name="cols-sound", submitter="fan", description="d",
                             visibility="public", filename="c.mp3",
                             data=tone_bytes(seconds=2), background=False)
    assert row["status"] == "pending"
    with open(os.path.join(str(data_dir), "sounds.csv"), encoding="utf-8-sig") as fh:
        header = next(csv.reader(fh))
    assert header == expected_header_keys


def test_google_sheets_full_regenerate(data_dir, tmp_path, monkeypatch):
    """Fake Sheets service: full clear+rewrite with a quoted title."""
    from app import spreadsheet

    recorder = []

    class FakeExec:
        def __init__(self, val):
            self._val = val

        def execute(self):
            return self._val

    class FakeValues:
        def clear(self, spreadsheetId=None, range=None, body=None, **kw):
            recorder.append(("clear", range))
            return FakeExec({})

        def update(self, spreadsheetId=None, range=None, valueInputOption=None, body=None, **kw):
            recorder.append(("update", range, valueInputOption, body))
            return FakeExec({})

    class FakeSpreadsheets:
        def get(self, spreadsheetId=None, fields=None):
            return FakeExec({"sheets": [{"properties": {"title": "My Sounds 2026"}}]})

        def values(self):
            return FakeValues()

    class FakeService:
        def spreadsheets(self):
            return FakeSpreadsheets()

    sa_mod = types.ModuleType("google.oauth2.service_account")

    class _Creds:
        @staticmethod
        def from_service_account_file(path, scopes=None):
            return object()

    sa_mod.Credentials = _Creds
    disc_mod = types.ModuleType("googleapiclient.discovery")
    disc_mod.build = lambda *a, **k: FakeService()
    google_pkg = types.ModuleType("google"); google_pkg.__path__ = []
    oauth2_pkg = types.ModuleType("google.oauth2"); oauth2_pkg.__path__ = []
    oauth2_pkg.service_account = sa_mod
    google_pkg.oauth2 = oauth2_pkg
    ga_pkg = types.ModuleType("googleapiclient"); ga_pkg.__path__ = []
    ga_pkg.discovery = disc_mod
    monkeypatch.setitem(sys.modules, "google", google_pkg)
    monkeypatch.setitem(sys.modules, "google.oauth2", oauth2_pkg)
    monkeypatch.setitem(sys.modules, "google.oauth2.service_account", sa_mod)
    monkeypatch.setitem(sys.modules, "googleapiclient", ga_pkg)
    monkeypatch.setitem(sys.modules, "googleapiclient.discovery", disc_mod)

    sa_file = tmp_path / "sa.json"
    sa_file.write_text("{}")
    rows = spreadsheet.build_rows([{
        "id": 1, "name": "sheet-sound", "submitter": "fan", "description": "d",
        "visibility": "public", "status": "approved", "error": "", "file_url": "/files/s.mp3",
        "duration_seconds": 2.0, "loudness_lufs": -20.0,
        "created_at": "now", "reviewed_at": "",
    }])
    err = spreadsheet.write_google_sheets(
        {"gsheet_id": "abc", "gsheet_sa_path": str(sa_file)}, rows)
    assert err == ""
    kinds = [r[0] for r in recorder]
    assert kinds == ["clear", "update"]
    assert recorder[0][1] == "'My Sounds 2026'!A1:L100000"  # quoted title, full range
    assert recorder[1][1] == "'My Sounds 2026'!A1"
    values = recorder[1][3]["values"]
    assert values[0][1] == "Sound Name"
    assert values[1][1] == "sheet-sound"


@pytest.mark.parametrize("fmt", ["csv", "json", "tsv", "xlsx"])
def test_export_formats_matrix(data_dir, fmt):
    from app import exports

    subs = [{
        "id": 1, "name": "exp-sound", "submitter": "fan", "description": "=cmd",
        "visibility": "public", "status": "approved", "error": "", "file_url": "/files/e.mp3",
        "file_key": "e.mp3", "duration_seconds": 2.0, "loudness_lufs": -20.0,
        "created_at": "now", "reviewed_at": "", "citb": 0, "command": None,
    }]
    layout = [("name", "Sound"), ("description", "Desc"), ("status", "Status")]
    data, filename = exports.export(subs, layout, fmt)
    assert filename.endswith(f".{exports.FORMAT_EXT[fmt]}")
    if fmt == "json":
        rows = json.loads(data)
        assert rows[0]["Sound"] == "exp-sound"
        assert rows[0]["Desc"] == "=cmd"  # JSON: no formula escaping needed
    elif fmt == "csv":
        text = data.decode("utf-8-sig")
        assert "'=cmd" in text  # escaped
        assert list(csv.DictReader(io.StringIO(text)))[0]["Sound"] == "exp-sound"
    elif fmt == "tsv":
        lines = data.decode("utf-8-sig").splitlines()
        assert lines[0] == "Sound\tDesc\tStatus"
        assert "'=cmd" in lines[1]
    else:  # xlsx
        import openpyxl
        wb = openpyxl.load_workbook(io.BytesIO(data))
        ws = wb.active
        assert ws.cell(row=1, column=1).value == "Sound"
        assert ws.cell(row=2, column=2).value == "'=cmd"


@pytest.mark.parametrize("status_filter,expected_names", [
    ("approved", {"a-sound"}),
    ("pending", {"p-sound"}),
    ("rejected", {"r-sound"}),
    ("error", {"e-sound"}),
    ("processing", {"w-sound"}),
    ("", {"a-sound", "p-sound", "r-sound", "e-sound", "w-sound"}),
])
def test_export_status_filter_matrix(data_dir, status_filter, expected_names):
    from app import exports
    from app.processing import process_submission, review

    def mk(name):
        return _sync_row(name=name, submitter="fan", description="d",
                         visibility="public", filename="x.mp3", data=tone_bytes(seconds=2))

    # Build once per test run would be cleaner, but each test is isolated
    # by the data_dir fixture; create the full set each time.
    a = mk("a-sound"); review(a["id"], "approve", "", "admin")
    mk("p-sound")
    r = mk("r-sound"); review(r["id"], "reject", "no", "admin")
    bad = _sync_row(name="e-sound", submitter="fan", description="d", visibility="public",
                    filename="x.mp3", data=b"junk" * 100)
    assert bad["status"] == "error"
    from app.database import get_conn
    with get_conn() as conn:
        conn.execute(
            "INSERT INTO submissions(name, submitter, visibility, status, created_at) "
            "VALUES('w-sound','fan','public','processing','now')")

    from app.processing import get_submissions
    filtered = exports.filter_submissions(get_submissions(), status=status_filter)
    assert {s["name"] for s in filtered} == expected_names


def test_zip_missing_file_fails_loudly(data_dir):
    from app import exports
    from app.config import get_all

    sub = {"id": 1, "name": "gone", "file_key": "gone.mp3", "file_url": "/files/gone.mp3",
           "submitter": "fan", "description": "", "visibility": "public",
           "status": "approved", "duration_seconds": 1.0, "loudness_lufs": -20.0,
           "created_at": "now", "reviewed_at": "", "error": ""}
    err = exports.build_zip([sub], [("name", "Sound")], "csv", "sounds", "audio",
                            "submissions", get_all())
    assert err[0] is None and "gone" in err[1]


def test_bot_index_module_toggle_and_path(data_dir):
    from app.config import resolve_path, set_settings
    from app.processing import process_submission

    set_settings({"module_bot_index": "false", "bot_index_path": "custom-idx/sounds.json"})
    process_submission(name="noidx", submitter="fan", description="d", visibility="public",
                       filename="n.mp3", data=tone_bytes(seconds=2), background=False)
    assert not os.path.exists(resolve_path("custom-idx/sounds.json"))

    set_settings({"module_bot_index": "true"})
    process_submission(name="withidx", submitter="fan", description="d", visibility="public",
                       filename="w.mp3", data=tone_bytes(seconds=2), background=False)
    assert os.path.exists(resolve_path("custom-idx/sounds.json"))


# ===========================================================================
# H. Module gates / Discord matrix
# ===========================================================================
def test_discord_matrix(data_dir):
    from fastapi.testclient import TestClient

    from app.config import set_settings
    from app.main import app

    headers = {"X-SpeedOfSound-API-Token": "dtok"}
    set_settings({"discord_bot_enabled": "true", "discord_api_token": "dtok",
                  "discord_cooldown_seconds": "60", "discord_max_pending": "1"})
    with TestClient(app, follow_redirects=False) as client:
        def submit(name):
            return client.post("/api/bot/submit", data={
                "name": name, "twitch_username": "fan", "description": "d",
                "visibility": "public", "discord_id": "55"}, headers=headers,
                files={"file": ("d.mp3", tone_bytes(seconds=3), "audio/mpeg")})

        assert submit("dc-one").status_code == 200
        # max_pending=1 counts the processing/pending one -> next is 429.
        assert submit("dc-two").status_code == 429
        wait_for_status("dc-one")

        # Disabling the bot 403s everything bot-shaped.
        set_settings({"discord_bot_enabled": "false"})
        assert submit("dc-three").status_code == 403
        assert client.get("/api/bot/status", params={"discord_id": "55"},
                          headers=headers).status_code == 403


def test_bot_index_legacy_switch_syncs_on_save(data_dir):
    from fastapi.testclient import TestClient

    from app.config import get_setting
    from app.main import app

    with TestClient(app, follow_redirects=False) as client:
        _admin_login(client)
        page = client.get("/admin/settings")
        resp = client.post("/admin/settings", data={
            "csrf": _csrf_from(page.text), "module_bot_index": "false"})
        assert resp.status_code == 303
        assert get_setting("bot_index_enabled") == "false"
        page = client.get("/admin/settings")
        resp = client.post("/admin/settings", data={
            "csrf": _csrf_from(page.text), "module_bot_index": "true"})
        assert get_setting("bot_index_enabled") == "true"


def test_public_form_module_off_with_custom_toggles(data_dir):
    from fastapi.testclient import TestClient

    from app.config import set_settings
    from app.main import app

    set_settings({"module_public_form": "false", "intake_upload_enabled": "true"})
    with TestClient(app, follow_redirects=False) as client:
        page = client.get("/submit")
        assert "handled elsewhere" in page.text or "partner" in page.text


# ===========================================================================
# I. Edit-tools matrix
# ===========================================================================
def test_edit_tools_disabled_ignores_edits(data_dir):
    from app.config import set_settings
    from app.processing import process_submission, review

    set_settings({"edit_tools_enabled": "false"})
    row = process_submission(name="noedit", submitter="fan", description="d",
                             visibility="public", filename="n.mp3",
                             data=tone_bytes(seconds=3), background=False)
    before = row["duration_seconds"]
    # The web route drops edits when disabled; review() itself would still
    # apply a direct call, so assert the route-level behavior via HTTP:
    from fastapi.testclient import TestClient
    from app.main import app
    with TestClient(app, follow_redirects=False) as client:
        _admin_login(client)
        dash = client.get("/admin")
        resp = client.post("/admin/review", data={
            "csrf": _csrf_from(dash.text), "submission_id": row["id"],
            "action": "approve", "edit_trim_end": "1"})
        assert resp.status_code == 303
    from app.processing import get_submission
    done = get_submission(row["id"])
    assert done["status"] == "approved"
    assert done["edits_json"] is None
    assert done["duration_seconds"] == pytest.approx(before, abs=0.6)


@pytest.mark.parametrize("edit_fields", [
    {"edit_limiter_enabled": "on", "edit_limiter_ceiling": "-6"},
    {"edit_silence_trim": "on"},
    {"edit_fade_in_ms": "300", "edit_fade_out_ms": "300"},
    {"edit_trim_start": "1"},
    {"edit_eq_low": "-4", "edit_eq_mid": "2"},
    {"edit_gain_db": "3"},
])
def test_each_edit_alone(data_dir, edit_fields):
    from fastapi.testclient import TestClient

    from app.main import app
    from app.processing import get_submission

    name = ("edit-" + re.sub(r"[^a-z0-9]+", "-", "-".join(edit_fields)).strip("-"))[:20].strip("-")
    row = _sync_row(name=name, submitter="fan", description="d", visibility="public",
                    filename="e.mp3", data=tone_bytes(seconds=4))
    assert row["status"] == "pending"
    with TestClient(app, follow_redirects=False) as client:
        _admin_login(client)
        dash = client.get("/admin")
        data = {"csrf": _csrf_from(dash.text), "submission_id": row["id"], "action": "approve"}
        data.update(edit_fields)
        resp = client.post("/admin/review", data=data)
        assert resp.status_code == 303, resp.headers.get("location")
    done = get_submission(row["id"])
    assert done["status"] == "approved"
    assert done["duration_seconds"] and done["duration_seconds"] > 0.5
    if "edit_trim_start" in edit_fields:
        assert done["duration_seconds"] == pytest.approx(3.0, abs=0.7)


@pytest.mark.parametrize("gain", ["12", "-12", "99"])
def test_gain_clamps(data_dir, gain):
    from app.processing import process_submission, review

    row = process_submission(name=f"gain-{gain}", submitter="fan", description="d",
                             visibility="public", filename="g.mp3",
                             data=tone_bytes(seconds=3), background=False)
    before = row["loudness_lufs"]
    done = review(row["id"], "approve", "", "admin", gain_db=float(gain))
    # Target clamps to [-40, -8]; +12 from -20 lands ~-8, -12 lands ~-32.
    if gain in ("12", "99"):
        assert done["loudness_lufs"] > before + 6
        assert done["loudness_lufs"] <= -6
    else:
        assert done["loudness_lufs"] < before - 6


# ===========================================================================
# J. Full-form settings round-trips (like a real admin flipping things)
# ===========================================================================
def test_settings_roundtrip_flips(data_dir):
    from fastapi.testclient import TestClient

    from app.config import get_setting
    from app.main import app

    with TestClient(app, follow_redirects=False) as client:
        _admin_login(client)

        def save(**fields):
            page = client.get("/admin/settings")
            return client.post("/admin/settings",
                               data={"csrf": _csrf_from(page.text), **fields})

        # Flip audio specs, then submit under them.
        resp = save(loudness_lufs="-18", output_format="wav", channels="1",
                    sample_rate="22050", bitrate_kbps="128")
        assert "msg=" in resp.headers["location"]
        resp = _submit_web(client, "flip-audio")
        wait_for_status("flip-audio")
        row = wait_for_status("flip-audio")
        assert row["file_key"].endswith(".wav")

        # Flip to remote backend profile, take a job, flip back to full.
        resp = save(deployment_profile="remote_backend", remote_api_token="tok")
        assert get_setting("deployment_profile") == "remote_backend"
        resp = client.post("/api/jobs", data={
            "name": "flip-job", "twitch_username": "fan", "description": "d",
            "visibility": "public", "external_id": "flip-1"},
            headers={"Authorization": "Bearer tok"},
            files={"file": ("f.mp3", tone_bytes(seconds=2), "audio/mpeg")})
        assert resp.status_code == 202
        poll_job(client, "flip-1", {"Authorization": "Bearer tok"})

        resp = save(deployment_profile="full")
        assert get_setting("deployment_profile") == "full"
        assert get_setting("module_public_form") == "true"
        # The shipped full preset is link-first (uploads off by default);
        # flip intake back to uploads for this web-submit check.
        resp = save(intake_upload_enabled="true", intake_url_enabled="false")
        resp = _submit_web(client, "flip-back")
        assert "processing" in resp.text
        wait_for_status("flip-back")


def test_export_dir_switch(data_dir):
    from fastapi.testclient import TestClient

    from app.config import set_settings
    from app.main import app

    set_settings({"export_dir": "exports-a"})
    with TestClient(app, follow_redirects=False) as client:
        _admin_login(client)
        page = client.get("/admin/exports")
        resp = client.post("/admin/exports/generate", data={
            "csrf": _csrf_from(page.text), "format": "csv", "status": "approved"})
        assert resp.status_code == 200
        assert os.path.exists(os.path.join(str(data_dir), "exports-a"))
        page = client.get("/admin/exports")
        assert "submissions.csv" in page.text
