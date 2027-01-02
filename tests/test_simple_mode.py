"""Simple/Advanced mode switch: per-account landing mode, guided Simple
front door, and the Advanced dashboard/editor left exactly as they were."""
import re

import pytest

PRIMARY_PW = "Str0ng!Passw0rd"
HELPER_PW = "H3lper!Passw0rd"


def _csrf_from(html: str) -> str:
    m = re.search(r'name="csrf" value="([^"]+)"', html)
    assert m, "csrf token not found in page"
    return m.group(1)


def _login(client, username="admin", password=PRIMARY_PW):
    page = client.get("/admin/login")
    assert page.status_code == 200
    resp = client.post("/admin/login", data={
        "csrf": _csrf_from(page.text),
        "username": username,
        "password": password,
    })
    assert resp.status_code == 303
    return resp


def _accounts():
    from app.database import get_conn

    with get_conn() as conn:
        return [dict(r) for r in conn.execute(
            "SELECT * FROM admins ORDER BY id"
        ).fetchall()]


def test_ui_mode_defaults_and_per_account_switch(data_dir):
    from app import auth

    auth.create_admin("admin", PRIMARY_PW)
    helper_id = auth.create_account("helper", HELPER_PW)
    guided_id = auth.create_account("guided", HELPER_PW, ui_mode="simple")

    assert auth.ui_mode_of(auth.get_primary_admin()) == "advanced"
    assert auth.ui_mode_of(helper_id) == "advanced"
    assert auth.ui_mode_of(guided_id) == "simple"

    auth.set_ui_mode(helper_id, "simple")
    assert auth.ui_mode_of(helper_id) == "simple"
    assert auth.ui_mode_of(auth.get_primary_admin()) == "advanced"

    auth.set_ui_mode(helper_id, "advanced")
    assert auth.ui_mode_of(helper_id) == "advanced"

    with pytest.raises(ValueError):
        auth.set_ui_mode(helper_id, "banana")
    with pytest.raises(ValueError):
        auth.create_account("badmode", HELPER_PW, ui_mode="banana")


def test_init_db_migrates_legacy_mode_columns(data_dir):
    from app.database import get_conn, init_db

    # Pre-multi-login, pre-mode database shape.
    with get_conn() as conn:
        conn.execute("ALTER TABLE admins DROP COLUMN show_simple_guide")
        conn.execute("ALTER TABLE admins DROP COLUMN ui_mode")
        conn.execute("ALTER TABLE admins DROP COLUMN role")
        conn.execute(
            "INSERT INTO admins(username, password_hash, created_at) VALUES('legacy', 'x', 't')"
        )
        conn.execute(
            "INSERT INTO admins(username, password_hash, created_at) VALUES('second', 'y', 't')"
        )

    init_db()

    rows = _accounts()
    assert [r["role"] for r in rows] == ["admin", "user"]
    assert [r["ui_mode"] for r in rows] == ["advanced", "advanced"]
    assert [r["show_simple_guide"] for r in rows] == [1, 1]


def test_mode_switch_controls_login_landing_per_account(data_dir):
    from fastapi.testclient import TestClient

    from app import auth
    from app.main import app

    auth.create_admin("admin", PRIMARY_PW)
    auth.create_account("helper", HELPER_PW)

    with TestClient(app, follow_redirects=False) as primary:
        assert _login(primary).headers.get("location") == "/admin"
        dashboard = primary.get("/admin")
        assert 'href="/admin/simple"' in dashboard.text
        assert "Switch to Simple" in dashboard.text

    with TestClient(app, follow_redirects=False) as extra:
        assert _login(extra, "helper", HELPER_PW).headers.get("location") == "/admin"
        dashboard = extra.get("/admin")
        resp = extra.post("/admin/ui-mode", data={
            "csrf": _csrf_from(dashboard.text), "mode": "simple",
        })
        assert resp.status_code == 303
        assert resp.headers.get("location", "").startswith("/admin/simple?msg=")

    # Fresh logins: the extra lands in Simple, the primary still Advanced.
    with TestClient(app, follow_redirects=False) as extra:
        assert _login(extra, "helper", HELPER_PW).headers.get("location") == "/admin/simple"
        simple = extra.get("/admin/simple")
        assert simple.status_code == 200
        assert 'class="admin-shell simple-shell"' in simple.text
        assert "Switch to Advanced" in simple.text
        assert "No job loaded yet. Load a DB file to get started" in simple.text
        # Advanced remains directly reachable (preference is a landing
        # choice, not a lock-in), with its switch button offering Advanced.
        dashboard = extra.get("/admin")
        assert dashboard.status_code == 200
        assert "Switch to Advanced" in dashboard.text

    with TestClient(app, follow_redirects=False) as primary:
        assert _login(primary).headers.get("location") == "/admin"

    # Switching back persists for that account only.
    with TestClient(app, follow_redirects=False) as extra:
        _login(extra, "helper", HELPER_PW)
        simple = extra.get("/admin/simple")
        resp = extra.post("/admin/ui-mode", data={
            "csrf": _csrf_from(simple.text), "mode": "advanced",
        })
        assert resp.headers.get("location", "").startswith("/admin?msg=")
    with TestClient(app, follow_redirects=False) as extra:
        assert _login(extra, "helper", HELPER_PW).headers.get("location") == "/admin"


