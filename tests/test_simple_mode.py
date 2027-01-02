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
    from app.database import get_conn

    auth.create_admin("admin", PRIMARY_PW)
    helper_id = auth.create_account("helper", HELPER_PW)
    guided_id = auth.create_account("guided", HELPER_PW, ui_mode="simple")

    # Simple is the default for everyone now.
    assert auth.ui_mode_of(auth.get_primary_admin()) == "simple"
    assert auth.ui_mode_of(helper_id) == "simple"
    assert auth.ui_mode_of(guided_id) == "simple"

    auth.set_ui_mode(helper_id, "advanced")
    assert auth.ui_mode_of(helper_id) == "advanced"
    assert auth.ui_mode_of(auth.get_primary_admin()) == "simple"

    auth.set_ui_mode(helper_id, "simple")
    assert auth.ui_mode_of(helper_id) == "simple"

    # The invalid-mode fallback is Simple too.
    with get_conn() as conn:
        hold = auth.get_account("helper")["password_hash"]
        conn.execute("UPDATE admins SET ui_mode='banana' WHERE username='helper'")
    assert auth.ui_mode_of(helper_id) == "simple"
    with get_conn() as conn:
        conn.execute("UPDATE admins SET ui_mode='simple', password_hash=? WHERE username='helper'", (hold,))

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
    assert [r["ui_mode"] for r in rows] == ["simple", "simple"]
    assert [r["show_simple_guide"] for r in rows] == [1, 1]


def test_mode_switch_controls_login_landing_per_account(data_dir):
    """Both modes land on the normal dashboard; the selected mode
    decides the sidebar shown there (Simple by default, ADV Settings
    revealing the full sidebar)."""
    from fastapi.testclient import TestClient

    from app import auth
    from app.main import app

    auth.create_admin("admin", PRIMARY_PW)
    auth.create_account("helper", HELPER_PW)  # Simple by default

    with TestClient(app, follow_redirects=False) as extra:
        assert _login(extra, "helper", HELPER_PW).headers.get("location") == "/admin/start"
        dashboard = extra.get("/admin")
        assert dashboard.text.count("Switch to ADV Settings") == 1
        assert "Switch to Simple" not in dashboard.text
        assert "Switch to Advanced" not in dashboard.text

        resp = extra.post("/admin/ui-mode", data={
            "csrf": _csrf_from(dashboard.text), "mode": "advanced",
        })
        assert resp.status_code == 303
        assert resp.headers.get("location", "").startswith("/admin/start?msg=")

    # Fresh login after the switch above: lands on the start page
    # with the full ADV sidebar until switched back to Simple.
    with TestClient(app, follow_redirects=False) as extra:
        assert _login(extra, "helper", HELPER_PW).headers.get("location") == "/admin/start"
        dashboard = extra.get("/admin")
        assert ">Workflow<" in dashboard.text
        assert "Switch to Simple" in dashboard.text

    with TestClient(app, follow_redirects=False) as primary:
        assert _login(primary).headers.get("location") == "/admin/start"
        dashboard = primary.get("/admin")
        assert "Switch to ADV Settings" in dashboard.text

    # The retired /admin/simple URL redirects to the dashboard.
    with TestClient(app, follow_redirects=False) as extra:
        _login(extra, "helper", HELPER_PW)
        page = extra.get("/admin/simple?msg=hello")
        assert page.status_code == 303
        assert page.headers.get("location") == "/admin/start?msg=hello"

    # Switching back persists for that account only.
    with TestClient(app, follow_redirects=False) as extra:
        _login(extra, "helper", HELPER_PW)
        dashboard = extra.get("/admin")
        resp = extra.post("/admin/ui-mode", data={
            "csrf": _csrf_from(dashboard.text), "mode": "simple",
        })
        assert resp.status_code == 303
        assert resp.headers.get("location", "").startswith("/admin/start?msg=")
    with TestClient(app, follow_redirects=False) as extra:
        assert _login(extra, "helper", HELPER_PW).headers.get("location") == "/admin/start"
        assert "Switch to ADV Settings" in extra.get("/admin").text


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
        assert _login(guided, "guided", HELPER_PW).headers.get("location") == "/admin/start"
        dashboard = guided.get("/admin")
        assert "Switch to ADV Settings" in dashboard.text  # Simple sidebar


