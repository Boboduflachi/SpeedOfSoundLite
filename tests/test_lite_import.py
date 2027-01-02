"""Lite import: external DB file detection/parsing, layout confirmation,
batch-of-5 fetching into the review queue, upload-back on approval, and
exporting the reviewed DB in the original layout."""
import csv
import io
import json
import os
import re
import sqlite3

import pytest

from conftest import tone_bytes


def _csrf_from(html: str) -> str:
    m = re.search(r'name="csrf" value="([^"]+)"', html)
    assert m, "csrf token not found"
    return m.group(1)


def _admin_login(client, password="Str0ng!Passw0rd"):
    page = client.get("/admin/login")
    return client.post("/admin/login", data={
        "csrf": _csrf_from(page.text), "username": "admin", "password": password})


# ---------------------------------------------------------------------------
# Detection / parsing
# ---------------------------------------------------------------------------
def test_parse_csv_and_tsv_sniffing():
    from app.lite_import import parse_db_bytes

    fmt, headers, rows = parse_db_bytes(
        b"Sound Name,User,File URL\nhonk,fan,https://x/honk.mp3\n", "subs.csv")
    assert fmt == "csv"
    assert headers == ["Sound Name", "User", "File URL"]
    assert rows[0]["User"] == "fan"

    fmt, headers, rows = parse_db_bytes(
        "Sound Name\tUser\nbeep\tjoe\n".encode(), "subs.tsv")
    assert fmt == "tsv"
    assert headers == ["Sound Name", "User"]
    assert rows[0]["Sound Name"] == "beep"


def test_parse_json_objects_and_lists():
    from app.lite_import import parse_db_bytes

    fmt, headers, rows = parse_db_bytes(
        json.dumps([{"name": "a", "link": "u1"}, {"name": "b", "link": "u2", "x": 3}]).encode(),
        "subs.json")
    assert fmt == "json"
    assert rows[0]["name"] == "a"
    assert rows[1]["x"] == "3"

    fmt, headers, rows = parse_db_bytes(
        json.dumps({"submissions": [["Title", "Who"], ["t1", "w1"]]}).encode(), "x.json")
    assert headers == ["Title", "Who"]
    assert rows == [{"Title": "t1", "Who": "w1"}]


def test_parse_xlsx_and_sqlite(tmp_path):
    from app.lite_import import parse_db_bytes

    import openpyxl

    wb = openpyxl.Workbook()
    ws = wb.active
    ws.append(["Sound Name", "Submitter", "File Path"])
    ws.append(["horn", "fan", "horn.mp3"])
    buf = io.BytesIO()
    wb.save(buf)
    fmt, headers, rows = parse_db_bytes(buf.getvalue(), "subs.xlsx")
    assert fmt == "xlsx"
    assert headers == ["Sound Name", "Submitter", "File Path"]
    assert rows[0]["File Path"] == "horn.mp3"

    db_file = tmp_path / "their.db"
    conn = sqlite3.connect(str(db_file))
    conn.execute("CREATE TABLE submissions (title TEXT, who TEXT, link TEXT)")
    conn.execute("INSERT INTO submissions VALUES('bell', 'amy', 'bell.mp3')")
    conn.commit()
    conn.close()
    fmt, headers, rows = parse_db_bytes(db_file.read_bytes(), "their.db")
    assert fmt == "sqlite"
    assert headers == ["title", "who", "link"]
    assert rows[0]["who"] == "amy"


def test_suggest_mapping_aliases_no_duplicates():
    from app.lite_import import suggest_mapping

    m = suggest_mapping(["Sound Name", "Play / Link", "Length (s)", "Notes", "URL", "Mystery"])
    assert m["Sound Name"] == "name"
    assert m["Play / Link"] == "file_url"
    assert m["Length (s)"] == "duration_seconds"
    assert m["Notes"] == "description"
    assert m["URL"] == ""  # file_url already taken by Play / Link
    assert m["Mystery"] == ""


def test_parse_rejects_garbage():
    from app.lite_import import parse_db_bytes

    with pytest.raises(ValueError):
        parse_db_bytes(b"", "empty.csv")
    with pytest.raises(ValueError):
        parse_db_bytes(b"\x00\x01\x02not a db", "junk.csv")


