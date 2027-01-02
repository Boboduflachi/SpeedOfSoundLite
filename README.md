# SpeedOfSoundLite

**A review desk for sounds that were already collected somewhere else.**

Your site took the submissions and produced a database file (usually a
spreadsheet) plus the sound files somewhere. SpeedOfSoundLite takes that
DB file, pulls the next five entries from it into a review queue (then
the next five when you fetch again, until every entry is pulled — five
is the batch size, not a limit), runs them through the full review
desk — play, trim, EQ, dynamics, noise/gate, approve/reject — then
hands you back **one updated DB file containing every entry from the
source file**, with results filled in for the ones already processed,
and can upload approved finals straight to a
destination you choose.

> This is the Lite edition's standalone repo. The full version (with its
> own public submit page for viewers) lives in the separate `soundtst`
> repo. Both share one engine — Lite vs. full is a Settings choice, not
> a fork — but this repo is never merged into the full version's `main`.

## Quick start

**Docker (recommended):**

```bash
docker build -t speedy-lite .
docker run -d --restart unless-stopped --name speedy-lite \
  -v "$PWD/data:/app/data" \
  -e SOUNDTST_ADMIN_PASSWORD='pick-a-strong-password' \
  -p 8000:8000 speedy-lite
```

**Native:** Python 3.11+ and ffmpeg on your PATH, then:

```bash
pip install -r requirements.txt
python run.py
```

Open <http://localhost:8000>, log in as `admin` (the env password only
seeds the account on first boot — change it under **Settings →
Security**). A short tutorial popup walks the flow the first time;
dismiss it for good with **"Got it — don't show again"**, or bring it
back anytime with the sidebar **Tutorial** button.

**No test files handy?** On the Lite page, **Create sample test
import** generates 7 practice sounds (`sample1`–`sample7`, by
`fan1`–`fan7`) inside the app plus a sample DB pointing at them — the
whole flow runs locally with nothing hosted anywhere. A downloadable
sample ZIP (CSV + WAVs) is on the same page if you'd rather unzip it
on the server yourself.

## The Lite flow, step by step

All of this lives under **Lite import** in the admin sidebar.

1. **Feed in the DB file.** Upload the file your site generated —
   CSV, TSV, XLSX, JSON or SQLite, detected automatically (a ZIP
   containing one works too). Nothing is downloaded yet.
2. **Confirm the layout.** Lite shows every column it found with a
   sample value. Match columns to standard fields (*Sound Name* →
   name, *Play / Link* → file URL, *Length (s)* → duration…), rename
   export headers (Labels), untick columns you don't want in your
   exported DB, and tick which review fields to append on export
   (status, final file URL, error, review note, command, duration,
   loudness, reviewed at/by). Columns you don't map are **preserved
   exactly as-is** in exports. If the DB's file locations are relative,
   say what they're relative to (a server directory or a base URL)
   here. You also pick the exported DB's format (CSV / XLSX / JSON /
   TSV) and this import's **backup rule** (see below). Reopen this
   screen any time to change the layout — unfetched rows and exports
   pick up the new mapping.
3. **Review in batches of five — as many batches as it takes.**
   Confirming fetches the first 5 sounds from the locations recorded
   in your DB and runs them through the normal processing pass
   (decode check, loudness measurement) into the review queue.
   **Fetch next 5 sounds** (sidebar, and the review page when a batch
   runs out) pulls the *next* five entries — fetch again for the next
   five after that, and so on until every entry has been pulled.
   Five is only the batch size, never a limit on how much of the DB
   you can work through. Broken links become error rows you can see
   and retry — they never stop the batch.
4. **Approve / reject as usual.** The review desk is unchanged:
   - **Info card** — name, public/private, submitter + Twitch ID,
     file, date, duration, loudness, description, and the
     **trigger word** field with its `!`/`#` prefix.
   - **Player** — play/pause, restart, time readout, **Loop** (loops
     the trim range), live loudness meter, spectrum + VU meters.
   - **Waveform** — click to seek, drag trim handles or ✂ In/✂ Out at
     the playhead, zoom with +/− or the mouse wheel.
   - **Tool cards** — Filters (high/low-pass), Dynamics
     (compression + limiter), 5-band EQ (drag while playing to hear
     it live; fine-tune step inside the card), Fades & speed, Trim
     options (auto-trim silence), Noise & gate. **Presets** apply
     ready-made combinations; Reset clears to the original.
   - **Nothing is baked in while you edit.** At approval the sound
     renders from the preserved original with your edits, and
     loudness normalisation runs last (−23 LUFS by default) so every
     sound sits at the same level.
   - **Approve / Reject** sets the trigger word / records a rejection
     reason (shown to the submitter on their next visit when their
     identity is known). **Send back** from the Recently processed
     panel returns any decided sound to the queue; the panel's
     **Log box** collects results and processing errors.