def test_simple_walkthrough_sidebar_jit_resume_and_fetch(data_dir):
    """No dedicated Simple page any more: normal pages carry the Simple
    sidebar, the just-in-time popup names the next sidebar item, and
    fetching/resuming works exactly as before."""
    from fastapi.testclient import TestClient

    from app import auth, lite_import
    from app.database import get_conn
    from app.main import app

    auth.create_admin("admin", PRIMARY_PW)
    auth.create_account("helper", HELPER_PW, ui_mode="simple")
    import_id = lite_import.create_sample_import()
    # The sample import is practice-tagged; the walkthrough runs with
    # the helper's practice mode on.
    auth.set_practice_mode(auth.get_account("helper")["id"], True)

    with TestClient(app, follow_redirects=False) as extra:
        assert _login(extra, "helper", HELPER_PW).headers.get("location") == "/admin/start"

        # The Simple sidebar carries the steps + waiting/fetch box; the
        # page layout itself gains no banner card.
        page = extra.get("/admin")
        assert page.text.count('action="/admin/lite/fetch-next"') == 1
        assert page.status_code == 200
        for label in ("Load DB file", "Check columns", "Fetch next sounds",
                      "Review &amp; edit", "Download finished DB"):
            assert label in page.text, label
        assert "simple-next-card" not in page.text
        assert "Practice guide" in page.text  # JIT popup present
        assert "Check columns" in page.text
        assert "sample-submissions.csv" in page.text  # JIT names the file

        resp = extra.post("/admin/lite/fetch-next", data={
            "csrf": _csrf_from(page.text),
            "import_id": str(import_id),
        })
        assert resp.status_code == 303
        assert resp.headers.get("location", "").startswith("/admin?msg=")

        # Resume: five fetched, waiting for review; JIT says so.
        page = extra.get("/admin")
        assert "Review &amp; edit" in page.text
        assert "waiting" in page.text.lower()

        # Full editing is one click away and unchanged on the dashboard
        # (checked while sounds are still pending, as the editor lives
        # on the pending review cards).
        assert "Filters" in page.text
        assert "Dynamics" in page.text
        assert "Recently processed" in page.text

        # Simulate finishing the reviews (the review route itself is
        # covered elsewhere): JIT now points at the download step.
        with get_conn() as conn:
            conn.execute(
                "UPDATE submissions SET status='approved', reviewed_by='helper' WHERE status='pending'"
            )
        page = extra.get("/admin")
        assert "Download finished DB" in page.text
        assert "simple-next-card" not in page.text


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
        assert _login(extra, "helper", HELPER_PW).headers.get("location") == "/admin/start"
        page = extra.get("/admin")
        assert "simple-next-card" not in page.text  # no banners anywhere
        assert 'id="simple-jit-dialog"' in page.text
        assert "Turn off just-in-time guide" in page.text

        # Bad CSRF changes nothing.
        resp = extra.post("/admin/simple-guide", data={
            "csrf": "nope", "enabled": "0",
        })
        assert resp.status_code == 303
        assert "err=" in resp.headers.get("location", "")
        assert 'id="simple-jit-dialog"' in extra.get("/admin").text

        # Turn it off from the sidebar footer toggle.
        page = extra.get("/admin")
        resp = extra.post("/admin/simple-guide", data={
            "csrf": _csrf_from(page.text), "enabled": "0",
        })
        assert resp.status_code == 303
        assert resp.headers.get("location", "").startswith("/admin?msg=")

        page = extra.get("/admin")
        assert 'id="simple-jit-dialog"' not in page.text
        assert "Turn on just-in-time guide" in page.text

        # And back on.
        resp = extra.post("/admin/simple-guide", data={
            "csrf": _csrf_from(page.text), "enabled": "1",
        })
        assert resp.status_code == 303
        assert 'id="simple-jit-dialog"' in extra.get("/admin").text

    # The preference is this login's only: the primary (Simple by
    # default, guide on) still gets the popup; in ADV Settings the
    # popup is never shown.
    with TestClient(app, follow_redirects=False) as primary:
        _login(primary)
        page = primary.get("/admin")
        assert 'id="simple-jit-dialog"' in page.text
        primary.post("/admin/ui-mode", data={
            "csrf": _csrf_from(page.text), "mode": "advanced",
        })
        page = primary.get("/admin")
        assert 'id="simple-jit-dialog"' not in page.text