# ---------------------------------------------------------------------------
# End-to-end flow
# ---------------------------------------------------------------------------
def test_lite_import_end_to_end(data_dir, tmp_path):
    from fastapi.testclient import TestClient

    from app import lite_import
    from app.config import set_settings
    from app.main import app
    from app.processing import get_submissions

    incoming = tmp_path / "incoming"
    incoming.mkdir()
    tone = tone_bytes(seconds=2)
    lines = [
        "Sound Title,User,Audio Link,Status Note,Extra Code",
    ]
    for i in range(1, 8):
        (incoming / f"file{i}.mp3").write_bytes(tone)
        lines.append(f"row{i},fan{i},file{i}.mp3,waiting,X{i}")
    lines.append("brokenrow,fan8,missing.mp3,waiting,X8")
    csv_bytes = ("\n".join(lines) + "\n").encode()

    # Upload-back destination: a local directory outside the data dir.
    outdir = tmp_path / "finals"
    with TestClient(app, follow_redirects=False) as client:
        _admin_login(client)
        resp = client.post("/admin/lite/import", data={
            "csrf": _csrf_from(client.get("/admin/lite").text),
        }, files={"dbfile": ("their-subs.csv", csv_bytes, "text/csv")})
        assert resp.status_code == 303, resp.text
        confirm_url = resp.headers["location"]
        import_id = int(re.search(r"/admin/lite/(\d+)/confirm", confirm_url).group(1))

        page = client.get(confirm_url)
        assert page.status_code == 200
        assert "Sound Title" in page.text and "Extra Code" in page.text

        resp = client.post(confirm_url, data={
            "csrf": _csrf_from(page.text),
            "include": ["0", "1", "2", "3", "4"],
            "label": ["Sound Title", "User", "Audio Link", "Status Note", "Extra Code"],
            "map_field": ["name", "submitter", "file_path", "status", ""],
            "append_field": ["status", "file_url", "error", "review_note"],
            "source_base_path": str(incoming),
            "source_base_url": "",
            "output_format": "csv",
        })
        assert resp.status_code == 303, resp.text

    # First batch of 5 fetched + auto-processed into the review queue.
    rec = lite_import.get_import(import_id)
    assert rec["status"] == "confirmed"
    assert rec["fetched_rows"] == 5
    names = {r["name"]: r for r in get_submissions()}
    assert all(f"row{i}" in names and names[f"row{i}"]["status"] == "pending"
               for i in range(1, 6))
    assert all(f"row{i}" not in names for i in range(6, 8))

    # Configure upload-back and approve/reject through the real review form.
    with TestClient(app, follow_redirects=False) as client:
        _admin_login(client)
        resp = client.post("/admin/lite/upload-options", data={
            "csrf": _csrf_from(client.get("/admin/lite").text),
            "lite_upload_mode": "local",
            "lite_upload_local_path": str(outdir),
            "lite_upload_http_url": "",
            "lite_upload_http_token": "",
        })
        assert resp.status_code == 303, resp.text
        from app.config import get_setting
        assert get_setting("lite_upload_mode") == "local"

        def _review(row_id, action, note=""):
            return client.post("/admin/review", data={
                "csrf": _csrf_from(client.get("/admin").text),
                "submission_id": str(row_id), "action": action, "note": note,
                "command": "", "command_visibility": "", "gain_db": "0",
            })

        r1 = _review(names["row1"]["id"], "approve")
        assert r1.status_code == 303, r1.text
        assert (outdir / "row1.mp3").is_file()  # uploaded back on approval

        r2 = _review(names["row2"]["id"], "reject", note="too loud")
        assert r2.status_code == 303, r2.text

        # Export in the original layout with review results folded in.
        exp = client.get(f"/admin/lite/{import_id}/export?format=csv")
        assert exp.status_code == 200
        rows = {r["Sound Title"]: r for r in csv.DictReader(io.StringIO(exp.content.decode("utf-8-sig")))}
        assert rows["row1"]["Extra Code"] == "X1"               # preserved extra column
        assert rows["row1"]["Status Note"] == "approved"        # mapped status updated
        assert rows["row1"]["File URL"].endswith(os.path.join("finals", "row1.mp3"))
        assert rows["row2"]["Status Note"] == "rejected"
        assert rows["row2"]["Review Note"] == "too loud"
        assert rows["row6"]["Status Note"] == "waiting"         # not fetched yet: original kept

        # Next batch: rows 6, 7 process fine; row 8's download fails as an error row.
        resp = client.post("/admin/lite/fetch-next", data={
            "csrf": _csrf_from(client.get("/admin/lite").text),
            "import_id": str(import_id),
        })
        assert resp.status_code == 303, resp.text
    rec = lite_import.get_import(import_id)
    assert rec["fetched_rows"] == 8
    names = {r["name"]: r for r in get_submissions()}
    assert names["row6"]["status"] == "pending"
    assert names["brokenrow"]["status"] == "error"
    assert "could not download" in names["brokenrow"]["error"]


