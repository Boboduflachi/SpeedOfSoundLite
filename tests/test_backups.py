"""Backup sounds, the max_name_length setting, Twitch-based rejection
notices, and FAQ conditionals."""
import re
import time

import pytest

from conftest import tone_bytes, wait_for_status


@pytest.fixture(autouse=True)
def _backups_on(data_dir):
    # conftest seeds backups off for the legacy suites; the shipped default
    # is on, and this file tests the feature.
    from app.config import set_settings

    set_settings({"backups_enabled": "true"})
    yield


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


def _submit_web(client, name, submitter="fan1", filename=None, data_bytes=None):
    page = client.get("/submit")
    return client.post("/submit", data={
        "csrf": _csrf_from(page.text), "name": name, "submitter": submitter,
        "description": "d", "visibility": "public"},
        files={"file": (filename or f"{name}.mp3",
                        data_bytes if data_bytes is not None else tone_bytes(seconds=2),
                        "audio/mpeg")})


def _row_by_name(name):
    from app.database import get_conn
    with get_conn() as conn:
        row = conn.execute("SELECT * FROM submissions WHERE name = ?", (name,)).fetchone()
    return dict(row) if row is not None else None


def _wait_row(name, want_statuses, timeout=30):
    deadline = time.time() + timeout
    last = None
    while time.time() < deadline:
        last = _row_by_name(name)
        if last is not None and last["status"] in want_statuses:
            return last
        time.sleep(0.1)
    raise AssertionError(f"{name} did not reach {want_statuses}; last={last}")


# ---------------------------------------------------------------------------
# max_name_length (default 20, adjustable)
# ---------------------------------------------------------------------------
def test_max_name_length_default_and_validation(data_dir):
    from app.config import get_all, get_setting, set_settings
    from app.processing import validate_submission

    assert get_setting("max_name_length") == "20"
    settings = get_all()
    errs = validate_submission("a" * 21, "fan", "d", "public", "x.mp3", 1000, settings)
    assert any("1–20" in e for e in errs), errs
    assert validate_submission("a" * 20, "fan", "d", "public", "x.mp3", 1000, settings) == []
    set_settings({"max_name_length": "30"})
    settings = get_all()
    assert validate_submission("a" * 25, "fan", "d", "public", "x.mp3", 1000, settings) == []
    errs = validate_submission("a" * 31, "fan", "d", "public", "x.mp3", 1000, settings)
    assert any("1–30" in e for e in errs), errs


def test_max_name_length_on_submit_page_and_rejection(data_dir):
    from fastapi.testclient import TestClient

    from app.config import set_settings
    from app.main import app

    set_settings({"max_name_length": "20"})
    with TestClient(app, follow_redirects=False) as client:
        page = client.get("/submit").text
        assert 'maxlength="20"' in page
        resp = _submit_web(client, "a" * 21)
        assert resp.status_code == 200
    row = _wait_row("a" * 21, ("error",))
    assert "1–20" in (row["error"] or "")


def test_max_name_length_api_cap(data_dir):
    from fastapi.testclient import TestClient

    from app.config import set_settings
    from app.main import app

    set_settings({"remote_api_enabled": "true", "remote_api_token": "tok",
                  "max_name_length": "20"})
    with TestClient(app, follow_redirects=False) as client:
        resp = client.post("/api/jobs", data={
            "name": "a" * 21, "twitch_username": "fan", "description": "d",
            "visibility": "public", "external_id": "nl-1"},
            headers={"Authorization": "Bearer tok"},
            files={"file": ("f.mp3", tone_bytes(seconds=2), "audio/mpeg")})
        assert resp.status_code == 400
        assert "max 20" in resp.text


