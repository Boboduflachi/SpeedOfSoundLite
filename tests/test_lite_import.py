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