def test_simple_jit_follows_through_step_screens(data_dir):
    """The just-in-time popup appears on the load, column-check and
    review screens for a Simple-mode login with the guide on — naming
    the sidebar item to click, adding nothing to the page layout —
    and nowhere for an Advanced login or with the guide turned off."""
    from fastapi.testclient import TestClient

    from app import auth, lite_import
    from app.main import app

    auth.create_admin("admin", PRIMARY_PW)
    auth.create_account("helper", HELPER_PW, ui_mode="simple")

    with TestClient(app, follow_redirects=False) as extra:
        assert _login(extra, "helper", HELPER_PW).headers.get("location") == "/admin/start"

        # Load screen with nothing loaded: Step 1 popup.
        page = extra.get("/admin/lite")
        assert "simple-next-card" not in page.text
        assert 'id="simple-jit-dialog"' in page.text
        assert "Load DB file" in page.text  # popup names the sidebar item

    # Practice sounds fetched -> waiting for review.
    sample_id = lite_import.create_sample_import()
    lite_import.fetch_next_batch(sample_id, lite_import.FETCH_BATCH)
    auth.set_practice_mode(auth.get_account("helper")["id"], True)

    with TestClient(app, follow_redirects=False) as extra:
        _login(extra, "helper", HELPER_PW)

        # Review screen: popup names Step 4; the full editor is
        # still there, unchanged.
        page = extra.get("/admin")
        assert "simple-next-card" not in page.text
        assert 'id="simple-jit-dialog"' in page.text
        assert "Review &amp; edit" in page.text
        assert "Filters" in page.text

        # Load screen now points at reviewing what is waiting.
        page = extra.get("/admin/lite")
        assert 'id="simple-jit-dialog"' in page.text
        assert "Review &amp; edit" in page.text

    # An unconfirmed upload: load screen and column-check screen.
    detected_id = lite_import.create_import(
        "practice-subs.csv", "csv",
        ["Sound Title", "User", "Audio Link"],
        [{"Sound Title": "a", "User": "fan1", "Audio Link": "x.mp3"}],
        practice=True,
    )

    with TestClient(app, follow_redirects=False) as extra:
        _login(extra, "helper", HELPER_PW)

        page = extra.get("/admin/lite")
        assert 'id="simple-jit-dialog"' in page.text
        assert "practice-subs.csv" in page.text
        assert f'href="/admin/lite/{detected_id}/confirm"' in page.text

        # Column-check screen: the popup names the confirm button;
        # there is exactly one confirm button (the form's own, at the
        # bottom), and the mapping form itself is untouched.
        page = extra.get(f"/admin/lite/{detected_id}/confirm")
        assert "simple-next-card" not in page.text
        assert 'id="simple-jit-dialog"' in page.text
        assert 'id="lite-confirm-form"' in page.text
        assert page.text.count('id="lite-confirm-form"') == 1

        # Turning the guide off removes the popup from every screen.
        resp = extra.post("/admin/simple-guide", data={
            "csrf": _csrf_from(page.text), "enabled": "0",
        })
        assert resp.status_code == 303
        assert 'id="simple-jit-dialog"' not in extra.get("/admin/lite").text
        assert 'id="simple-jit-dialog"' not in extra.get(f"/admin/lite/{detected_id}/confirm").text
        assert 'id="simple-jit-dialog"' not in extra.get("/admin").text

    # Advanced logins never see the popup on the step screens.
    with TestClient(app, follow_redirects=False) as primary:
        _login(primary)
        primary.post("/admin/ui-mode", data={
            "csrf": _csrf_from(primary.get("/admin").text), "mode": "advanced",
        })
        assert 'id="simple-jit-dialog"' not in primary.get("/admin/lite").text
        assert 'id="simple-jit-dialog"' not in primary.get(f"/admin/lite/{detected_id}/confirm").text
        assert 'id="simple-jit-dialog"' not in primary.get("/admin").text