# ---------------------------------------------------------------------------
# Backup sounds: held out of queue, auto-promote on error, manual on reject
# ---------------------------------------------------------------------------
def test_second_submission_held_as_backup(data_dir):
    from fastapi.testclient import TestClient

    from app.main import app
    from app.processing import get_submissions

    with TestClient(app, follow_redirects=False) as client:
        _submit_web(client, "primary-one", submitter="fan1")
        wait_for_status("primary-one")
        _submit_web(client, "backup-one", submitter="fan1")
        backup = _wait_row("backup-one", ("backup", "error"))
        assert backup["is_backup"] == 1 and backup["status"] == "backup"
        # A different user's first submission is a primary.
        _submit_web(client, "other-primary", submitter="fan2")
        other = wait_for_status("other-primary")
        assert other["is_backup"] == 0
    pending_names = {r["name"] for r in get_submissions(status="pending")}
    assert "primary-one" in pending_names and "backup-one" not in pending_names


def test_backup_auto_promoted_when_primary_processing_fails(data_dir, monkeypatch):
    from fastapi.testclient import TestClient

    from app import processing
    from app.main import app

    real_run = processing._run_pipeline

    def fake_run(filename, data, settings):
        if filename == "bad.mp3":
            return {"ok": False, "error": "simulated decode failure",
                    "duration_seconds": None, "loudness_lufs": None,
                    "output_format": "mp3", "processed_bytes": b""}
        return real_run(filename, data, settings)

    monkeypatch.setattr(processing, "_run_pipeline", fake_run)
    with TestClient(app, follow_redirects=False) as client:
        _submit_web(client, "doomed-primary", submitter="fan9", filename="bad.mp3")
        _submit_web(client, "saved-backup", submitter="fan9", filename="good.mp3")
        promoted = _wait_row("saved-backup", ("pending",), timeout=60)
        assert promoted["is_backup"] == 0  # promoted into the review queue
    assert _row_by_name("doomed-primary")["status"] == "error"


def test_backup_manual_promote_after_rejection(data_dir):
    from fastapi.testclient import TestClient

    from app.main import app

    with TestClient(app, follow_redirects=False) as client:
        _submit_web(client, "rej-primary", submitter="fan3")
        primary = wait_for_status("rej-primary")
        _submit_web(client, "rej-backup", submitter="fan3")
        _wait_row("rej-backup", ("backup",))

        _admin_login(client)
        dash = client.get("/admin").text
        resp = client.post("/admin/review", data={
            "csrf": _csrf_from(dash), "submission_id": str(primary["id"]),
            "action": "reject", "note": "not suitable"})
        assert resp.status_code == 303
        assert _row_by_name("rej-primary")["status"] == "rejected"
        # Backup is still held until an admin promotes it.
        assert _row_by_name("rej-backup")["status"] == "backup"

        resp = client.post("/admin/promote-backup", data={
            "csrf": _csrf_from(dash), "submission_id": str(primary["id"])})
        assert resp.status_code == 303
        promoted = _row_by_name("rej-backup")
        assert promoted["status"] == "pending" and promoted["is_backup"] == 0


# ---------------------------------------------------------------------------
# Rejection notices are tied to Twitch sign-in
# ---------------------------------------------------------------------------
def test_rejection_notice_requires_twitch_signin(data_dir):
    from fastapi.testclient import TestClient

    from app import processing
    from app.config import set_settings
    from app.database import get_conn
    from app.main import app
    from app.twitch import cookie_value

    secret = "notice-secret"
    set_settings({"twitch_client_secret": secret, "auth_mode": "typed"})
    row = processing.process_submission(
        name="notice-sound", submitter="ViewerOne", description="d",
        visibility="public", filename="n.mp3", data=tone_bytes(seconds=2),
        settings=None, background=False)
    with get_conn() as conn:
        conn.execute(
            "UPDATE submissions SET status='rejected', review_note='too loud' WHERE id=?",
            (row["id"],))

    with TestClient(app, follow_redirects=False) as client:
        # Old submitter-cookie path no longer triggers the popup.
        client.cookies.set("soundtst_submitter", "ViewerOne")
        page = client.get("/submit").text
        assert "too loud" not in page
        # Signed-in Twitch viewer gets the popup.
        client.cookies.set("soundtst_twitch_user", cookie_value("ViewerOne", secret))
        page = client.get("/submit").text
        assert "too loud" in page and "didn't pass review" in page