def test_lite_import_requires_login(data_dir):
    from fastapi.testclient import TestClient

    from app.main import app

    with TestClient(app, follow_redirects=False) as client:
        assert client.get("/admin/lite").status_code == 303
        resp = client.post("/admin/lite/import", files={
            "dbfile": ("x.csv", b"a,b\n1,2\n", "text/csv")}, data={"csrf": "nope"})
        assert resp.status_code == 303  # redirected to login, nothing imported
    from app.lite_import import list_imports

    assert list_imports() == []


def test_lite_defaults_are_classic_typed_identity():
    from app.config import DEFAULTS

    assert DEFAULTS["auth_mode"] == "typed"
    assert DEFAULTS["twitch_auth_required"] == "false"


def test_sample_import_and_continuous_export_file(data_dir):
    """Practice data needs no hosted files, and the import's DB file is a
    single file refreshed after batches/reviews — never one per batch."""
    from fastapi.testclient import TestClient

    from app import exports as exports_mod
    from app import lite_import
    from app.main import app
    from app.processing import get_submissions

    before = set(os.listdir(exports_mod.export_dir()))
    import_id = lite_import.create_sample_import()
    rec = lite_import.get_import(import_id)
    assert rec["detected_format"] == "csv"
    assert rec["total_rows"] == 7
    assert rec["source_base_path"]  # points at the generated sounds

    lite_import.save_layout(import_id, lite_import.layout_or_default(rec),
                            source_base_path=rec["source_base_path"], output_format="csv")
    summary = lite_import.fetch_next_batch(import_id)
    assert summary["fetched"] == 5 and summary["ready"] == 5
    names_now = {exports_mod.export_dir() and f for f in os.listdir(exports_mod.export_dir())}
    new_files = names_now - before
    assert len(new_files) == 1  # ONE current DB file, not one per batch/file
    current_name = summary["export_filename"]
    assert current_name in new_files
    current_path = os.path.join(exports_mod.export_dir(), current_name)
    text1 = open(current_path, encoding="utf-8-sig").read()
    assert "pending" in text1

    # Review one sound: the same file updates in place with the result.
    row = [r for r in get_submissions(status="pending") if r["name"] == "sample1"][0]
    from app.processing import review as proc_review
    updated = proc_review(row["id"], "reject", "test no", "admin")
    lite_import.on_submission_reviewed(updated)
    text2 = open(current_path, encoding="utf-8-sig").read()
    assert "rejected" in text2
    assert set(os.listdir(exports_mod.export_dir())) == before | {current_name}

    # Sample pack downloads as a zip with the CSV + all 7 WAVs.
    import zipfile as _zip
    pack = _zip.ZipFile(io.BytesIO(lite_import.build_sample_zip()))
    assert "sample-submissions.csv" in pack.namelist()
    assert sum(1 for n in pack.namelist() if n.endswith(".wav")) == 7

    with TestClient(app, follow_redirects=False) as client:
        _admin_login(client)
        # The sample import is practice-tagged: view it in practice mode.
        from app import auth as _auth
        _auth.set_practice_mode(_auth.get_account("admin")["id"], True)
        page = client.get("/admin/lite").text
        assert "Create sample test import" in page
        assert "Real-Time Log" in page
        assert "Download DB &amp; Files" in page
        # Admin is Simple by default now: the Lite page shows the Simple
        # sidebar (no Bots settings section); ADV Settings reveals it.
        assert "Load DB file" in page
        # Logout asks first (save-your-work reminder).
        assert "Make sure you have saved or exported" in page
        assert 'onsubmit="return confirm(' in page
        # First-run tutorial is showing until dismissed for good.
        assert "Welcome — quick tour" in page
        assert 'id="tutorial-dialog"' in page
        resp = client.post("/admin/tutorial/dismiss", data={
            "csrf": _csrf_from(client.get("/admin").text), "next": "/admin"})
        assert resp.status_code == 303
        page2 = client.get("/admin/lite").text
        assert "Welcome — quick tour" in page2  # markup exists for the Tutorial button...
        assert 'data-auto-open="1"' not in page2  # ...but no longer pops up on its own
        assert 'id="tutorial-open-btn"' in page2
        # Practice mode on + 2 of 7 sample rows still unfetched: the
        # sidebar offers exactly one fetch button (one consolidated
        # waiting box, never a box per import).
        dash = client.get("/admin").text
        assert "practice-leave-open" in dash  # really in practice mode
        assert lite_import.confirmed_batches_pending(practice=True)
        assert dash.count('action="/admin/lite/fetch-next"') == 1
        assert dash.count("Fetch Next Batch") == 1  # button only, no side text
        assert "side-next-text" not in dash
        assert "lite-next-bar" not in dash
        # ...fetching the rest leaves no fetch button anywhere.
        client.post("/admin/lite/fetch-next", data={
            "csrf": _csrf_from(dash), "import_id": str(import_id)})
        dash = client.get("/admin").text
        assert 'action="/admin/lite/fetch-next"' not in dash
        settings_page = client.get("/admin/settings?section=submissions").text
        assert "Turning this off: every sound goes straight into the review queue" in settings_page


