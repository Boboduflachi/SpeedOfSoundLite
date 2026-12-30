# SpeedOfSound Lite — review-only edition

**For admins whose submissions were already collected somewhere else.**

The full SpeedOfSound lets viewers submit sounds through its own page.
The Lite edition skips that half entirely: the submissions already
happened on *your* site, and your site produced a **DB file** (usually a
spreadsheet) plus the sound files somewhere. Lite takes that DB file,
pulls the sounds in batches of five, and runs them through the same
review desk as the full version — play, edit, approve/reject — then
uploads the finished sounds back where you tell it to and hands you one
updated DB file with the results.

> This branch is **only** the Lite edition. It never merges into `main`
> (the full version). The submission-side pieces (submit page, Discord
> bot, Twitch sign-in) are scheduled for a later strip pass; until then
> they still exist in the code but Lite doesn't need them.

## Quick start

```bash
git checkout <lite-branch>
git pull
python run.py        # or: python3 run.py
```

Open the app, log in as admin. The first time, a short tutorial walks
you through the flow. Dismiss it for good with **"Got it — don't show
again"**, or bring it back anytime with the **Tutorial** button above
*View site / Log out* in the sidebar.

New installs default to the classic identity mode: people are known by
a typed Twitch username, **no Twitch sign-in required**. (If you
upgraded an older database, your saved settings still win — flip
*Identity mode* under Settings → Remote & identity.)

## The Lite flow, step by step

All of this lives under **Lite import** in the admin sidebar.

1. **Feed in the DB file.** Upload the file your site generated —
   CSV, TSV, XLSX, JSON or SQLite, detected automatically (a ZIP
   containing one works too). Nothing is downloaded yet.
2. **Confirm the layout.** Lite shows every column it found with a
   sample value. Match columns to standard fields (*Sound Name* →
   name, *Play / Link* → file URL, *Length (s)* → duration…), rename
   export headers, untick columns you don't want, and tick which
   review fields to append on export (status, final file URL, error,
   review note, command, duration, loudness, reviewed at/by). Columns
   you don't map are **preserved exactly as-is**. If the DB's file
   locations are relative, say what they're relative to (a server
   directory or a base URL) here.
3. **Review in batches of five.** Confirming fetches the first 5
   sounds from the locations recorded in your DB and runs them through
   the normal processing pass (loudness etc.) into the review queue.
   **Fetch next 5** on the Lite page pulls the next batch. Broken
   links become error rows you can see and retry — they never stop the
   batch.
4. **Approve / reject as usual.** The review desk is unchanged: play,
   waveform trimmer, EQ/dynamics/noise/gate/fades/speed tools, presets,
   fine loudness tune, trigger word + public/private.
5. **Finals upload back.** Set the destination once under
   **Upload-back destination** on the Lite page:
   - *Local directory* — approved finals are written there;
   - *HTTP PUT endpoint* — finals are PUT to your URL (trailing `/`
     appends the filename; optional bearer token).
   Leave it on *None* to keep finals in this app's storage only.
6. **Take the finished DB.** Each import keeps **one current DB file**
   that updates itself after every batch and every review — no new
   file per batch. Download it from the Lite page (**Export DB**) or
   from **Download DB & Files**. It uses your confirmed layout and
   format, with review results filled in.

### No test files handy?

On the Lite page, **Create sample test import** generates 7 practice
sounds inside this app (`data/lite-sample/`) plus a sample DB pointing
at them — the whole flow runs locally with nothing hosted anywhere.
**Download sample pack** gives you the same thing as a ZIP if you'd
rather unzip it on the server that runs the app (set the server
directory on the confirm screen to wherever you unzipped it).

## Pages, renamed to say what they do

| Page | What it's for |
|---|---|
| **Review queue** | The sounds waiting for your decision, 5 fetched at a time from a Lite import. |
| **All submissions** | Everything ever imported/recorded, any status. |
| **Lite import** | Feed a DB file in, confirm its layout, fetch batches, upload-back options, export. |
| **Real-Time Recording Sheet** | This app's own live log of every submission. Updates itself while you work. **Not** the file you import, and not a download — it's the behind-the-scenes record. |
| **Download DB & Files** | Make DB-file snapshots (CSV/XLSX/JSON/TSV) and ZIP bundles to take away — saved on the server and/or downloaded straight to your computer — plus reusable layouts and copies saved on the server. |
| **Settings → Twitch Bot Index setup** | The JSON index your Twitch bot reads. |

## Requirements

Same as the full version: Python 3.11+, `pip install -r requirements.txt`
(shipped ffmpeg fallback included; a system ffmpeg is preferred when
present). State lives in `data/` (SQLite DB, stored sounds, exports).
Run the test suite any time with `python -m pytest -q` and the smoke
check with `python scripts/smoke_test.py`.

## Troubleshooting

- **"File not found" on a row** — the location in the DB didn't resolve.
  Check the base directory/URL set when confirming the layout; the
  error row shows exactly which paths were tried.
- **Sound landed in Processing errors** — download or decode failed.
  The card shows why; **Retry processing** re-runs it from the
  preserved original.
- **Upload-back failures** — check Lite import → Upload-back
  destination. Failures are recorded on the import row and printed in
  the server log; the approval itself still stands.
- **Tutorial won't stop** — use **Got it — don't show again** in the
  popup (the ×/later buttons only close it for now). Bring it back
  with the sidebar **Tutorial** button.
- **Old settings trump new defaults** — defaults only apply to fresh
  installs. Change identity mode etc. under Settings.