def test_simple_sidebar_sections_order_and_trimmed_settings(data_dir):
    """Simple-mode logins get the workflow sidebar (Start / Input /
    Edit & Review / Output, in use order) on every admin page —
    on the normal pages — with Settings trimmed to the
    sections a Simple-mode person still uses. Advanced logins keep
    the full sidebar; switching modes brings the rest back."""
    from fastapi.testclient import TestClient

    from app import auth
    from app.main import app

    auth.create_admin("admin", PRIMARY_PW)
    auth.create_account("helper", HELPER_PW, ui_mode="simple")

    with TestClient(app, follow_redirects=False) as extra:
        _login(extra, "helper", HELPER_PW)
        for url in ("/admin", "/admin/lite"):
            page = extra.get(url)
            assert page.status_code == 200, url
            for title in (">Start<", ">Input<", "Edit &amp; Review", ">Output<", ">Settings<"):
                assert title in page.text, (url, title)
            positions = [page.text.index(label) for label in (
                "Load DB file", "Check columns", "Fetch next",
                "Review &amp; edit", "Download finished DB",
            )]
            assert positions == sorted(positions), url
            # Trimmed Settings still present for a Simple-mode person.
            for kept in ("Audio pipeline", "Submissions &amp; limits",
                         "Storage &amp; spreadsheet", "Exports / ZIP",
                         "Security", "All submissions", "Generated files",
                         "Real-Time Log"):
                assert kept in page.text, (url, kept)
            # Owner/setup sections are filtered out of Simple mode.
            for hidden in ("General &amp; branding", "Discord bot",
                           "Remote &amp; identity", "Bot index",
                           "Real-Time Recording Sheet"):
                assert hidden not in page.text, (url, hidden)

    # Switch the helper to ADV Settings: full sidebar returns.
    auth.set_ui_mode(auth.get_account("helper")["id"], "advanced")
    with TestClient(app, follow_redirects=False) as primary:
        _login(primary, "helper", HELPER_PW)
        page = primary.get("/admin")
        assert ">Workflow<" in page.text
        assert "General &amp; branding" in page.text
        assert "Discord bot" in page.text
        assert "Real-Time Log" in page.text
        assert "Real-Time Recording Sheet" not in page.text
        assert "Switch to Simple" in page.text


def test_practice_mode_enter_creates_sample_per_login(data_dir):
    from fastapi.testclient import TestClient

    from app import auth, lite_import
    from app.main import app

    auth.create_admin("admin", PRIMARY_PW)
    helper_id = auth.create_account("helper", HELPER_PW, ui_mode="simple")

    with TestClient(app, follow_redirects=False) as extra:
        _login(extra, "helper", HELPER_PW)
        page = extra.get("/admin")

        bad = extra.post("/admin/practice-mode", data={
            "csrf": "nope", "enabled": "1", "next": "/admin",
        })
        assert bad.status_code == 303
        assert auth.practice_mode_of(helper_id) is False

        resp = extra.post("/admin/practice-mode", data={
            "csrf": _csrf_from(page.text), "enabled": "1", "next": "/admin",
        })
        assert resp.status_code == 303
        assert "/confirm" in resp.headers.get("location", "")
        assert auth.practice_mode_of(helper_id) is True
        # Only this login is practising.
        assert auth.practice_mode_of(auth.get_primary_admin()) is False
        practices = lite_import.list_imports(practice=True)
        assert len(practices) == 1
        assert practices[0]["filename"] == "sample-submissions.csv"


