"""Core unit + end-to-end tests for Soundtst."""
from __future__ import annotations

import os
import re

import pytest

from conftest import ffmpeg_bin, make_audio, tone_bytes, wait_for_status


# ---------------------------------------------------------------------------
# Name helpers
# ---------------------------------------------------------------------------
def test_slugify():
    from app.processing import name_is_valid, slugify

    assert slugify("Airhorn!") == "airhorn"
    assert slugify("  Hype Clap ") == "hype-clap"
    assert slugify("@#$%") == ""
    assert name_is_valid("airhorn")
    assert name_is_valid("hype-clap_2")
    assert not name_is_valid("bad name")
    assert not name_is_valid("")


def test_unique_name(data_dir):
    from app.database import init_db, get_conn
    from app.processing import unique_name

    init_db()
    with get_conn() as conn:
        assert unique_name(conn, "airhorn") == "airhorn"
        conn.execute("INSERT INTO submissions(name, submitter, visibility, status, created_at) VALUES('airhorn','a','public','pending','now')")
        assert unique_name(conn, "airhorn") == "airhorn-2"


# ---------------------------------------------------------------------------
# Auth
# ---------------------------------------------------------------------------
def test_password_strength_and_hash():
    from app.auth import hash_password, password_is_strong, verify_password

    assert password_is_strong("Str0ng!Passw0rd")
    assert not password_is_strong("short")
    assert not password_is_strong("alllowercaseletters")
    stored = hash_password("Str0ng!Passw0rd")
    assert verify_password("Str0ng!Passw0rd", stored)
    assert not verify_password("wrong", stored)
    assert stored != hash_password("Str0ng!Passw0rd")  # salted


def test_login_rate_limit(data_dir):
    from app.auth import authenticate, create_admin

    create_admin("admin", "Str0ng!Passw0rd")
    for _ in range(5):
        admin, err = authenticate("admin", "wrong", ip="1.2.3.4")
        assert admin is None and err
    admin, err = authenticate("admin", "Str0ng!Passw0rd", ip="1.2.3.4")
    assert err and "locked out" in err.lower()
    # different IP is not locked
    admin, err = authenticate("admin", "Str0ng!Passw0rd", ip="5.6.7.8")
    assert admin is not None and err is None


# ---------------------------------------------------------------------------
# Spreadsheet backends
# ---------------------------------------------------------------------------
def test_csv_and_xlsx(data_dir):
    from app import spreadsheet

    rows = [{
        "id": "1", "name": "airhorn", "submitter": "fan", "description": "d",
        "visibility": "public", "status": "approved", "error": "",
        "file_url": "http://x/y.mp3", "duration_seconds": "3.5",
        "loudness_lufs": "-16.0", "created_at": "now", "reviewed_at": "",
    }]
    spreadsheet.write_csv("sounds.csv", rows)
    assert os.path.exists(os.path.join(str(data_dir), "sounds.csv"))
    spreadsheet.write_xlsx("sounds.xlsx", rows)
    assert os.path.exists(os.path.join(str(data_dir), "sounds.xlsx"))


# ---------------------------------------------------------------------------
# Storage
# ---------------------------------------------------------------------------
def test_local_storage(data_dir):
    from app.storage import LocalStorage

    storer = LocalStorage("data/sounds")
    key = storer.save("test.mp3", b"fake audio bytes")
    assert key == "test.mp3"
    assert storer.local_path(key) is not None
    assert storer.url_for(key) == "/files/test.mp3"
    storer.delete(key)
    assert storer.local_path(key) is None


def test_storage_key_safety(data_dir):
    from app.storage import safe_key

    assert safe_key("hype-clap", "mp3") == "hype-clap.mp3"
    assert safe_key("bad/../name", "mp3") == "bad-..-name.mp3"


# ---------------------------------------------------------------------------
# Audio pipeline
# ---------------------------------------------------------------------------
def test_pipeline_normal_file(data_dir):
    from app.audio import process_file

    src = make_audio("/tmp/t_tone.mp3", seconds=5)
    result = process_file(src, "/tmp/t_out.mp3", {
        "lufs": -16, "tp": -1.5, "lra": 11,
        "bitrate_kbps": 192, "sample_rate": 44100, "channels": 2,
        "max_duration": 10,
    })
    assert result["ok"], result["error"]
    assert abs(result["loudness_lufs"] - (-16)) < 3
    assert result["duration_seconds"] == pytest.approx(5, abs=0.5)