def test_primary_can_create_login_starting_in_simple_mode(data_dir):
    from fastapi.testclient import TestClient

    from app.main import app

    with TestClient(app, follow_redirects=False) as primary:
        _login(primary)
        page = primary.get("/admin/users")
        assert 'name="ui_mode"' in page.text
        resp = primary.post("/admin/users/create", data={
            "csrf": _csrf_from(page.text),
            "username": "guided",
            "password": HELPER_PW,
            "ui_mode": "simple",
        })
        assert resp.status_code == 303

    rows = {r["username"]: r for r in _accounts()}
    assert rows["guided"]["ui_mode"] == "simple"

    with TestClient(app, follow_redirects=False) as guided:
        assert _login(guided, "guided", HELPER_PW).headers.get("location") == "/admin/simple"


def test_simple_page_walkthrough_resume_and_fetch_stays_simple(data_dir):
    from fastapi.testclient import TestClient

    from app import auth, lite_import
    from app.database import get_conn
    from app.main import app

    auth.create_admin("admin", PRIMARY_PW)
    auth.create_account("helper", HELPER_PW, ui_mode="simple")
    import_id = lite_import.create_sample_import()

    with TestClient(app, follow_redirects=False) as extra:
        assert _login(extra, "helper", HELPER_PW).headers.get("location") == "/admin/simple"

        page = extra.get("/admin/simple")
        assert page.status_code == 200
        for label in (
            "Load your DB file",
            "Check the columns",
            "Fetch &amp; process the next sounds",
            "Review &amp; edit",
            "Download the finished DB",
            "Pick up where you left off",
            "0 of 7 sounds fetched",
            "complete editor unchanged",
            "Fetch next 5 sounds",
        ):
            assert label in page.text, label
        assert f'href="/admin/lite/{import_id}/export"' in page.text

        resp = extra.post("/admin/lite/fetch-next", data={
            "csrf": _csrf_from(page.text),
            "import_id": str(import_id),
            "next": "/admin/simple",
        })
        assert resp.status_code == 303
        assert resp.headers.get("location", "").startswith("/admin/simple?msg=")

        # Resume view: progress persisted, and the banner now points at
        # reviewing the waiting batch before fetching more.
        page = extra.get("/admin/simple")
        assert "5 of 7 sounds fetched" in page.text
        assert "sound(s) are waiting for you" in page.text
        assert "Review the sounds already waiting in Step 4 first" in page.text
        assert page.text.count("Do this next") >= 2

        # Fetch the remaining practice sounds from Simple; it stays there.
        resp = extra.post("/admin/lite/fetch-next", data={
            "csrf": _csrf_from(page.text),
            "import_id": str(import_id),
            "next": "/admin/simple",
        })
        assert resp.status_code == 303
        assert resp.headers.get("location", "").startswith("/admin/simple?msg=")
        page = extra.get("/admin/simple")
        assert "7 of 7 sounds fetched" in page.text
        assert "7 sound(s) are waiting for you" in page.text

        # Full editing is one click away and unchanged on the dashboard
        # (checked while sounds are still pending, as the editor lives
        # on the pending review cards).
        dashboard = extra.get("/admin")
        assert dashboard.status_code == 200
        assert "Filters" in dashboard.text
        assert "Dynamics" in dashboard.text
        assert "Recently processed" in dashboard.text

        # Simulate finishing the reviews (the review route itself is
        # covered elsewhere): Simple must now point at the download.
        with get_conn() as conn:
            conn.execute(
                "UPDATE submissions SET status='approved', reviewed_by='helper' WHERE status='pending'"
            )
        page = extra.get("/admin/simple")
        assert "has been fetched and reviewed. Download your finished DB file now" in page.text
        assert page.text.count("Do this next") >= 2


def test_simple_guide_preference_is_per_account(data_dir):
    from app import auth

    auth.create_admin("admin", PRIMARY_PW)
    helper_id = auth.create_account("helper", HELPER_PW, ui_mode="simple")

    assert auth.simple_guide_of(auth.get_primary_admin()) is True
    assert auth.simple_guide_of(helper_id) is True

    auth.set_simple_guide(helper_id, False)
    assert auth.simple_guide_of(helper_id) is False
    assert auth.simple_guide_of(auth.get_primary_admin()) is True

    auth.set_simple_guide(helper_id, True)
    assert auth.simple_guide_of(helper_id) is True


