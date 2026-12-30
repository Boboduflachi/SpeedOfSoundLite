"""Hardening regressions: one-live-primary invariant, intake race,
stranded-backup recovery, review/trigger guards, settings coercion, and
numeric-setting hardening."""
import re
import threading
import time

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


def _row_by_name(name):
    from app import processing

    for r in processing.get_submissions():
        if r["name"] == name:
            return r
    raise AssertionError(f"no submission named {name}")


def _sync(user, name, **kw):
    from app import processing
    from app.config import get_all

    return processing.process_submission(
        name=name, submitter=user, description="d", visibility="public",
        filename="a.mp3", data=tone_bytes(seconds=2),
        settings=get_all(), background=False, **kw)


@pytest.fixture(autouse=True)
def _backups_on(data_dir):
    from app.config import set_settings

    set_settings({"backups_enabled": "true"})
    yield


def _live_primaries(user):
    from app import processing

    return [r for r in processing.get_submissions()
            if (r.get("submitter") or "").lower() == user.lower()
            and not r.get("is_backup")
            and r["status"] in ("processing", "pending", "approved")]


def _trio(user, prefix):
    return [_sync(user, f"{prefix}-{i}") for i in range(3)]


def _set_status(row_id, status):
    from app.database import get_conn

    with get_conn() as conn:
        conn.execute("UPDATE submissions SET status=? WHERE id=?", (status, row_id))


# ---------------------------------------------------------------------------
# One live primary per viewer — every path that creates one is guarded
# ---------------------------------------------------------------------------
def test_double_promote_refused(data_dir):
    from app import processing

    primary, b1, b2 = _trio("fan1", "dp")
    _set_status(primary["id"], "rejected")
    key = processing.user_key_for_row(primary)
    first = processing.promote_earliest_backup(key)
    second = processing.promote_earliest_backup(key)
    assert first["name"] == "dp-1"
    assert second is None  # a live primary already exists
    assert [r["name"] for r in _live_primaries("fan1")] == ["dp-1"]
    assert _row_by_name("dp-2")["status"] == "backup"


def test_retry_refused_after_backup_promoted(data_dir):
    from fastapi.testclient import TestClient

    from app import processing
    from app.main import app

    primary, b1, b2 = _trio("fan2", "rt")
    _set_status(primary["id"], "error")
    processing.promote_earliest_backup(processing.user_key_for_row(primary))
    assert _row_by_name("rt-1")["status"] == "pending"

    with TestClient(app, follow_redirects=False):
        with pytest.raises(ValueError, match="already has a sound"):
            processing.retry_submission(primary["id"])

    # Normal retry (no promoted backup in the way) still works.
    other = _sync("fan3", "rt-other")
    _set_status(other["id"], "error")
    with TestClient(app, follow_redirects=False):
        processing.retry_submission(other["id"])
        for _ in range(60):
            if processing.get_submission(other["id"])["status"] == "pending":
                break
            time.sleep(0.25)
    assert processing.get_submission(other["id"])["status"] == "pending"


def test_concurrent_submissions_yield_one_primary(data_dir):
    from app.config import get_all

    barrier = threading.Barrier(4)
    results = []

    def submit(i):
        from app import processing

        barrier.wait()
        row = processing.process_submission(
            name=f"race-{i}", submitter="racer", description="d",
            visibility="public", filename="a.mp3", data=tone_bytes(seconds=1),
            settings=get_all(), background=False)
        results.append(row)

    threads = [threading.Thread(target=submit, args=(i,)) for i in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=60)

    primaries = [r for r in results if not r["is_backup"]]
    assert len(primaries) == 1
    assert len(_live_primaries("racer")) == 1


# ---------------------------------------------------------------------------
# Stranded backups stay recoverable from the dashboard
# ---------------------------------------------------------------------------
def test_stranded_backup_promotable_from_dashboard(data_dir):
    from fastapi.testclient import TestClient

    from app import processing
    from app.main import app

    primary, b1, b2 = _trio("fan4", "sb")
    _set_status(primary["id"], "approved")
    processing.delete_submission(primary["id"])  # promote-on-delete is off
    assert _row_by_name("sb-1")["status"] == "backup"

    with TestClient(app, follow_redirects=False) as client:
        _admin_login(client)
        dash = client.get("/admin/submissions").text
        assert 'action="/admin/promote-backup"' in dash
        resp = client.post("/admin/promote-backup", data={
            "csrf": _csrf_from(dash), "submission_id": str(b1["id"])})
        assert resp.status_code == 303

    promoted = _row_by_name("sb-1")
    assert promoted["status"] == "pending" and promoted["is_backup"] == 0
    assert len(_live_primaries("fan4")) == 1


