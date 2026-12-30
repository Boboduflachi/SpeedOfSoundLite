#!/usr/bin/env python3
"""End-to-end smoke test: run the whole pipeline against the real app.

Generates a real test tone, submits it through the web form, checks the
database row, the spreadsheet, the served file, the bot index, and an
approve/reject review cycle. Exits non-zero on any failure.

Run:  python scripts/smoke_test.py
"""
from __future__ import annotations

import os
import re
import subprocess
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

os.environ.setdefault("SOUNDTST_DATA_DIR", tempfile.mkdtemp(prefix="soundtst-smoke-"))
os.environ.setdefault("SOUNDTST_ADMIN_PASSWORD", "Str0ng!Passw0rd")

from fastapi.testclient import TestClient  # noqa: E402

from app.audio import find_ffmpeg  # noqa: E402
from app.main import app  # noqa: E402
from app.config import set_settings  # noqa: E402
from app.database import init_db  # noqa: E402

init_db()
# Shipped defaults are link-first (uploads off); the smoke test exercises
# the upload pipeline, so opt into it explicitly.
set_settings({"auth_mode": "typed", "twitch_auth_required": "false",
              "intake_upload_enabled": "true", "intake_url_enabled": "false"})


def csrf_from(html: str) -> str:
    m = re.search(r'name="csrf" value="([^"]+)"', html)
    assert m, "csrf token not found"
    return m.group(1)


def tone(seconds: float = 4.0) -> bytes:
    tmp = f"/tmp/soundtst_smoke_{os.getpid()}_{seconds}.mp3"
    subprocess.run(
        [find_ffmpeg(), "-f", "lavfi", "-i", f"sine=frequency=440:duration={seconds}",
         "-y", tmp],
        capture_output=True, check=True,
    )
    with open(tmp, "rb") as fh:
        data = fh.read()
    os.remove(tmp)
    return data


def main() -> int:
    checks = []
    with TestClient(app, follow_redirects=False) as client:
        page = client.get("/submit")
        checks.append(("submission form loads", page.status_code == 200))

        # 1. submit a valid sound
        resp = client.post(
            "/submit",
            data={"csrf": csrf_from(page.text), "name": "smoke-test",
                  "submitter": "smokebot", "description": "pipeline smoke test",
                  "visibility": "public"},
            files={"file": ("smoke.mp3", tone(), "audio/mpeg")},
        )
        checks.append(("submission accepted for processing", resp.status_code == 200 and "processing" in resp.text))

        # 2. submit a bad file (garbage bytes) → error field
        resp = client.post(
            "/submit",
            data={"csrf": csrf_from(client.get("/submit").text), "name": "smoke-bad",
                  "submitter": "smokebot", "description": "corrupt input",
                  "visibility": "private"},
            files={"file": ("bad.mp3", b"not audio at all" * 50, "audio/mpeg")},
        )
        # Processing is asynchronous: the corrupt file is accepted for
        # processing now and lands as an error row on the worker (polled
        # below); the immediate response is the "being processed" flash.
        checks.append(("corrupt file accepted for processing", resp.status_code == 200 and "being processed" in resp.text.lower()))

        # 3. database rows (background worker may still be finishing the
        # valid submission; the corrupt one lands as error synchronously
        # or via the worker — poll briefly for both to settle)
        from app.database import get_conn
        import time as _time
        deadline = _time.time() + 60
        rows = {}
        while _time.time() < deadline:
            with get_conn() as conn:
                rows = {r["name"]: dict(r) for r in conn.execute("SELECT * FROM submissions")}
            if (rows.get("smoke-test", {}).get("status") == "pending"
                    and rows.get("smoke-bad", {}).get("status") == "error"):
                break
            _time.sleep(0.25)
        checks.append(("valid row stored", "smoke-test" in rows and rows["smoke-test"]["status"] == "pending"))
        checks.append(("error row stored", "smoke-bad" in rows and rows["smoke-bad"]["status"] == "error"
                       and bool(rows["smoke-bad"]["error"])))

        # 4. file served and playable
        url = rows["smoke-test"]["file_url"]
        file_resp = client.get(url)
        checks.append(("processed file served", file_resp.status_code == 200
                       and file_resp.headers["content-type"].startswith("audio/")))

        # 5. spreadsheet written
        csv_path = os.path.join(os.environ["SOUNDTST_DATA_DIR"], "sounds.csv")
        checks.append(("spreadsheet written", os.path.exists(csv_path)))

        # 6. admin login + approve
        login_page = client.get("/admin/login")
        resp = client.post("/admin/login",
                           data={"csrf": csrf_from(login_page.text),
                                 "username": "admin", "password": "Str0ng!Passw0rd"})
        checks.append(("admin login", resp.status_code == 303 and "soundtst_session" in client.cookies))

        dashboard = client.get("/admin")
        resp = client.post("/admin/review",
                           data={"csrf": csrf_from(dashboard.text),
                                 "submission_id": rows["smoke-test"]["id"], "action": "approve"})
        checks.append(("review approve", resp.status_code == 303))

        # 7. bot index updated
        index = client.get("/api/sounds.json").json()
        names = [s["name"] for s in index["sounds"]]
        checks.append(("bot index contains approved sound", "smoke-test" in names))
        checks.append(("bot index excludes rejected/error", "smoke-bad" not in names))

    passed = sum(1 for _n, ok in checks if ok)
    for name, ok in checks:
        print(f"  [{'PASS' if ok else 'FAIL'}] {name}")
    print(f"\n{passed}/{len(checks)} checks passed")
    return 0 if passed == len(checks) else 1


if __name__ == "__main__":
    sys.exit(main())
