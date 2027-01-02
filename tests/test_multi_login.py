"""Extra logins: the primary account manages users; extra accounts get
the same workspace minus the Logins page, with their own passwords."""
import re

import pytest

from conftest import tone_bytes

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
    assert resp.headers.get("location") == "/admin/start", resp.headers.get("location")
    return resp


def _accounts():
    from app.database import get_conn

    with get_conn() as conn:
        return [dict(r) for r in conn.execute(
            "SELECT * FROM admins ORDER BY id"
        ).fetchall()]


def _account_id(username):
    for row in _accounts():
        if row["username"] == username:
            return row["id"]
    raise AssertionError(f"no account {username!r}")


# ---------------------------------------------------------------------------
# Auth core: extra accounts authenticate, primary stays primary
# ---------------------------------------------------------------------------
def test_extra_login_authenticates_and_is_not_primary(data_dir):
    from app import auth

    auth.create_admin("admin", PRIMARY_PW)
    helper_id = auth.create_account("helper", HELPER_PW)

    primary, err = auth.authenticate("admin", PRIMARY_PW, ip="1.2.3.4")
    assert err is None and primary["username"] == "admin"
    assert auth.is_primary(primary)

    extra, err = auth.authenticate("Helper", HELPER_PW, ip="1.2.3.4")
    assert err is None and extra["username"] == "helper"
    assert extra["id"] == helper_id
    assert not auth.is_primary(extra)

    assert auth.get_primary_admin()["username"] == "admin"
    assert [a["username"] for a in auth.list_accounts()] == ["admin", "helper"]

    with pytest.raises(ValueError):
        auth.create_account("HELPER", "An0ther!Passw0rd")
    with pytest.raises(ValueError):
        auth.create_account("weakpw", "short")
    with pytest.raises(ValueError):
        auth.create_account("no spaces", "An0ther!Passw0rd")


def test_init_db_migrates_legacy_accounts_table(data_dir):
    from app.database import get_conn, init_db

    # Simulate a pre-multi-login database: admins table without `role`.
    with get_conn() as conn:
        conn.execute("ALTER TABLE admins DROP COLUMN role")
        conn.execute(
            "INSERT INTO admins(username, password_hash, created_at) VALUES('legacy', 'x', 't')"
        )
        conn.execute(
            "INSERT INTO admins(username, password_hash, created_at) VALUES('second', 'y', 't')"
        )

    init_db()

    rows = _accounts()
    assert [r["username"] for r in rows] == ["legacy", "second"]
    assert [r["role"] for r in rows] == ["admin", "user"]


# ---------------------------------------------------------------------------
# Web: primary manages logins; extra sees the same workspace minus Logins
# ---------------------------------------------------------------------------
def test_primary_manages_extra_login_and_extra_cannot(data_dir):
    from fastapi.testclient import TestClient

    from app.main import app

    with TestClient(app, follow_redirects=False) as primary:
        _login(primary)
        page = primary.get("/admin/users")
        assert page.status_code == 200
        assert 'href="/admin/users"' in page.text
        resp = primary.post("/admin/users/create", data={
            "csrf": _csrf_from(page.text),
            "username": "helper",
            "password": HELPER_PW,
        })
        assert resp.status_code == 303
        assert "msg=" in resp.headers.get("location", "")
        page = primary.get("/admin/users")
        assert "helper" in page.text and "Extra login" in page.text

    with TestClient(app, follow_redirects=False) as extra:
        _login(extra, username="helper", password=HELPER_PW)
        # Same workspace as the primary...
        assert extra.get("/admin").status_code == 200
        assert extra.get("/admin/lite").status_code == 200
        assert extra.get("/admin/settings?section=security").status_code == 200
        # ...except no Logins link and no Logins page.
        dashboard = extra.get("/admin")
        assert 'href="/admin/users"' not in dashboard.text
        denied = extra.get("/admin/users")
        assert denied.status_code == 303
        assert denied.headers.get("location", "").startswith("/admin?err=")

        # POSTing a creation directly is refused too, and creates nothing.
        page = extra.get("/admin/settings?section=security")
        resp = extra.post("/admin/users/create", data={
            "csrf": _csrf_from(page.text),
            "username": "sneaky",
            "password": "Sn3aky!Passw0rd",
        })
        assert resp.status_code == 303
        assert denied.headers.get("location", "") != ""
    assert [a["username"] for a in _accounts()] == ["admin", "helper"]