5. **Finals upload back.** Set the destination once under
   **Upload-back destination** on the Lite page:
   - *Local directory* — approved finals are written there;
   - *HTTP PUT endpoint* — finals are PUT to your URL (trailing `/`
     appends the filename; optional bearer token).
   Leave it on *None* to keep finals in this app's storage only.
   Upload-back failures are logged; the approval itself still stands.
6. **Take the finished DB.** Each import keeps **one current DB file**
   that updates itself after every batch and every review — no new
   file per batch. It always contains **every entry from your source
   DB file**: entries already processed carry their review results,
   entries not yet fetched keep their original values. Download it
   from the Lite page (**Export DB**) or from **Download DB & Files**
   (which can also bundle DB + sound files in a ZIP). It uses your
   confirmed layout and format.

## The backup rule (why some sounds wait)

One **primary** sound per viewer: if a viewer already has a sound
waiting or approved, their later sounds are held as **backups** —
fully processed, but kept out of the queue until the primary is
rejected/errors (earliest backup then promotes automatically) or you
promote one manually. Per-import on the layout screen you can follow
the app setting, always apply it, or switch it off for that import —
*"Never"* means every row is reviewed on its own. (The demo/sample
import forces it off, so practice sounds always reach the queue.)

## Pages, renamed to say what they do

| Page | What it's for |
|---|---|
| **Review queue** | The sounds waiting for your decision, 5 fetched at a time from a Lite import (or submitted directly). |
| **All submissions** | Everything ever imported/recorded, any status. |
| **Lite import** | Feed a DB file in, confirm its layout, fetch batches, upload-back options, export. |
| **Real-Time Recording Sheet** | This app's own live log of every submission (CSV / Excel file / Google Sheet, configured on its own page), with a columns picker and custom template fields. **Not** the file you import, and not the per-import Lite DB download. |
| **Download DB & Files** | Make DB-file snapshots (CSV/XLSX/JSON/TSV) and ZIP bundles to take away, plus reusable layouts. |
| **Settings → Twitch Bot Index setup** | The JSON index your Twitch bot reads. |

Full in-app guide: the **FAQ** page (`/faq#lite`) once the app is
running — every section above, in depth, with links.

## Deploying

- **Docker:** the included `Dockerfile` (Python + ffmpeg) is all you
  need; state lives in `data/` (SQLite DB, stored sounds, exports) —
  mount a volume there, as in the Quick start.
- **VM in a few commands:** `deploy/setup-vm.sh` installs Docker if
  needed, clones/updates this repo, builds, and starts the app;
  `deploy/teardown.sh` backs `data/` up to a tarball and stops
  everything. See **`GCP-RUNBOOK.md`** for the short-burst Google
  Cloud trial version (VM specs, exact paste-in commands).
- **Environment:** `SOUNDTST_ADMIN_PASSWORD` (first-boot admin seed),
  `SOUNDTST_DATA_DIR` (defaults to `./data`), `SOUNDTST_PORT`
  (default 8000). See `deploy/.env.example`.

## Requirements & development

Python 3.11+, `pip install -r requirements.txt` (a system ffmpeg is
preferred when present; a fallback is included). Run the entry point
with `python run.py` (or `uvicorn app.main:app`). Tests:
`python -m pytest -q`; smoke check: `python scripts/smoke_test.py`.

Layout: `app/` (web app: routes, pipeline, Lite import, exports),
`soundpipeline/` (ffmpeg audio engine + render chain), `deploy/`
(VM setup/teardown scripts), `tests/`.

## Troubleshooting

- **"File not found" on a row** — the location in the DB didn't resolve.
  Check the base directory/URL set when confirming the layout; the
  error row shows exactly which paths were tried.
- **Queue stays empty after fetching / only backups arrive** — the
  backup rule is holding sounds behind an existing primary. Set this
  import's backup rule to *Never* (layout screen), or turn backups
  off in Settings → Backup sounds.
- **Sounds show submitter "unknown"** — no column was mapped to
  *submitter*. Fix the mapping on the layout screen; unfetched rows
  pick it up.
- **Sound landed in Processing errors** — download or decode failed.
  The card shows why; **Retry processing** re-runs it from the
  preserved original.
- **Upload-back failures** — check Lite import → Upload-back
  destination. Failures are recorded and printed in the server log;
  the approval itself still stands.
- **Tutorial won't stop** — use **Got it — don't show again** in the
  popup (the ×/later buttons only close it for now). Bring it back
  with the sidebar **Tutorial** button.
- **Old settings trump new defaults** — defaults only apply to fresh
  installs. Change settings under Admin → Settings.