def test_pipeline_quiet_file_is_boosted(data_dir):
    from app.audio import measure_loudness, process_file

    src = make_audio("/tmp/t_quiet.mp3", seconds=3, volume=0.01)
    quiet_loud, _ = measure_loudness(src)
    assert quiet_loud is not None and quiet_loud < -20  # genuinely quiet
    result = process_file(src, "/tmp/t_quiet_out.mp3", {
        "lufs": -16, "tp": -1.5, "lra": 11,
        "bitrate_kbps": 192, "sample_rate": 44100, "channels": 2,
        "max_duration": 10,
    })
    assert result["ok"], result["error"]
    assert abs(result["loudness_lufs"] - (-16)) < 3  # equalized up to target


def test_pipeline_rejects_too_long(data_dir):
    from app.audio import process_file

    src = make_audio("/tmp/t_long.mp3", seconds=15)
    result = process_file(src, "/tmp/t_long_out.mp3", {
        "lufs": -16, "tp": -1.5, "lra": 11,
        "bitrate_kbps": 192, "sample_rate": 44100, "channels": 2,
        "max_duration": 10,
    })
    assert not result["ok"]
    assert "exceeds" in result["error"]


def test_pipeline_corrupt_file(data_dir):
    from app.audio import process_file

    with open("/tmp/t_corrupt.mp3", "wb") as fh:
        fh.write(b"this is not audio at all" * 100)
    result = process_file("/tmp/t_corrupt.mp3", "/tmp/t_corrupt_out.mp3", {
        "lufs": -16, "tp": -1.5, "lra": 11,
        "bitrate_kbps": 192, "sample_rate": 44100, "channels": 2,
        "max_duration": 10,
    })
    assert not result["ok"]
    assert result["error"]


# ---------------------------------------------------------------------------
# End-to-end: submit → process → spreadsheet → review → bot index
# ---------------------------------------------------------------------------
def _csrf_from(html: str) -> str:
    m = re.search(r'name="csrf" value="([^"]+)"', html)
    assert m, "csrf token not found in page"
    return m.group(1)


def test_end_to_end_flow(data_dir):
    from fastapi.testclient import TestClient

    from app.main import app

    with TestClient(app, follow_redirects=False) as client:
        # --- public submit -------------------------------------------------
        page = client.get("/submit")
        assert page.status_code == 200
        audio_bytes = tone_bytes(seconds=4)
        resp = client.post(
            "/submit",
            data={
                "csrf": _csrf_from(page.text),
                "name": "airhorn",
                "submitter": "twitchfan",
                "description": "classic airhorn",
                "visibility": "public",
            },
            files={"file": ("airhorn.mp3", audio_bytes, "audio/mpeg")},
        )
        assert resp.status_code == 200
        assert "processing" in resp.text

        from app.database import get_conn
        row = wait_for_status("airhorn")
        assert row["status"] == "pending"
        assert row["error"] in (None, "")
        assert row["file_url"] and row["file_url"].startswith("/files/")

        # --- spreadsheet + index exist ------------------------------------
        assert os.path.exists(os.path.join(str(data_dir), "sounds.csv"))
        index_path = os.path.join(str(data_dir), "bot_index", "sounds.json")
        assert os.path.exists(index_path)

        # --- file is served and playable ------------------------------------
        file_resp = client.get(row["file_url"])
        assert file_resp.status_code == 200
        assert file_resp.headers["content-type"].startswith("audio/")

        # --- admin login ----------------------------------------------------
        resp = client.get("/admin")
        assert resp.status_code == 303 and "/admin/login" in resp.headers.get("location", "")
        login_page = client.get("/admin/login")
        resp = client.post(
            "/admin/login",
            data={"csrf": _csrf_from(login_page.text), "username": "admin", "password": "Str0ng!Passw0rd"},
        )
        assert resp.status_code == 303
        assert "soundtst_session" in client.cookies

        # --- review: approve ------------------------------------------------
        dashboard = client.get("/admin")
        assert "airhorn" in dashboard.text
        csrf = _csrf_from(dashboard.text)
        sid = row["id"]
        resp = client.post(
            "/admin/review",
            data={"csrf": csrf, "submission_id": sid, "action": "approve"},
        )
        assert resp.status_code == 303

        with get_conn() as conn:
            row = conn.execute("SELECT * FROM submissions WHERE id = ?", (sid,)).fetchone()
        assert row["status"] == "approved"

        # --- bot index now contains the approved sound ------------------------
        index = client.get("/api/sounds.json").json()
        names = [s["name"] for s in index["sounds"]]
        assert "airhorn" in names
        entry = next(s for s in index["sounds"] if s["name"] == "airhorn")
        assert entry["public"] is True
        assert entry["owner"] == "twitchfan"
        assert entry["file_url"].startswith("/files/")

        # --- public sounds page is gone (commands are learned in chat) -------
        assert client.get("/sounds").status_code == 404

        # --- reject flow on a second submission -------------------------------
        page = client.get("/submit")
        resp = client.post(
            "/submit",
            data={"csrf": _csrf_from(page.text), "name": "secret-sfx",
                  "submitter": "twitchfan", "description": "private",
                  "visibility": "private"},
            files={"file": ("s.mp3", audio_bytes, "audio/mpeg")},
        )
        assert resp.status_code == 200
        row2 = wait_for_status("secret-sfx")
        assert row2["status"] == "pending"
        dashboard = client.get("/admin")
        csrf = _csrf_from(dashboard.text)
        resp = client.post(
            "/admin/review",
            data={"csrf": csrf, "submission_id": row2["id"], "action": "reject",
                  "note": "not suitable for stream"},
        )
        assert resp.status_code == 303
        with get_conn() as conn:
            row2 = conn.execute("SELECT * FROM submissions WHERE id = ?", (row2["id"],)).fetchone()
        assert row2["status"] == "rejected"
        assert row2["review_note"] == "not suitable for stream"

        index = client.get("/api/sounds.json").json()
        assert "secret-sfx" not in [s["name"] for s in index["sounds"]]

        # --- settings update -------------------------------------------------
        settings_page = client.get("/admin/settings")
        csrf = _csrf_from(settings_page.text)
        resp = client.post(
            "/admin/settings",
            data={"csrf": csrf, "loudness_lufs": "-14", "bitrate_kbps": "128"},
        )
        assert resp.status_code == 303
        from app.config import get_setting

        assert get_setting("loudness_lufs") == "-14"


