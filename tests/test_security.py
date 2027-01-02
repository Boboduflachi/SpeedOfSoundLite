"""Security/abuse pass regressions: setup takeover, token throttling,
private-feed leakage, per-viewer flood cap, logout CSRF, upload-size gate,
header-first duration probe, and worker-failure row marking."""
import re

import pytest

from conftest import tone_bytes, wait_for_status


def _csrf_from(html: str) -> str:
    m = re.search(r'name="csrf" value="([^"]+)"', html)
    assert m, "csrf token not found in page"
    return m.group(1)


def _login(client, username="admin", password="Str0ng!Passw0rd"):
    page = client.get("/admin/login")
    return client.post("/admin/login", data={
        "csrf": _csrf_from(page.text), "username": username, "password": password})


def _admin_usernames():
    from app.database import get_conn

    with get_conn() as conn:
        return [r[0] for r in conn.execute("SELECT username FROM admins ORDER BY id")]


def _sync(user, name, **kw):
    from app import processing
    from app.config import get_all

    kw.setdefault("description", "d")
    kw.setdefault("visibility", "public")
    return processing.process_submission(
        name=name, submitter=user,
        filename="a.mp3", data=tone_bytes(seconds=2),
        settings=get_all(), background=False, **kw)


# ---------------------------------------------------------------------------
# /admin/setup must never mint or reset admin accounts once one exists
# ---------------------------------------------------------------------------
def test_create_admin_refuses_second_account(data_dir):
    from app.auth import create_admin

    create_admin("admin", "Str0ng!Passw0rd")
    with pytest.raises(ValueError):
        create_admin("second", "An0ther!Passw0rd")
    with pytest.raises(ValueError):
        create_admin("admin", "R3set!Passw0rdxx")
    assert _admin_usernames() == ["admin"]


def test_setup_post_cannot_take_over_existing_admin(data_dir):
    from fastapi.testclient import TestClient

    from app.main import app

    with TestClient(app, follow_redirects=False) as client:
        assert _login(client).status_code == 303  # legit login works first

    # Unauthenticated attacker: harvest a CSRF cookie from a public page and
    # try to (a) reset the real admin's password and (b) mint a new account.
    with TestClient(app, follow_redirects=False) as attacker:
        attacker.get("/faq")
        tok = attacker.cookies.get("soundtst_csrf")
        assert tok
        r = attacker.post("/admin/setup", data={
            "csrf": tok, "username": "admin", "password": "AttackerPass1!"})
        assert r.status_code == 303
        r = attacker.post("/admin/setup", data={
            "csrf": tok, "username": "attacker", "password": "AttackerPass1!"})
        assert r.status_code == 303

    assert _admin_usernames() == ["admin"]
    with TestClient(app, follow_redirects=False) as client:
        assert _login(client, password="AttackerPass1!").headers.get("location", "").find("err=") >= 0
        assert _login(client).headers.get("location") == "/admin/start"


def test_setup_post_works_when_no_admin_exists(data_dir):
    from fastapi.testclient import TestClient

    from app.database import get_conn
    from app.main import app

    with TestClient(app, follow_redirects=False) as client:
        with get_conn() as conn:
            conn.execute("DELETE FROM admins")
        assert _admin_usernames() == []
        client.get("/faq")
        tok = client.cookies.get("soundtst_csrf")
        r = client.post("/admin/setup", data={
            "csrf": tok, "username": "admin", "password": "Str0ng!Passw0rd"})
        assert r.status_code == 303
        assert _admin_usernames() == ["admin"]
        assert _login(client).headers.get("location") == "/admin/start"


# ---------------------------------------------------------------------------
# Unauthenticated feed must not leak private sounds' descriptions
# ---------------------------------------------------------------------------
def test_public_feed_blanks_private_descriptions(data_dir):
    from fastapi.testclient import TestClient

    from app.database import get_conn
    from app.main import app

    priv = _sync("fan", "feed-priv", description="my secret words", visibility="private")
    pub = _sync("fan2", "feed-pub", description="public words", visibility="public")
    with get_conn() as conn:
        conn.execute("UPDATE submissions SET status='approved' WHERE id IN (?, ?)",
                     (priv["id"], pub["id"]))

    with TestClient(app, follow_redirects=False) as client:
        sounds = {s["name"]: s for s in client.get("/api/sounds.json").json()["sounds"]}
    assert sounds["feed-priv"]["description"] == ""
    assert sounds["feed-priv"]["file_url"] == ""
    assert sounds["feed-pub"]["description"] == "public words"
    assert sounds["feed-pub"]["file_url"]