# ---------------------------------------------------------------------------
# FAQ: no closed-window section, Discord only when the bot is enabled
# ---------------------------------------------------------------------------
def test_faq_closed_section_gone_and_discord_conditional(data_dir):
    from fastapi.testclient import TestClient

    from app.config import set_settings
    from app.main import app

    with TestClient(app, follow_redirects=False) as client:
        faq = client.get("/faq").text
        assert "When are submissions open?" not in faq
        assert "Discord" not in faq
        assert "CITB" not in faq
        # Rejection bullet now describes Twitch-sign-in notices.
        assert "signed in with Twitch" in faq

        set_settings({"submissions_open": "false", "discord_bot_enabled": "false"})
        closed_page = client.get("/submit").text
        assert "Discord" not in closed_page
        set_settings({"discord_bot_enabled": "true"})
        closed_page = client.get("/submit").text
        assert "Discord DMs" in closed_page


# ---------------------------------------------------------------------------
# Final decisions: OAuth default + guard, backups toggle, promote-on-delete,
# identity is the Twitch username on every surface
# ---------------------------------------------------------------------------
def test_typed_identity_is_the_default_without_credentials_guard(data_dir):
    from app.config import DEFAULTS, get_all, validate_settings

    assert DEFAULTS["auth_mode"] == "typed"  # Lite default: classic typed Twitch username
    assert DEFAULTS["twitch_auth_required"] == "false"
    current = get_all()  # conftest seeds typed mode + no Twitch creds
    # Missing credentials are warning-only, never a validation block.
    assert validate_settings({"auth_mode": "twitch_oauth"}, current) == ""
    assert validate_settings(
        {"auth_mode": "twitch_oauth", "twitch_client_id": "cid",
         "twitch_client_secret": "sec"}, current) == ""


def test_backups_disabled_toggle(data_dir):
    from fastapi.testclient import TestClient

    from app.config import set_settings
    from app.main import app

    set_settings({"backups_enabled": "false"})
    with TestClient(app, follow_redirects=False) as client:
        _submit_web(client, "nb-one", submitter="fan5")
        wait_for_status("nb-one")
        _submit_web(client, "nb-two", submitter="fan5")
        second = wait_for_status("nb-two")
    assert second["is_backup"] == 0  # feature off: everything is a primary


def test_promote_on_delete_setting(data_dir):
    from app import processing
    from app.config import get_all, set_settings
    from app.database import get_conn

    def _pair(user, prefix):
        primary = processing.process_submission(
            name=f"{prefix}-primary", submitter=user, description="d",
            visibility="public", filename="a.mp3", data=tone_bytes(seconds=2),
            settings=get_all(), background=False)
        backup = processing.process_submission(
            name=f"{prefix}-backup", submitter=user, description="d",
            visibility="public", filename="b.mp3", data=tone_bytes(seconds=2),
            settings=get_all(), background=False)
        assert backup["is_backup"] == 1 and backup["status"] == "backup"
        with get_conn() as conn:
            conn.execute("UPDATE submissions SET status='approved' WHERE id=?",
                         (primary["id"],))
        return primary, backup

    # Default (off): deleting the approved primary leaves the backup held.
    primary, backup = _pair("fan6", "deloff")
    processing.delete_submission(primary["id"])
    assert _row_by_name("deloff-backup")["status"] == "backup"

    # On: the earliest waiting backup is promoted into the review queue.
    set_settings({"backup_promote_on_delete": "true"})
    primary, backup = _pair("fan7", "delon")
    processing.delete_submission(primary["id"])
    promoted = _row_by_name("delon-backup")
    assert promoted["status"] == "pending" and promoted["is_backup"] == 0