# ---------------------------------------------------------------------------
# Feature updates: defaults, FAQ, CITB, Twitch gate, rejection popup,
# trigger-word assignment + fine-tune gain on approve
# ---------------------------------------------------------------------------
def test_default_loudness_is_quieter():
    from app.config import DEFAULTS

    assert DEFAULTS["loudness_lufs"] == "-23"  # quieter shipped default
    assert DEFAULTS["citb_enabled"] == "false"
    assert DEFAULTS["twitch_auth_required"] == "false"  # Lite: classic typed username, no Twitch sign-in by default
    assert DEFAULTS["intake_url_enabled"] == "true"   # pasted links on by default
    assert DEFAULTS["intake_upload_enabled"] == "true"   # direct uploads on by default
    assert DEFAULTS["show_header_branding"] == "true"
    assert DEFAULTS["allowed_extensions"] == "mp3"  # mp3-only input by default
    assert DEFAULTS["module_bot_index"] == "false"  # bot index generation off by default


def _submit_sound(client, name, submitter="twitchfan", extra=None):
    page = client.get("/submit")
    m = re.search(r'name="csrf" value="([^"]+)"', page.text)
    token = m.group(1) if m else client.cookies.get("soundtst_csrf")
    data = {
        "csrf": token,
        "name": name,
        "submitter": submitter,
        "description": "test clip",
        "visibility": "public",
    }
    if extra:
        data.update(extra)
    return client.post(
        "/submit",
        data=data,
        files={"file": ("t.mp3", tone_bytes(seconds=3), "audio/mpeg")},
    )


def _admin_login(client):
    page = client.get("/admin/login")
    return client.post(
        "/admin/login",
        data={"csrf": _csrf_from(page.text), "username": "admin", "password": "Str0ng!Passw0rd"},
    )


def test_faq_reflects_admin_settings(data_dir):
    from fastapi.testclient import TestClient

    from app.config import set_settings
    from app.main import app

    set_settings({"max_duration_seconds": "7", "max_upload_mb": "12"})
    with TestClient(app, follow_redirects=False) as client:
        page = client.get("/faq")
    assert page.status_code == 200
    assert "7 seconds" in page.text
    assert "12 MB" in page.text


def test_citb_disabled_checkbox_gone_and_not_recorded(data_dir):
    from fastapi.testclient import TestClient

    from app.config import set_settings
    from app.database import get_conn
    from app.main import app

    with TestClient(app, follow_redirects=False) as client:
        assert 'name="citb"' not in client.get("/submit").text
        # CITB is disabled (external bot feature): even with the legacy
        # setting on, no checkbox is offered and a posted value is ignored.
        set_settings({"citb_enabled": "true"})
        assert 'name="citb"' not in client.get("/submit").text
        resp = _submit_sound(client, "citb-sound", extra={"citb": "on"})
        assert resp.status_code == 200
    with get_conn() as conn:
        row = conn.execute("SELECT citb FROM submissions WHERE name = 'citb-sound'").fetchone()
    assert row is not None and row["citb"] == 0