def test_practice_mode_isolates_real_job(data_dir, tmp_path):
    """Practice-tagged sounds/imports never surface in real-mode views
    (queue, counts, log feed) and real sounds never surface in
    practice views; cross-mode actions are refused server-side;
    approving a practice sound uploads nothing back. Leaving practice
    mode needs the confirmed exit and lands back on the real job."""
    from fastapi.testclient import TestClient

    from app import auth, lite_import, processing
    from app.config import get_setting, set_settings
    from app.main import app
    from conftest import tone_bytes

    auth.create_admin("admin", PRIMARY_PW)
    auth.create_account("helper", HELPER_PW, ui_mode="simple")

    # One real pending sound + the practice sample batch.
    real = processing.process_submission(
        name="realone", submitter="realfan", description="", visibility="public",
        filename="realone.mp3", data=tone_bytes(seconds=2), background=False,
    )
    sample_id = lite_import.create_sample_import()
    lite_import.fetch_next_batch(sample_id, lite_import.FETCH_BATCH)
    practice_names = {r["name"] for r in processing.get_submissions(practice=True)}
    assert "sample1" in practice_names and "realone" not in practice_names
    assert processing.stats(practice=False).get("pending", 0) >= 1

    with TestClient(app, follow_redirects=False) as extra:
        _login(extra, "helper", HELPER_PW)
        # Real mode: real queue only.
        dash = extra.get("/admin")
        assert "realone" in dash.text
        assert "sample1" not in dash.text
        assert "practice-leave-dialog" not in dash.text

        # Enter practice (confirmed in the UI; server just records it).
        resp = extra.post("/admin/practice-mode", data={
            "csrf": _csrf_from(dash.text), "enabled": "1", "next": "/admin",
        })
        assert resp.status_code == 303

        dash = extra.get("/admin")
        assert "sample1" in dash.text
        assert "realone" not in dash.text
        # No banner card: only the exit-confirmation dialog, and the
        # sidebar itself is untouched by practice (Settings links
        # stay; saves are refused server-side).
        assert "practice-banner" not in dash.text
        assert 'id="practice-leave-dialog"' in dash.text
        assert "Leave practice mode" in dash.text
        assert "Audio pipeline" in dash.text
        assert 'href="/admin/settings?section=audio"' in dash.text
        assert "Practice mode — fake sounds only" not in dash.text or "practice-banner" not in dash.text
        assert dash.text.count("practice-leave-open") >= 2  # button + wiring

        # Cross-mode review is refused server-side, sound untouched.
        resp = extra.post("/admin/review", data={
            "csrf": _csrf_from(dash.text), "submission_id": str(real["id"]),
            "action": "approve", "note": "", "command": "",
            "command_visibility": "", "gain_db": "0",
        })
        assert resp.status_code == 303
        assert "err=" in resp.headers.get("location", "")
        assert processing.get_submission(real["id"])["status"] == "pending"

        # Approving a practice sound works in practice, uploads nothing back.
        outdir = tmp_path / "practice-out"
        set_settings({
            "lite_upload_mode": "local",
            "lite_upload_local_path": str(outdir),
            "lite_upload_http_url": "",
            "lite_upload_http_token": "",
        })
        assert get_setting("lite_upload_mode") == "local"
        prow = [r for r in processing.get_submissions(status="pending", practice=True)
                if r["name"] == "sample1"][0]
        resp = extra.post("/admin/review", data={
            "csrf": _csrf_from(dash.text), "submission_id": str(prow["id"]),
            "action": "approve", "note": "", "command": "",
            "command_visibility": "", "gain_db": "0",
        })
        assert resp.status_code == 303, resp.text
        assert processing.get_submission(prow["id"])["status"] == "approved"
        assert lite_import.on_submission_reviewed(
            processing.get_submission(prow["id"])) == ""
        assert not outdir.exists() or not list(outdir.iterdir())

        # Shared app settings cannot be changed from practice mode.
        before = get_setting("loudness_lufs")
        settings_page = extra.get("/admin/settings?section=audio")
        resp = extra.post("/admin/settings", data={
            "csrf": _csrf_from(settings_page.text),
            "settings_section": "audio", "loudness_lufs": "-99",
        })
        assert resp.status_code == 303
        assert "leave+practice+mode" in resp.headers.get("location", "")
        assert get_setting("loudness_lufs") == before

        # Confirmed exit lands back on the real job, practice gone.
        resp = extra.post("/admin/practice-mode", data={
            "csrf": _csrf_from(dash.text), "enabled": "0", "next": "/admin",
        })
        assert resp.status_code == 303
        assert resp.headers.get("location", "").startswith("/admin?msg=")
        assert "left+practice+mode" in resp.headers.get("location", "")

        dash = extra.get("/admin")
        assert "realone" in dash.text
        assert "sample1" not in dash.text
        assert "practice-leave-dialog" not in dash.text

    # The primary's real view was never polluted meanwhile.
    with TestClient(app, follow_redirects=False) as primary:
        _login(primary)
        dash = primary.get("/admin")
        assert "realone" in dash.text
        assert "sample1" not in dash.text