def test_export_to_pc_only_skips_server_copy(data_dir):
    from fastapi.testclient import TestClient

    from app import exports as exports_mod
    from app.main import app
    from conftest import tone_bytes as _tb
    from app.processing import process_submission

    process_submission(name="pcsound", submitter="fan", description="d",
                       visibility="public", filename="x.mp3", data=_tb(seconds=1),
                       background=False)
    with TestClient(app, follow_redirects=False) as client:
        _admin_login(client)
        before = set(os.listdir(exports_mod.export_dir()))
        resp = client.post("/admin/exports/generate", data={
            "csrf": _csrf_from(client.get("/admin/exports").text),
            "format": "csv", "layout_id": "1", "db_basename": "submissions",
            "status_form": "1", "status": ["pending"],
            "dest": "pc",
        })
        assert resp.status_code == 200
        assert "pcsound" in resp.content.decode("utf-8-sig")
        assert set(os.listdir(exports_mod.export_dir())) == before  # nothing saved server-side


def test_suggest_mapping_twitch_and_discord_ids():
    from app.lite_import import suggest_mapping

    m = suggest_mapping(["Twitch ID", "Discord User ID", "Twitch Name"])
    assert m["Twitch ID"] == "twitch_id"
    assert m["Discord User ID"] == "discord_id"
    assert m["Twitch Name"] == "submitter"


def test_lite_fetch_respects_backup_rule_and_off_switch(data_dir, tmp_path):
    """One primary per viewer holds (later sounds become held backups)
    unless the import's backup rule is turned off."""
    from app import lite_import
    from app.config import set_settings
    from app.processing import get_submissions

    src = tmp_path / "src"
    src.mkdir()
    tone = tone_bytes(seconds=1)
    headers = ["name", "submitter", "file_path"]
    rows = [
        {"name": "first", "submitter": "samename", "file_path": "a.mp3"},
        {"name": "second", "submitter": "samename", "file_path": "b.mp3"},
    ]
    (src / "a.mp3").write_bytes(tone)
    (src / "b.mp3").write_bytes(tone)

    set_settings({"backups_enabled": "true"})
    imp1 = lite_import.create_import("one.csv", "csv", headers, rows)
    lite_import.save_layout(imp1, lite_import.layout_or_default(lite_import.get_import(imp1)),
                            source_base_path=str(src))
    lite_import.fetch_next_batch(imp1)
    by_name = {r["name"]: r for r in get_submissions()}
    assert by_name["first"]["status"] == "pending"
    assert by_name["second"]["status"] == "backup" and by_name["second"]["is_backup"] == 1

    # Rule off for this import: both go straight to the queue.
    rows2 = [
        {"name": "third", "submitter": "samename", "file_path": "a.mp3"},
        {"name": "fourth", "submitter": "samename", "file_path": "b.mp3"},
    ]
    imp2 = lite_import.create_import("two.csv", "csv", headers, rows2)
    layout2 = lite_import.layout_or_default(lite_import.get_import(imp2))
    layout2["backup_rule"] = "off"
    lite_import.save_layout(imp2, layout2, source_base_path=str(src))
    lite_import.fetch_next_batch(imp2)
    by_name = {r["name"]: r for r in get_submissions()}
    assert by_name["third"]["status"] == "pending"
    assert by_name["fourth"]["status"] == "pending"