def test_twitch_auth_gate(data_dir):
    from fastapi.testclient import TestClient

    from app.config import set_settings
    from app.database import get_conn
    from app.main import app

    with TestClient(app, follow_redirects=False) as client:
        set_settings({"twitch_auth_required": "true"})
        # Enabled but not configured -> clear error redirect, no crash.
        resp = client.get("/auth/twitch/login")
        assert resp.status_code == 303
        assert "not+configured" in resp.headers.get("location", "")
        page = client.get("/submit")
        assert "Sign in with Twitch" in page.text
        resp = _submit_sound(client, "blocked-sound")
        assert "sign in with twitch" in resp.text.lower()
    with get_conn() as conn:
        assert conn.execute("SELECT 1 FROM submissions WHERE name = 'blocked-sound'").fetchone() is None


def test_rejection_popup_shown_once(data_dir):
    from fastapi.testclient import TestClient

    from app.config import set_settings
    from app.database import get_conn
    from app.main import app
    from app.twitch import cookie_value

    secret = "popup-secret"
    set_settings({"twitch_client_secret": secret})
    with TestClient(app, follow_redirects=False) as client:
        resp = _submit_sound(client, "nope-sound", submitter="viewer99")
        assert resp.status_code == 200
        with get_conn() as conn:
            row = conn.execute("SELECT id FROM submissions WHERE name = 'nope-sound'").fetchone()
        assert _admin_login(client).status_code == 303
        dashboard = client.get("/admin")
        client.post(
            "/admin/review",
            data={"csrf": _csrf_from(dashboard.text), "submission_id": row["id"],
                  "action": "reject", "note": "too loud and messy"},
        )
        # Typed-mode submissions no longer surface the popup on their own…
        page = client.get("/submit")
        assert "rejection-notice" not in page.text
        # …but the signed-in Twitch viewer sees it exactly once.
        client.cookies.set("soundtst_twitch_user", cookie_value("viewer99", secret))
        page = client.get("/submit")
        assert "rejection-notice" in page.text
        assert "too loud and messy" in page.text
        page2 = client.get("/submit")
        assert "rejection-notice" not in page2.text


def test_approve_assigns_trigger_and_gain(data_dir):
    from fastapi.testclient import TestClient

    from app.database import get_conn
    from app.main import app

    with TestClient(app, follow_redirects=False) as client:
        resp = _submit_sound(client, "my-sound", submitter="fan1")
        assert resp.status_code == 200
        row = wait_for_status("my-sound")
        assert row["status"] == "pending"
        loudness_before = row["loudness_lufs"]
        assert _admin_login(client).status_code == 303
        dashboard = client.get("/admin")
        # Review screen exposes the meter, gain slider and trigger assignment.
        assert "data-meter" in dashboard.text
        assert "gain-slider" in dashboard.text
        assert 'name="command"' in dashboard.text
        resp = client.post(
            "/admin/review",
            data={"csrf": _csrf_from(dashboard.text), "submission_id": row["id"],
                  "action": "approve", "command": "Horn",
                  "command_visibility": "private", "gain_db": "-3"},
        )
        assert resp.status_code == 303
        with get_conn() as conn:
            row = conn.execute("SELECT * FROM submissions WHERE id = ?", (row["id"],)).fetchone()
        assert row["status"] == "approved"
        assert row["command"] == "horn"
        assert row["visibility"] == "private"
        assert row["applied_gain_db"] == -3
        assert row["loudness_lufs"] < loudness_before - 1.5
        entry = next(s for s in client.get("/api/sounds.json").json()["sounds"] if s["name"] == "horn")
        assert entry["public"] is False
        assert entry["owner"] == "fan1"


# ---------------------------------------------------------------------------
# Seasonal submissions, 5 MB default, Discord bot API + admin gate
# ---------------------------------------------------------------------------
def test_default_upload_limit_is_5mb():
    from app.config import DEFAULTS

    assert DEFAULTS["max_upload_mb"] == "5"
    assert DEFAULTS["discord_bot_enabled"] == "false"
    assert DEFAULTS["discord_admin_commands_enabled"] == "false"
    assert DEFAULTS["submissions_open"] == "true"