# ---------------------------------------------------------------------------
# API token brute-force throttling
# ---------------------------------------------------------------------------
def test_api_token_throttling(data_dir):
    from fastapi.testclient import TestClient

    from app.config import set_settings
    from app.main import app

    set_settings({"discord_bot_enabled": "true", "discord_api_token": "RealToken1234567890"})
    good = {"X-SpeedOfSound-API-Token": "RealToken1234567890"}
    bad = {"X-SpeedOfSound-API-Token": "guess"}
    with TestClient(app, follow_redirects=False) as client:
        assert client.get("/api/bot/status", headers=good).status_code == 200
        for _ in range(35):
            assert client.get("/api/bot/status", headers=bad).status_code == 401
        # Budget burned: even the correct token is refused from this IP now.
        assert client.get("/api/bot/status", headers=good).status_code == 401


# ---------------------------------------------------------------------------
# Per-viewer live cap (web flood bound)
# ---------------------------------------------------------------------------
def test_max_live_per_user_cap(data_dir):
    from fastapi.testclient import TestClient

    from app import processing
    from app.config import set_settings
    from app.main import app

    set_settings({"backups_enabled": "true", "max_live_per_user": "3"})
    for i in range(3):
        _sync("spammer", f"cap-{i}")
    with pytest.raises(ValueError, match="sounds waiting"):
        _sync("spammer", "cap-3")
    assert len([r for r in processing.get_submissions()
                if r["submitter"] == "spammer"]) == 3  # nothing extra stored

    with TestClient(app, follow_redirects=False) as client:
        page = client.get("/submit")
        r = client.post("/submit", data={
            "csrf": _csrf_from(page.text), "name": "cap-web", "submitter": "spammer",
            "description": "d", "visibility": "public"},
            files={"file": ("a.mp3", tone_bytes(seconds=1), "audio/mpeg")})
        assert "sounds waiting" in r.text

    set_settings({"max_live_per_user": "0"})  # 0 = unlimited
    _sync("spammer", "cap-3")
    assert len([r for r in processing.get_submissions()
                if r["submitter"] == "spammer"]) == 4


# ---------------------------------------------------------------------------
# Logout requires the session CSRF token
# ---------------------------------------------------------------------------
def test_logout_requires_csrf(data_dir):
    from fastapi.testclient import TestClient

    from app.main import app

    with TestClient(app, follow_redirects=False) as client:
        _login(client)
        r = client.post("/admin/logout", data={"csrf": "wrong-token"})
        assert r.headers.get("location") == "/admin"
        assert client.get("/admin").status_code == 200  # still signed in
        dash = client.get("/admin").text
        r = client.post("/admin/logout", data={"csrf": _csrf_from(dash)})
        assert r.headers.get("location") == "/admin/login"
        assert client.get("/admin").status_code == 303


# ---------------------------------------------------------------------------
# Content-Length gate on intake endpoints
# ---------------------------------------------------------------------------
def test_upload_size_middleware(data_dir):
    import asyncio

    from starlette.requests import Request
    from starlette.responses import PlainTextResponse

    from app.main import upload_size_middleware

    async def call_next(_request):
        return PlainTextResponse("ok")

    def run(path, length):
        scope = {"type": "http", "method": "POST", "path": path,
                 "headers": [(b"content-length", str(length).encode())],
                 "query_string": b""}
        return asyncio.run(upload_size_middleware(Request(scope), call_next)).status_code

    assert run("/submit", 999_999_999) == 413
    assert run("/api/jobs", 999_999_999) == 413
    assert run("/submit", 1000) == 200
    assert run("/faq", 999_999_999) == 200  # non-intake paths untouched


# ---------------------------------------------------------------------------
# Header-first duration probe (engine)
# ---------------------------------------------------------------------------
def test_probe_duration_values(data_dir, tmp_path):
    from soundpipeline.engine import probe_duration

    from conftest import make_audio

    for seconds in (3, 65):
        tone = tmp_path / f"tone{seconds}.mp3"
        make_audio(str(tone), seconds=seconds)
        got = probe_duration(str(tone))
        assert got is not None and abs(got - seconds) <= 2.5


# ---------------------------------------------------------------------------
# A dying worker job lands as an error row, not a forever-processing icon
# ---------------------------------------------------------------------------
def test_worker_failure_marks_row_error(data_dir, monkeypatch):
    import time

    from fastapi.testclient import TestClient

    from app import processing
    from app.database import get_conn
    from app.main import app

    row = _sync("fan", "worker-die")
    with get_conn() as conn:
        conn.execute("UPDATE submissions SET status='processing' WHERE id=?", (row["id"],))

    def boom(_submission_id):
        raise RuntimeError("simulated catastrophic failure")

    monkeypatch.setattr(processing, "_process_queued", boom)
    with TestClient(app, follow_redirects=False):
        processing.enqueue_submission(row["id"])
        for _ in range(40):
            current = processing.get_submission(row["id"])
            if current["status"] == "error":
                break
            time.sleep(0.25)
    assert current["status"] == "error"
    assert "interrupted" in (current.get("error") or "")


