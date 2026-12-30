"""Shared pytest fixtures for the Soundtst test suite."""
from __future__ import annotations

import subprocess
import uuid

import pytest


@pytest.fixture()
def data_dir(tmp_path, monkeypatch):
    """Isolated data directory (DB, storage, exports) for each test."""
    monkeypatch.setenv("SOUNDTST_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("SOUNDTST_ADMIN_PASSWORD", "Str0ng!Passw0rd")
    monkeypatch.delenv("SOUNDTST_FFMPEG", raising=False)
    from app.database import init_db

    init_db()
    # Tests exercise the typed-identity path by default (the shipped
    # default is Twitch OAuth — tests that want it set it explicitly).
    from app.config import set_settings

    set_settings({
        "auth_mode": "typed",
        "twitch_auth_required": "false",
        "backups_enabled": "false",
        # Shipped defaults are now link-first (uploads off); legacy tests
        # opt back into the upload path explicitly.
        "intake_upload_enabled": "true",
        "intake_url_enabled": "false",
        # Shipped defaults now have bot-index generation off and mp3-only
        # input; legacy tests opt back in explicitly.
        "module_bot_index": "true",
        "allowed_extensions": "mp3,wav,m4a,aac,ogg,flac,opus,webm,wma,aiff,m4b",
    })
    return tmp_path / "data"


def ffmpeg_bin() -> str:
    from app.audio import find_ffmpeg

    return find_ffmpeg()


def make_audio(path: str, seconds: float = 5.0, volume: float = 1.0) -> str:
    """Generate a test tone with ffmpeg."""
    cmd = [
        ffmpeg_bin(), "-f", "lavfi", "-i",
        f"sine=frequency=440:duration={seconds}",
        "-af", f"volume={volume}",
        "-y", path,
    ]
    subprocess.run(cmd, capture_output=True, check=True)
    return path


def tone_bytes(seconds: float = 4.0) -> bytes:
    """Generate a test tone and return its bytes."""
    tmp = f"/tmp/soundtst_test_{uuid.uuid4().hex}.mp3"
    make_audio(tmp, seconds=seconds)
    with open(tmp, "rb") as fh:
        data = fh.read()
    import os

    os.remove(tmp)
    return data


def wait_for_status(name=None, external_id=None, want=("pending", "error"), timeout=60):
    """Poll the DB until a submission reaches one of `want` statuses
    (background processing means the row starts as `processing`).
    Returns the row as a dict."""
    import time

    from app.database import get_conn

    deadline = time.time() + timeout
    last = None
    while time.time() < deadline:
        with get_conn() as conn:
            if external_id is not None:
                row = conn.execute(
                    "SELECT * FROM submissions WHERE external_id = ?", (external_id,)
                ).fetchone()
            else:
                row = conn.execute(
                    "SELECT * FROM submissions WHERE name = ?", (name,)
                ).fetchone()
        if row is not None:
            last = dict(row)
            if last["status"] in want:
                return last
        time.sleep(0.1)
    raise AssertionError(
        f"submission (name={name!r}, external_id={external_id!r}) did not reach {want}; last={last}"
    )


def poll_job(client, job_id, headers, want=("pending", "error", "approved", "rejected"), timeout=60):
    """Poll GET /api/jobs/<id> until the job leaves `processing`."""
    import time

    deadline = time.time() + timeout
    last = None
    while time.time() < deadline:
        resp = client.get(f"/api/jobs/{job_id}", headers=headers)
        assert resp.status_code == 200, resp.text
        last = resp.json()
        if last.get("status") in want:
            return last
        time.sleep(0.2)
    raise AssertionError(f"job {job_id} did not finish; last={last}")