def test_submissions_window_schedule():
    from app.processing import submissions_open_now

    assert submissions_open_now({"submissions_open": "true"}) is True
    assert submissions_open_now({"submissions_open": "false"}) is False
    assert submissions_open_now({
        "submissions_open": "true", "submissions_opens_at": "2999-01-01T00:00",
    }) is False
    assert submissions_open_now({
        "submissions_open": "true", "submissions_closes_at": "2000-01-01T00:00",
    }) is False


def test_submissions_closed_gate(data_dir):
    from fastapi.testclient import TestClient

    from app.config import set_settings
    from app.database import get_conn
    from app.main import app

    set_settings({"submissions_open": "false"})
    with TestClient(app, follow_redirects=False) as client:
        page = client.get("/submit")
        assert "Submissions are closed" in page.text
        resp = _submit_sound(client, "closed-sound")
        assert "closed" in resp.text.lower()
        # FAQ / status surfaces stay available while closed.
        assert client.get("/faq").status_code == 200
    with get_conn() as conn:
        assert conn.execute("SELECT 1 FROM submissions WHERE name = 'closed-sound'").fetchone() is None


def _bot_submit(client, token="test-token-123", discord_id="777", name="bot-sound"):
    return client.post(
        "/api/bot/submit",
        data={"name": name, "twitch_username": "fanx", "description": "d",
              "visibility": "public", "discord_id": discord_id},
        files={"file": ("b.mp3", tone_bytes(seconds=3), "audio/mpeg")},
        headers={"X-SpeedOfSound-API-Token": token},
    )


def test_bot_api_submit_and_status(data_dir):
    from fastapi.testclient import TestClient

    from app.config import set_settings
    from app.database import get_conn
    from app.main import app

    set_settings({
        "discord_bot_enabled": "true",
        "discord_api_token": "test-token-123",
        "discord_cooldown_seconds": "0",
        "discord_max_pending": "3",
    })
    with TestClient(app, follow_redirects=False) as client:
        resp = _bot_submit(client, token="wrong-token")
        assert resp.status_code == 401

        resp = _bot_submit(client)
        assert resp.status_code == 200
        payload = resp.json()
        assert payload["status"] in ("processing", "pending")
        assert payload["name"] == "bot-sound"
        wait_for_status("bot-sound")

        with get_conn() as conn:
            row = conn.execute("SELECT discord_id FROM submissions WHERE name = 'bot-sound'").fetchone()
        assert row["discord_id"] == "777"

        resp = client.get(
            "/api/bot/status", params={"discord_id": "777"},
            headers={"X-SpeedOfSound-API-Token": "test-token-123"},
        )
        assert resp.status_code == 200
        subs = resp.json()["submissions"]
        assert len(subs) == 1 and subs[0]["name"] == "bot-sound"

        # Closed intake blocks the bot too.
        set_settings({"submissions_open": "false"})
        assert _bot_submit(client, name="late-sound").status_code == 403
        set_settings({"submissions_open": "true"})

        # Pending cap blocks further submissions from the same Discord user.
        set_settings({"discord_max_pending": "1"})
        assert _bot_submit(client, name="extra-sound").status_code == 429


def test_bot_admin_commands_gate(data_dir):
    from fastapi.testclient import TestClient

    from app.config import set_settings
    from app.main import app

    set_settings({
        "discord_bot_enabled": "true",
        "discord_api_token": "test-token-123",
        "discord_cooldown_seconds": "0",
        "discord_admin_api_token": "admin-token-123",
        "discord_admin_user_ids": "999",
    })
    with TestClient(app, follow_redirects=False) as client:
        resp = _bot_submit(client)
        assert resp.status_code == 200
        submission_id = resp.json()["id"]
        wait_for_status("bot-sound")
        headers = {"X-SpeedOfSound-API-Token": "admin-token-123"}

        # Disabled by default -> 403 even with the right token.
        resp = client.post(
            "/api/bot/admin/review", headers=headers,
            json={"action": "approve", "submission_id": submission_id, "discord_admin_id": "999"},
        )
        assert resp.status_code == 403

        set_settings({"discord_admin_commands_enabled": "true"})
        # Not on the approved admin list -> 403.
        resp = client.post(
            "/api/bot/admin/review", headers=headers,
            json={"action": "approve", "submission_id": submission_id, "discord_admin_id": "111"},
        )
        assert resp.status_code == 403

        # Approved admin + token -> works, trigger defaults to the sound name.
        resp = client.post(
            "/api/bot/admin/review", headers=headers,
            json={"action": "approve", "submission_id": submission_id, "discord_admin_id": "999"},
        )
        assert resp.status_code == 200
        payload = resp.json()
        assert payload["status"] == "approved"
        assert payload["trigger"] == "!bot-sound"