# ---------------------------------------------------------------------------
# Settings saves must not be held hostage by the OAuth credential guard
# ---------------------------------------------------------------------------
def test_settings_save_allowed_when_oauth_is_already_stored(data_dir):
    from fastapi.testclient import TestClient

    from app.config import get_all, set_settings
    from app.main import app

    # Fresh-install state: OAuth is the stored mode, credentials blank.
    set_settings({"auth_mode": "twitch_oauth", "twitch_client_id": "",
                  "twitch_client_secret": ""})
    with TestClient(app, follow_redirects=False) as client:
        _login(client)
        tok = _csrf_from(client.get("/admin/settings").text)
        resp = client.post("/admin/settings",
                           data={"csrf": tok, "max_name_length": "25"})
        assert resp.status_code == 303
        assert "Settings+saved" in resp.headers.get("location", "")
        assert get_all()["max_name_length"] == "25"


def test_settings_save_allows_switch_into_oauth_without_credentials(data_dir):
    from fastapi.testclient import TestClient

    from app.config import get_all, set_settings
    from app.main import app

    set_settings({"auth_mode": "typed"})  # conftest seed; explicit for clarity
    with TestClient(app, follow_redirects=False) as client:
        _login(client)
        tok = _csrf_from(client.get("/admin/settings").text)
        # Missing Twitch credentials must never block the save (warning only).
        resp = client.post("/admin/settings",
                           data={"csrf": tok, "auth_mode": "twitch_oauth"})
        assert resp.status_code == 303
        assert "Settings+saved" in resp.headers.get("location", "")
        assert get_all()["auth_mode"] == "twitch_oauth"
        # Supplying credentials in a later save also works.
        resp = client.post("/admin/settings", data={
            "csrf": tok, "auth_mode": "twitch_oauth",
            "twitch_client_id": "cid", "twitch_client_secret": "sec"})
        assert "Settings+saved" in resp.headers.get("location", "")
        assert get_all()["auth_mode"] == "twitch_oauth"


def test_settings_page_renders_one_section_at_a_time(data_dir):
    from fastapi.testclient import TestClient

    from app.config import get_all, set_settings
    from app.main import app

    with TestClient(app, follow_redirects=False) as client:
        _login(client)
        audio = client.get("/admin/settings?section=audio").text
        assert 'id="loudness_lufs"' in audio
        assert 'id="twitch_client_id"' not in audio
        set_settings({"twitch_auth_required": "true"})  # conftest seeds it off
        subs = client.get("/admin/settings?section=submissions").text
        # Intake moved into Submissions; Twitch identity fields did not.
        assert 'id="intake_upload_enabled"' in subs
        assert 'id="intake_url_hosts"' in subs
        assert 'id="twitch_client_id"' not in subs
        assert 'id="loudness_lufs"' not in subs
        # Require toggle lives on Submissions, with a jump link to the
        # credential fields on Remote & identity (visible while enabled,
        # so no hiding style is rendered here).
        assert 'id="twitch_auth_required"' in subs
        assert 'id="twitch-creds-link" class="twitch-creds-link" href="/admin/settings?section=remote#twitch_client_id">' in subs
        remote = client.get("/admin/settings?section=remote").text
        assert 'id="twitch_client_id"' in remote
        assert 'id="auth_mode"' in remote
        assert 'id="twitch_auth_required"' not in remote
        discord = client.get("/admin/settings?section=discord").text
        assert 'id="discord_api_token"' in discord
        assert 'id="bot_index_path"' not in discord
        bots = client.get("/admin/settings?section=bots").text
        assert 'id="bot_index_path"' in bots
        assert 'id="discord_api_token"' not in bots
        general = client.get("/admin/settings").text
        assert 'id="show_header_branding"' in general
        # Saving the toggle from Submissions persists and hides the link.
        resp = client.post("/admin/settings", data={
            "csrf": _csrf_from(subs), "settings_section": "submissions",
            "twitch_auth_required": "false", "submissions_open": "true"})
        assert resp.status_code == 303
        assert "&msg=Settings+saved" in resp.headers.get("location", "")
        assert get_all()["twitch_auth_required"] == "false"
        subs_off = client.get("/admin/settings?section=submissions").text
        assert 'href="/admin/settings?section=remote#twitch_client_id" style="display:none;"' in subs_off


def test_admin_review_and_all_submissions_are_separate_pages(data_dir):
    from fastapi.testclient import TestClient

    from app.main import app

    with TestClient(app, follow_redirects=False) as client:
        _login(client)
        review = client.get("/admin").text
        assert "Pending review" in review
        assert "all-submissions-table" not in review
        everything = client.get("/admin/submissions").text
        assert "all-submissions-table" in everything
        assert "Pending review" not in everything