def test_simple_guide_banner_can_be_disabled_from_banner(data_dir):
    from fastapi.testclient import TestClient

    from app import auth
    from app.main import app

    auth.create_admin("admin", PRIMARY_PW)
    auth.create_account("helper", HELPER_PW, ui_mode="simple")

    with TestClient(app, follow_redirects=False) as extra:
        assert _login(extra, "helper", HELPER_PW).headers.get("location") == "/admin/simple"
        page = extra.get("/admin/simple")
        assert "simple-next-card" in page.text
        assert "Turn off “Do this next” for my login" in page.text

        # Bad CSRF changes nothing.
        resp = extra.post("/admin/simple-guide", data={
            "csrf": "nope", "enabled": "0",
        })
        assert resp.status_code == 303
        assert "err=" in resp.headers.get("location", "")
        assert "simple-next-card" in extra.get("/admin/simple").text

        # Turn it off from the banner itself.
        page = extra.get("/admin/simple")
        resp = extra.post("/admin/simple-guide", data={
            "csrf": _csrf_from(page.text), "enabled": "0",
        })
        assert resp.status_code == 303
        assert resp.headers.get("location", "").startswith("/admin/simple?msg=")

        page = extra.get("/admin/simple")
        assert "simple-next-card" not in page.text
        assert "Show “Do this next”" in page.text

        # And back on, from the Simple header.
        resp = extra.post("/admin/simple-guide", data={
            "csrf": _csrf_from(page.text), "enabled": "1",
        })
        assert resp.status_code == 303
        assert "simple-next-card" in extra.get("/admin/simple").text

    # The preference is this login's only: the primary still gets guidance.
    auth.set_ui_mode(auth.get_account("admin")["id"], "simple")
    with TestClient(app, follow_redirects=False) as primary:
        _login(primary)
        page = primary.get("/admin/simple")
        assert "simple-next-card" in page.text


def test_simple_guide_banner_follows_through_step_screens(data_dir):
    """The banner appears on the load, column-check and review screens
    for a Simple-mode login with the guide on — including a working
    confirm button at the top of the (long) column-check form — and
    nowhere for an Advanced login or with the guide turned off."""
    from fastapi.testclient import TestClient

    from app import auth, lite_import
    from app.main import app

    auth.create_admin("admin", PRIMARY_PW)
    auth.create_account("helper", HELPER_PW, ui_mode="simple")

    with TestClient(app, follow_redirects=False) as extra:
        assert _login(extra, "helper", HELPER_PW).headers.get("location") == "/admin/simple"

        # Load screen with nothing loaded: Step 1 banner up top.
        page = extra.get("/admin/lite")
        assert "simple-next-card" in page.text
        assert "No job loaded yet. Load a DB file to get started" in page.text
        assert 'href="#lite-import-file"' in page.text

    # Practice sounds fetched -> waiting for review.
    sample_id = lite_import.create_sample_import()
    lite_import.fetch_next_batch(sample_id, lite_import.FETCH_BATCH)

    with TestClient(app, follow_redirects=False) as extra:
        _login(extra, "helper", HELPER_PW)

        # Review screen: banner names Step 4 and jumps to the queue.
        page = extra.get("/admin")
        assert "simple-next-card" in page.text
        assert "sound(s) are waiting for you" in page.text
        assert "Go to the waiting sounds" in page.text
        assert 'href="#review-queue"' in page.text
        # The full editor is still there, unchanged.
        assert "Filters" in page.text

        # Load screen now points at reviewing what is waiting.
        page = extra.get("/admin/lite")
        assert "simple-next-card" in page.text
        assert "Review sounds (full editor)" in page.text

    # An unconfirmed upload: load screen and column-check screen.
    detected_id = lite_import.create_import(
        "practice-subs.csv", "csv",
        ["Sound Title", "User", "Audio Link"],
        [{"Sound Title": "a", "User": "fan1", "Audio Link": "x.mp3"}],
    )

    with TestClient(app, follow_redirects=False) as extra:
        _login(extra, "helper", HELPER_PW)

        page = extra.get("/admin/lite")
        assert "simple-next-card" in page.text
        assert "is loaded but not confirmed yet" in page.text
        assert f'href="/admin/lite/{detected_id}/confirm"' in page.text

        # Column-check screen: the confirm button lives in the top
        # banner too (form= submits the mapping form below), so the
        # journey does not depend on scrolling to the page bottom.
        page = extra.get(f"/admin/lite/{detected_id}/confirm")
        assert "simple-next-card" in page.text
        assert "scroll to the bottom of the page" in page.text
        assert 'form="lite-confirm-form"' in page.text
        assert 'id="lite-confirm-form"' in page.text
        assert "Confirm layout &amp; fetch first 5 files" in page.text

        # Turning the guide off removes the banner from every screen,
        # while the bottom confirm button remains for the page itself.
        resp = extra.post("/admin/simple-guide", data={
            "csrf": _csrf_from(page.text), "enabled": "0",
        })
        assert resp.status_code == 303
        assert "simple-next-card" not in extra.get("/admin/lite").text
        assert "simple-next-card" not in extra.get(f"/admin/lite/{detected_id}/confirm").text
        assert 'id="lite-confirm-form"' in extra.get(f"/admin/lite/{detected_id}/confirm").text
        assert "simple-next-card" not in extra.get("/admin").text

    # Advanced logins never see the banner on the step screens.
    with TestClient(app, follow_redirects=False) as primary:
        _login(primary)
        assert "simple-next-card" not in primary.get("/admin/lite").text
        assert "simple-next-card" not in primary.get(f"/admin/lite/{detected_id}/confirm").text
        assert "simple-next-card" not in primary.get("/admin").text