def test_five_band_eq_clean_form_and_chain():
    from app.processing import clean_edits, edits_from_form
    from soundpipeline import build_edit_chain

    cleaned = clean_edits({"eq_60": -99, "eq_12k": 99, "eq_1k": 2})
    assert cleaned["eq_60"] == -12.0 and cleaned["eq_12k"] == 12.0 and cleaned["eq_1k"] == 2.0
    assert "eq_250" not in cleaned
    form_edits = edits_from_form({"edit_eq_60": "-3", "edit_eq_4k": "4"})
    assert form_edits["eq_60"] == -3.0 and form_edits["eq_4k"] == 4.0
    chain = build_edit_chain({"eq_60": -3, "eq_12k": 5})
    assert any("equalizer=frequency=60" in c for c in chain)
    assert any("equalizer=frequency=12000" in c for c in chain)
    # Legacy 3-band fields still render (saved presets from before).
    assert any("lowshelf=frequency=100" in c for c in build_edit_chain({"eq_low": 2}))


def test_sample_import_bypasses_backup_rule(data_dir):
    """Regression: after demo sounds are approved, re-fetching the
    practice pack must still reach the review queue — the sample
    import's pre-saved layout forces the backup rule off, so an
    approved fan1 primary cannot hold new demo sounds as backups."""
    from app import lite_import
    from app.processing import get_submissions, process_submission, review
    from conftest import tone_bytes

    old = process_submission(name="sample1-old", submitter="fan1", description="d",
                             visibility="public", filename="old.wav",
                             data=tone_bytes(seconds=1), background=False)
    review(old["id"], "approve", "", "admin")

    import_id = lite_import.create_sample_import()
    summary = lite_import.fetch_next_batch(import_id, 5)
    assert summary["ready"] == 5
    fans = [r for r in get_submissions(status="pending")
            if r["submitter"].startswith("fan")]
    assert len(fans) == 5
    assert all(not r["is_backup"] for r in fans)


def test_faq_lite_guide_sections_and_tutorial_links(data_dir):
    """The FAQ carries the full Lite guide with the anchors the
    tutorial modal, confirm page and Lite page deeplink into."""
    from fastapi.testclient import TestClient

    from app import auth, lite_import
    from app.main import app

    with TestClient(app, follow_redirects=False) as client:
        _admin_login(client)
        faq = client.get("/faq").text
        for anchor in ("lite-overview", "lite-importing", "lite-backup-rule",
                       "lite-fetching", "lite-review", "lite-db-download",
                       "lite-realtime-sheet", "lite-upload-back",
                       "lite-customize", "lite-troubleshooting"):
            assert f'id="{anchor}"' in faq, anchor
            assert f'href="#{anchor}"' in faq, anchor
        dash = client.get("/admin").text  # tutorial modal lives in base.html
        assert "/faq#lite-review" in dash
        assert "/faq#lite-backup-rule" in dash
        assert "/faq#lite-db-download" in dash
        assert "/faq#lite" in client.get("/admin/lite").text
        import_id = lite_import.create_sample_import()
        auth.set_practice_mode(auth.get_account("admin")["id"], True)
        confirm = client.get(f"/admin/lite/{import_id}/confirm").text
        assert "/faq#lite-backup-rule" in confirm