# ---------------------------------------------------------------------------
# Review guards and the trigger-word cap
# ---------------------------------------------------------------------------
def test_review_approve_on_backup_refused(data_dir):
    from app import processing

    primary, b1, b2 = _trio("fan5", "rb")
    with pytest.raises(ValueError, match="outside the review queue"):
        processing.review(b1["id"], "approve", "", "admin")
    assert _row_by_name("rb-1")["status"] == "backup"
    # Rejecting a held backup remains allowed housekeeping.
    out = processing.review(b1["id"], "reject", "not viable", "admin")
    assert out["status"] == "rejected"


def test_trigger_word_respects_max_name_length(data_dir):
    from app import processing
    from app.config import set_settings

    row = _sync("fan6", "trig-a")
    with pytest.raises(ValueError, match="1–20"):
        processing.review(row["id"], "approve", "", "admin", command="x" * 25)
    assert _row_by_name("trig-a")["status"] == "pending"

    set_settings({"max_name_length": "30"})
    out = processing.review(row["id"], "approve", "", "admin", command="x" * 25)
    assert out["status"] == "approved" and out["command"] == "x" * 25


# ---------------------------------------------------------------------------
# Settings save coercion + corrupt-numeric hardening
# ---------------------------------------------------------------------------
def test_settings_save_coercion(data_dir):
    from fastapi.testclient import TestClient

    from app.config import get_all
    from app.main import app

    with TestClient(app, follow_redirects=False) as client:
        _admin_login(client)
        tok = _csrf_from(client.get("/admin/settings").text)
        client.post("/admin/settings", data={"csrf": tok, "backups_enabled": "banana"})
        assert get_all()["backups_enabled"] == "false"
        client.post("/admin/settings", data={"csrf": tok, "backups_enabled": "true"})
        assert get_all()["backups_enabled"] == "true"
        resp = client.post("/admin/settings", data={"csrf": tok, "max_name_length": "abc"})
        assert "err=" in resp.headers.get("location", "")
        assert get_all()["max_name_length"] == "20"


def test_login_with_corrupt_numeric_settings(data_dir):
    from fastapi.testclient import TestClient

    from app.config import set_settings
    from app.main import app

    set_settings({"login_max_attempts": "abc", "session_ttl_days": "xyz",
                  "login_lockout_minutes": "!"})
    with TestClient(app, follow_redirects=False) as client:
        page = client.get("/admin/login")
        resp = client.post("/admin/login", data={
            "csrf": _csrf_from(page.text), "username": "admin", "password": "wrong"})
        assert resp.status_code == 303  # handled, not a 500
        page = client.get("/admin/login")
        resp = client.post("/admin/login", data={
            "csrf": _csrf_from(page.text), "username": "admin",
            "password": "Str0ng!Passw0rd"})
        assert resp.status_code == 303
        assert resp.headers.get("location", "").startswith("/admin")


# ---------------------------------------------------------------------------
# Discord pending cap counts held backups
# ---------------------------------------------------------------------------
def test_discord_cap_counts_backups(data_dir):
    from fastapi.testclient import TestClient

    from app.config import set_settings
    from app.main import app

    set_settings({"discord_bot_enabled": "true", "discord_api_token": "dtok",
                  "discord_cooldown_seconds": "0", "discord_max_pending": "1"})
    headers = {"X-SpeedOfSound-API-Token": "dtok"}

    def bot_submit(name):
        return client.post("/api/bot/submit", data={
            "name": name, "twitch_username": "Flooder", "description": "",
            "visibility": "public", "discord_id": "4242"},
            headers=headers,
            files={"file": ("s.mp3", tone_bytes(seconds=1), "audio/mpeg")})

    with TestClient(app, follow_redirects=False) as client:
        assert bot_submit("cap-first").status_code == 200
        wait_for_status("cap-first")
        _set_status(_row_by_name("cap-first")["id"], "approved")
        assert bot_submit("cap-backup").status_code == 200
        wait_for_status("cap-backup", want=("backup",))
        # One backup already waits and the cap is 1: the next is refused.
        assert bot_submit("cap-one-too-many").status_code == 429