def test_init_db_backfills_practice_tags(data_dir):
    """Older databases (sample import already fetched, no practice
    columns) get practice tags backfilled on init, and accounts gain
    practice_mode=0."""
    from app import auth, lite_import
    from app.database import get_conn, init_db

    auth.create_admin("admin", PRIMARY_PW)
    import_id = lite_import.create_sample_import()
    lite_import.fetch_next_batch(import_id, lite_import.FETCH_BATCH)

    with get_conn() as conn:
        conn.execute("ALTER TABLE admins DROP COLUMN practice_mode")
        conn.execute("ALTER TABLE submissions DROP COLUMN is_practice")
        conn.execute("ALTER TABLE lite_imports DROP COLUMN is_practice")

    init_db()

    assert lite_import.get_import(import_id)["is_practice"] == 1
    from app import processing
    rows = processing.get_submissions(practice=True)
    assert rows and all(r["is_practice"] == 1 for r in rows)
    assert auth.practice_mode_of(auth.get_primary_admin()) is False


def test_start_page_is_the_landing_and_not_a_blank_queue(data_dir):
    """Login lands on the start page (job at a glance + the five
    steps), not the pending queue; the queue itself stays on /admin
    behind the sidebar, unchanged."""
    from fastapi.testclient import TestClient

    from app import auth, lite_import
    from app.main import app

    auth.create_admin("admin", PRIMARY_PW)
    auth.create_account("helper", HELPER_PW, ui_mode="simple")

    with TestClient(app, follow_redirects=False) as anon:
        page = anon.get("/admin/start")
        assert page.status_code == 303
        assert page.headers.get("location") == "/admin/login"

    with TestClient(app, follow_redirects=False) as extra:
        assert _login(extra, "helper", HELPER_PW).headers.get("location") == "/admin/start"
        page = extra.get("/admin/start")
        assert page.status_code == 200
        assert "Start here" in page.text
        assert "No job loaded yet. Load a DB file to get started" in page.text
        for label in (
            "Load DB file", "Check columns", "Fetch next batch",
            "Review &amp; edit", "Download finished DB",
        ):
            assert label in page.text, label
        assert "review-form-" not in page.text  # not the queue/editor page
        assert 'id="simple-jit-dialog"' not in page.text  # start page IS the guidance

    # A practice sample job: the start page shows its progress.
    lite_import.create_sample_import()
    auth.set_practice_mode(auth.get_account("helper")["id"], True)
    with TestClient(app, follow_redirects=False) as extra:
        _login(extra, "helper", HELPER_PW)
        page = extra.get("/admin/start")
        assert "sample-submissions.csv" in page.text
        assert "0 of 7 fetched" in page.text
        assert "Practice job" in page.text

    # ADV Settings logins land there too, with the full sidebar.
    auth.set_ui_mode(auth.get_account("helper")["id"], "advanced")
    with TestClient(app, follow_redirects=False) as extra:
        assert _login(extra, "helper", HELPER_PW).headers.get("location") == "/admin/start"
        page = extra.get("/admin/start")
        assert page.status_code == 200
        assert ">Workflow<" in page.text