def test_identity_is_twitch_username_across_discord_ids(data_dir):
    from fastapi.testclient import TestClient

    from app.config import set_settings
    from app.main import app

    set_settings({"discord_bot_enabled": "true", "discord_api_token": "dtok",
                  "discord_cooldown_seconds": "0", "discord_max_pending": "50"})
    headers = {"X-SpeedOfSound-API-Token": "dtok"}
    with TestClient(app, follow_redirects=False) as client:
        def bot_submit(name, discord_id):
            return client.post("/api/bot/submit", data={
                "name": name, "twitch_username": "SameName", "description": "",
                "visibility": "public", "discord_id": discord_id},
                headers=headers,
                files={"file": ("s.mp3", tone_bytes(seconds=2), "audio/mpeg")})

        assert bot_submit("disc-one", "111").status_code == 200
        wait_for_status("disc-one")
        assert bot_submit("disc-two", "222").status_code == 200
        second = _wait_row("disc-two", ("backup", "pending", "error"))
        # Same Twitch account via a different Discord ID: still a backup.
        assert second["is_backup"] == 1


def test_root_redirects_to_admin_login(data_dir):
    """Lite edition: the front door is the admin login, not a submit page."""
    from fastapi.testclient import TestClient

    from app.main import app

    with TestClient(app, follow_redirects=False) as client:
        resp = client.get("/")
        assert resp.status_code == 303
        assert resp.headers.get("location") == "/admin/login"
        landed = client.get("/", follow_redirects=True)
        assert landed.status_code == 200
        assert "admin" in landed.text.lower()


def test_submit_page_shows_form_with_inline_signin(data_dir):
    """Twitch-required mode no longer walls off the submit page: the form
    renders in full with a sign-in prompt, and only the actual submission
    is gated on sign-in."""
    from fastapi.testclient import TestClient

    from app.config import set_settings
    from app.main import app
    from app.twitch import cookie_value

    secret = "page-secret"
    set_settings({"auth_mode": "twitch_oauth", "twitch_client_secret": secret,
                  "twitch_auth_required": "true", "submissions_open": "true"})
    with TestClient(app, follow_redirects=False) as client:
        page = client.get("/submit")
        assert page.status_code == 200
        body = page.text
        # Full form present (not replaced by a sign-in wall)…
        assert 'name="submitter"' in body
        assert 'name="file"' in body or 'type="file"' in body
        assert "Submit sound" in body
        # …with the sign-in button at the bottom of the form (no top card).
        assert "/auth/twitch/login" in body
        assert "Sign in with Twitch" in body
        assert "Fill in the form below freely" not in body
        assert body.index("/auth/twitch/login") > body.index('name="description"')

        # Submitting while signed out is refused, with guidance back.
        resp = client.post("/submit", data={
            "csrf": _csrf_from(body), "name": "anon-try", "submitter": "anon",
            "description": "d", "visibility": "public"},
            files={"file": ("a.mp3", tone_bytes(seconds=1), "audio/mpeg")})
        assert "Please sign in with Twitch" in resp.text

        # Require off: no button and no gate, even in OAuth mode (uploads testable).
        set_settings({"twitch_auth_required": "false"})
        assert "/auth/twitch/login" not in client.get("/submit").text

        # Signed in: prompt gone, identity chip shown.
        client.cookies.set("soundtst_twitch_user", cookie_value("ViewerOne", secret))
        body = client.get("/submit").text
        assert "Submitting as <strong>" in body and "viewerone" in body
        assert "/auth/twitch/login" not in body


def test_header_branding_toggle(data_dir):
    from fastapi.testclient import TestClient

    from app.config import set_settings
    from app.main import app

    set_settings({"show_header_branding": "true"})
    with TestClient(app, follow_redirects=False) as client:
        assert 'class="brand"' in client.get("/submit").text
        set_settings({"show_header_branding": "false"})
        assert 'class="brand"' not in client.get("/submit").text