def test_each_login_changes_only_its_own_password(data_dir):
    from fastapi.testclient import TestClient

    from app import auth
    from app.main import app

    auth.create_admin("admin", PRIMARY_PW)
    auth.create_account("helper", HELPER_PW)

    with TestClient(app, follow_redirects=False) as primary, \
            TestClient(app, follow_redirects=False) as extra:
        _login(primary)
        _login(extra, username="helper", password=HELPER_PW)

        page = extra.get("/admin/settings?section=security")
        assert "Change your password" in page.text
        resp = extra.post("/admin/password", data={
            "csrf": _csrf_from(page.text),
            "new_password": "N3wHelper!Passw0rd",
        })
        assert resp.status_code == 303
        # Extra stays signed in on this browser; primary is untouched.
        assert extra.get("/admin").status_code == 200
        assert primary.get("/admin").status_code == 200

    with TestClient(app, follow_redirects=False) as checker:
        _login(checker, username="admin", password=PRIMARY_PW)
    with TestClient(app, follow_redirects=False) as checker:
        _login(checker, username="helper", password="N3wHelper!Passw0rd")
    with TestClient(app, follow_redirects=False) as checker:
        page = checker.get("/admin/login")
        resp = checker.post("/admin/login", data={
            "csrf": _csrf_from(page.text),
            "username": "helper",
            "password": HELPER_PW,
        })
        assert "err=" in resp.headers.get("location", "")


def test_primary_resets_and_deletes_extra_login(data_dir):
    from fastapi.testclient import TestClient

    from app import auth
    from app.main import app

    auth.create_admin("admin", PRIMARY_PW)
    auth.create_account("helper", HELPER_PW)
    helper_id = _account_id("helper")
    primary_id = _account_id("admin")

    with TestClient(app, follow_redirects=False) as extra:
        _login(extra, username="helper", password=HELPER_PW)

    with TestClient(app, follow_redirects=False) as primary:
        _login(primary)
        page = primary.get("/admin/users")
        csrf = _csrf_from(page.text)

        # Primary cannot be deleted.
        resp = primary.post(f"/admin/users/{primary_id}/delete", data={"csrf": csrf})
        assert resp.status_code == 303
        assert "err=" in resp.headers.get("location", "")

        # Reset the extra login's password.
        resp = primary.post(
            f"/admin/users/{helper_id}/reset-password",
            data={"csrf": csrf, "new_password": "R3set!HelperPass"},
        )
        assert resp.status_code == 303

    # The reset signed the extra login out everywhere.
    with TestClient(app, follow_redirects=False) as extra:
        # Reuse the still-open extra client above is not possible here, so
        # simply verify the old password no longer works and the new does.
        page = extra.get("/admin/login")
        resp = extra.post("/admin/login", data={
            "csrf": _csrf_from(page.text),
            "username": "helper",
            "password": HELPER_PW,
        })
        assert "err=" in resp.headers.get("location", "")
        _login(extra, username="helper", password="R3set!HelperPass")

    with TestClient(app, follow_redirects=False) as primary:
        _login(primary)
        page = primary.get("/admin/users")
        resp = primary.post(
            f"/admin/users/{helper_id}/delete",
            data={"csrf": _csrf_from(page.text)},
        )
        assert resp.status_code == 303
        assert "msg=" in resp.headers.get("location", "")

    assert [a["username"] for a in _accounts()] == ["admin"]
    with TestClient(app, follow_redirects=False) as checker:
        page = checker.get("/admin/login")
        resp = checker.post("/admin/login", data={
            "csrf": _csrf_from(page.text),
            "username": "helper",
            "password": "R3set!HelperPass",
        })
        assert "err=" in resp.headers.get("location", "")


def test_extra_review_is_attributed_to_extra_login(data_dir):
    from fastapi.testclient import TestClient

    from app import auth, processing
    from app.config import get_all
    from app.database import get_conn
    from app.main import app

    auth.create_admin("admin", PRIMARY_PW)
    auth.create_account("helper", HELPER_PW)

    row = processing.process_submission(
        name="multi-login-sound",
        submitter="fan",
        filename="a.mp3",
        data=tone_bytes(seconds=2),
        settings=get_all(),
        background=False,
        description="d",
        visibility="public",
    )
    assert row["status"] == "pending"

    with TestClient(app, follow_redirects=False) as extra:
        _login(extra, username="helper", password=HELPER_PW)
        dashboard = extra.get("/admin")
        resp = extra.post("/admin/review", data={
            "csrf": _csrf_from(dashboard.text),
            "submission_id": str(row["id"]),
            "action": "approve",
        })
        assert resp.status_code == 303

    with get_conn() as conn:
        reviewed = conn.execute(
            "SELECT status, reviewed_by FROM submissions WHERE id = ?",
            (row["id"],),
        ).fetchone()
    assert reviewed["status"] == "approved"
    assert reviewed["reviewed_by"] == "helper"
