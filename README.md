# SpeedOfSound

> **Lite branch:** this checkout is the review-only Lite edition — start
> with [README_LITE.md](README_LITE.md). The full version lives on `main`.

**Viewer clips go in. Stream-ready, level-matched sounds come out.**

Submissions can keep arriving through your existing site. SpeedOfSound
automates the routine work after submission: checking, processing, testing,
recording, and packaging each clip — work that was previously done by hand,
clip by clip.

- **Automated:** duration and decode checks, two-pass loudness normalization
  (default **-23 LUFS**), verification of the output, and
  spreadsheet/index/export generation. A file with encoding/decode errors is
  **not simply rejected** — the pipeline attempts to repair it by transcoding
  it to the target format and re-verifying the result; repaired clips continue
  to review, and unfixable ones are recorded with the exact error.
- **Still human:** the admin listens in the review queue, assigns the final
  `!`/`#` trigger, makes manual edits by hand when a clip needs them, and
  approves or rejects. The pipeline handles the routine processing; manual
  review and editing remain part of the process.

| | |
|---|---|
| **Submission page** | Built in — **or switched off, with your own site's page in front** |
| **Inputs** | File upload · pasted audio link · `POST /api/jobs` · CLI batch files · **optional** Discord DM |
| **Outputs** | Bot JSON index · spreadsheet (CSV/XLSX/Sheets/web) · CSV/XLSX/JSON/TSV + ZIP · finished file back via API — **layouts, columns, and paths fully configurable to match your database** |
| **Configuration** | **76 runtime settings** · 3 deployment profiles · 10 module toggles — no code changes |

> **Switching storage backends is safe.** New files use the selected backend
> (Local or S3-compatible), and files stored earlier stay reachable — every
> read (file serving, ZIP exports, manual-edit renders, the bot index) checks
> the selected backend first, then the other one. No copying or migration
> step is needed, and manual edits at approval work on either backend.

## Contents

1. [Quick start](#quick-start)
2. [Server requirements & free hosting](#server-requirements--free-hosting)
3. [What happens to a clip](#what-happens-to-a-clip)
4. [Three ways to run it](#three-ways-to-run-it)
5. [Configuration](#configuration)
6. [Exports and recording](#exports-and-recording)
7. [Discord bot (optional)](#discord-bot-optional)
8. [Remote backend mode](#remote-backend-mode)
9. [URL intake](#url-intake)
10. [Standalone pipeline CLI](#standalone-pipeline-cli)
11. [Security](#security)
12. [Development](#development)
13. [Project layout](#project-layout)

---

## Quick start

**You need:** Python 3.10+ and [ffmpeg](https://ffmpeg.org) on the host.
No ffmpeg installed? The app falls back to the static binary bundled with the
`imageio-ffmpeg` package (installed by default), or use
`SPEEDOFSOUND_FFMPEG=/path/to/ffmpeg` (legacy `SOUNDTST_FFMPEG` also works).

```bash
pip install -r requirements.txt

# First run: create the admin account from a strong password
export SOUNDTST_ADMIN_PASSWORD='Your-Strong-Password-123!'
python run.py
```

Open **http://localhost:8000** — viewers land on the submission page, you log
in at **/admin** (username `admin` when created from the env var above).

Skip `SOUNDTST_ADMIN_PASSWORD` and the app prints a notice instead: create the
admin at **/admin/setup** (12+ characters, at least 3 of: lowercase, uppercase,
digits, symbols).

Two gotchas: typing `SOUNDTST_ADMIN_PASSWORD='…'` on its own line does **not**
export it to other programs — use the `export` form above (or put it on the
same line as the command: `SOUNDTST_ADMIN_PASSWORD='…' python run.py`). And on
GitHub Codespaces you never have to type it at all: add a Codespaces secret
named `SOUNDTST_ADMIN_PASSWORD` (repo **Settings → Codespaces → Secrets**) and
GitHub injects it into every new Codespace terminal automatically. Change the port with `SOUNDTST_PORT=8080`, and the data
directory (database, uploads, outputs — default `./data`) with
`SOUNDTST_DATA_DIR=/somewhere/else`.

### Docker

```bash
docker build -t speedofsound .
docker run -p 8000:8000 -e SOUNDTST_ADMIN_PASSWORD='Your-Strong-Password-123!' \
  -v "$PWD/data:/app/data" speedofsound
```

The image includes ffmpeg and the pipeline package; `/app/data` is a volume —
mount it somewhere permanent.

### Server requirements & free hosting

The workload is bursty rather than heavy: one background worker runs ffmpeg
loudness normalization per submitted clip (short clips, seconds of CPU each),
SQLite serves the database, and disk use grows with the stored sound library
(a 10-second clip is roughly 250 KB as mp3).

| Resource | Minimum | Recommended |
|---|---|---|
| CPU | 1 vCPU (burstable/shared cores are fine) | 2 vCPU |
| RAM | 1 GB | 2 GB |
| Disk | 20 GB | 40 GB+ (SSD) |
| OS / runtime | 64-bit Linux (x86-64 or ARM), Python 3.10+, ffmpeg | same |

Submissions typically only open for short windows (24–48 hours, once or twice
a year), and free tiers are an easy fit for that pattern:

- **[Oracle Cloud Always Free](https://www.oracle.com/cloud/free/)** — the
  best fit: an ARM instance up to 2 OCPU / 12 GB RAM with 200 GB of storage,
  comfortably above the recommended spec, free indefinitely. A credit/debit
  card is required at signup for identity verification only — it is not
  charged while you stay within the Always Free limits (prepaid/virtual
  cards are rejected). Caveats: signup capacity is sometimes exhausted
  ("out of host capacity" — retry later or pick another region), and Oracle
  may reclaim instances it deems idle.
- **[Google Cloud Free Tier](https://cloud.google.com/free/docs/free-cloud-features)**
  — one always-free `e2-micro` VM (1 GB RAM, 30 GB disk) in three US regions:
  meets the minimum, though its sustained CPU share is small, so processing
  runs slower. The $300 / 90-day trial credit covers short windows trivially.
  Note a public IPv4 address costs roughly $3.65/month (IPv6 is free).
- **[AWS Free Tier](https://aws.amazon.com/free/)** — no always-free VM, but
  new accounts receive credits (up to ~$100 for up to six months) that cover
  a small EC2 instance for the occasional 24–48 hour window many times over.

Truly card-free free tiers exist on PaaS hosts (e.g. Railway, Render), but
they currently cap RAM at ~512 MB — below the minimum above — and lack
persistent disk, which this app needs (SQLite database and stored sounds).
For a submission window, prefer one of the three hosts above.

## What happens to a clip

Every submission, however it arrives, runs the same automated pipeline:

1. **Validate** fields, file size, and extension
2. **Probe duration** — rejects anything over the max (default **10s**)
3. **Decode test** — fully plays the file back; corruption is caught here
4. **Normalize (and repair)** — two-pass loudness to target (default
   **-23 LUFS**, true-peak ceiling **-1.5 dBFS**), encoded to the output
   format (default MP3, 192 kbps, 44.1 kHz, stereo). If the decode test
   failed, this step is also the repair attempt: the file is transcoded into
   the target format anyway and then re-verified. Repaired clips continue to
   review as `pending`; only genuinely unfixable files end as `error`
5. **Verify** the result — decode test, duration, and measured loudness
6. **Store** the file (local disk or S3)
7. **Record** the row — including an `error` field with the exact ffmpeg
   reason whenever anything fails
8. **Sync** the spreadsheet and the bot-ready index

| Status | Meaning |
|---|---|
| `processing` | Recorded and queued — the automated pipeline is running on a background worker (usually a few seconds) |
| `pending` | Passed the automated checks, waiting in the review queue |
| `approved` | Approved — in exports, the spreadsheet, and the bot index |
| `rejected` | Rejected, with the admin's reason stored |
| `backup` | Held backup sound — processed, but outside the review queue until promoted (each user has one primary sound; extras are held as backups) |
| `error` | Failed validation or processing — including files that could not be repaired; the error field says why. The original upload is kept, so the admin can download it or retry processing after fixing a setting |

**Review is a listen-and-click job.** The queue shows one submission at a
time, full-width, with Previous/Next arrows to move through it (unfinished
cards keep their edits when you arrow away and back). The admin plays the
clip in the browser, assigns the final trigger word (`!name` public,
`#name` owner-only), and can first fix it with non-destructive edit tools:
a waveform trimmer (drag the edges, or stop playback and cut at the
playhead), silence trim, 3-band EQ plus high/low-pass filters, compression,
peak limiter, noise reduction, noise gate, fades, speed, and loudness
fine-tune with a live level meter. The original upload is preserved;
approving renders *original + edits* with loudness normalization always
last, so edits never fight the loudness target — on either storage backend.
(Rejection reasons are shown back to the submitter.) An approved sound can
be sent back from **All submissions** (*Send back to review*) to re-enter
the queue for re-editing; the spreadsheet and bot index resync to match.

Viewers suggest a name and a `!`/`#` visibility; the admin's word is final.
The web form also offers a **Twitch sign-in** requirement (when enabled) —
see [Configuration](#configuration).

**Seasonal windows:** submissions typically open only once or twice a year, so
intake has a master switch plus optional scheduled open/close datetimes
(naive datetimes are UTC). Closing intake stops the web form, remote jobs,
and the Discord bot (when enabled) — status checks and reviews keep working. All three intake
paths enforce the same window, size cap, and loudness settings.

## Three ways to run it

The built-in submission page is **optional**. Pick the shape that fits:

| Setup | Submission page | Pipeline runs | Review & exports |
|---|---|---|---|
| **All-in-one** | Built in | This app | Built-in admin panel (default) |
| **Your page + this backend** | **Your existing site** — ours switched off | Headless, on a separate host | Here, by default (*Pipeline backend* profile) |
| **Batch only** | None | `soundpipeline` CLI/library anywhere | Exports page for archiving; no web UI needed |

> **Don't want our page? Turn it off.** The *Pipeline backend* profile
> (`module_public_form = false`) removes the built-in form and its nav entry.
> Submissions then arrive from your own site's page, the CLI, or — only if
> you enable it — the optional Discord bot, while this app keeps processing,
> review, and export duties.

Split setup, in flow:

```
VIEWERS ──▶ YOUR SITE's page ──▶ POST /api/jobs ──▶ SpeedOfSound pipeline
(separate host, ffmpeg here)        │                      │
                                    │   poll or signed     │ review queue
                                    └── webhook ◀──────────┘ + exports
                                        finished file: GET /api/jobs/<id>/file
```

- Jobs accept a file upload **or** an `audio_url`, with an idempotent
  `external_id` (retries never duplicate a job)
- *Trusted assertion* mode: your page already logged the viewer in with
  Twitch, so it asserts that identity with one HMAC — no second OAuth flow
- This job API is the **default** integration, not the only one: the partner
  deployment chooses token header, webhook events, job-id requirement,
  file-delivery mode, intake types, and identity mode in
  Settings → Remote backend & identity (polling always works)
- Full integration steps, auth, and webhook format:
  [Remote backend mode](#remote-backend-mode)

Optional extra: the Discord bot is a separate stateless process on any host,
forwarding everything to this app's API and storing nothing itself. It is an
additional way in if you want one — site/API submissions never depend on it.

## Configuration

**76 settings, all runtime admin settings** (Settings → `/admin/settings`,
stored in the database, applied immediately — no redeploys, no config files):

| Panel | What it controls |
|---|---|
| **Audio pipeline** | Loudness target, true-peak ceiling, loudness range, output format/bitrate/sample rate/channels, max clip length, upload size cap, allowed input types (MP3 only by default — allow more here) |
| **File storage** | Local directory or S3-compatible bucket (bucket, endpoint, region, keys, public base URL). Switching is non-destructive: reads fall back to the other backend, so old files stay reachable |
| **Spreadsheet** | Backend: CSV, XLSX, Google Sheets, or web table — plus paths/IDs and which columns appear, in which order (`spreadsheet_columns`) |
| **Bot index** | Output path for the approved-sounds JSON index (off by default; on/off is the Deployment module toggle) |
| **Submissions & limits** | Seasonal open/close switch and **UTC** datetimes, Twitch sign-in requirement and OAuth credentials, public site base URL for generated links |
| **Discord bot** | Bot API on/off, tokens, per-user cooldown and pending caps, admin-command toggle and allowlist |
| **Deployment profile & modules** | Profile preset plus 10 individual module toggles (below) |
| **Remote backend & identity** | Job API on/off, API token + which header it arrives in, webhook URL/secret + which events are sent, whether the partner must send a job id, finished-file delivery (fetch vs direct URL), identity mode (typed username / Twitch OAuth / trusted assertion) |
| **Exports / ZIP** | ZIP extract directory, ZIP audio subdirectory, DB file name, export directory |
| **Security** | Session lifetime, login attempt limits, lockout duration, password change |

Defaults worth knowing: **-23 LUFS** target, **-1.5 dBFS** true peak, loudness
range **11**, MP3 **192 kbps / 44.1 kHz / stereo**, max **10s** per clip,
**5 MB** upload cap, sound names up to **20** characters, spreadsheet = CSV, bot index **on**, submissions **open**,
**Twitch OAuth sign-in on** (disable in Settings), one sound per viewer with backups **on** (max 10 sounds waiting per viewer), URL intake **off** (allowlist default
`sndup.net`), remote API **off** (when on: either token header, both webhook
 events, partner job id optional, files fetched via the API), Discord bot **off**.

### Deployment profiles and module toggles

Three one-click presets over the toggles — flipping any toggle afterwards
switches the profile to *Custom*:

| Profile | Shape |
|---|---|
| **Full** | Everything the website offers: public form, review, exports, spreadsheet, bot index, uploads, edit tools |
| **Pipeline backend** | Built-in page **off**; spreadsheet and bot index off; URL intake, remote job API, review, and exports on — the split-deployment backend |
| **Batch** | No public form, no review queue, no spreadsheet/bot index; exports and the remote API stay for archiving and job intake |

Toggles (disabled modules leave the admin navigation; review/exports also refuse their endpoints when off):
`public form` · `review` · `exports` · `spreadsheet` · `bot index` ·
`upload intake` · `URL intake` · `edit tools` · `remote API` · `Discord bot`

## Exports and recording

Everything is recorded automatically on each submission, approval, rejection,
or delete. The output files themselves are **fully configurable to line up
with your downstream database**: export layouts choose the fields, their
order, and their header names per format; ZIP extract/audio directories and
the DB file name are settings; the spreadsheet backend, paths and column list, the
bot-index path, storage location, and audio output specs
(format/bitrate/sample rate/channels) are all settings too — if a chosen
sample rate or bitrate isn't valid for the output codec (e.g. Opus only
accepts 8/12/16/24/48 kHz), the engine snaps to the nearest supported value
instead of failing the submission. (The one fixed
schema is the bot-index JSON itself.) The shipped defaults are just a starting
point:

- **Spreadsheet** (admin → Spreadsheet, alongside Exports) — the *live*
  recording, rewritten on every submission/status change: `csv` (UTF-8 BOM,
  Excel-friendly), `xlsx` (playable hyperlink column), `sheets` (Google
  Sheets via service account; needs the optional
  `google-api-python-client`/`google-auth` packages from `requirements.txt`),
  or `web` (on-site table only, always available). Its backend and column
  list are configured on its own page — changing them does not affect export
  layouts, and vice versa: exports are manual, filtered snapshots generated
  on demand.
- **Bot index** — approved sounds only, written to `bot_index/sounds.json`
  (under the data directory by default; path configurable) and served live at
  `/api/sounds.json`. The unauthenticated HTTP feed never contains server
  filesystem paths, and private sounds' `file_url` is withheld there — the
  index *file* (for a bot running where the files are) keeps both:

  ```json
  {
    "generated_at": "2026-12-28T…",
    "count": 1,
    "sounds": [
      { "name": "airhorn", "owner": "someviewer", "public": true,
        "file_url": "…", "local_path": "…", "description": "…" }
    ]
  }
  ```

- **Exports** (admin → Exports) — **CSV, XLSX, JSON, TSV**, each with a default
  layout. Create **custom layouts** (choose fields, reorder, rename headers),
  mark one per format as default, and filter by status/visibility/search.
  The status filter defaults to **Approved only**; choosing *All* (or
  pending/rejected) is always allowed but shows a warning, since unapproved
  sounds and their files would be included. Generated files can be
  re-downloaded from the Exports page.

**ZIP bundles** package the DB file together with the matching sound files,
laid out so the paths line up:

```
<extract_dir>/submissions.csv        <- generated DB file
<extract_dir>/<audio_subdir>/airhorn.mp3
<extract_dir>/<audio_subdir>/hype-clap.mp3
```

The DB file's `File Path` column contains `<audio_subdir>/<filename>` —
relative to the DB file — so whatever consumes the bundle can resolve each
sound. Both directories and the DB base name are settings (defaults:
`extract_dir=sounds`, `audio_subdir=sounds`, basename `submissions`).

Storage is **local disk** by default or **S3-compatible** (AWS S3, Backblaze
B2, …; needs `boto3`, commented in `requirements.txt`) — switchable in
settings, no restart required. A switch only changes where *new* files go:
reads try the selected backend first and fall back to the other one, so files
stored before the switch keep working everywhere (playback, ZIP exports,
manual-edit renders, bot index) with no copying step. The same applies when
you change the local directory or the S3 bucket: the previous location is
remembered and still read from.

## Discord bot (optional)

Optional add-on, **off by default** — submissions have never needed Discord
and still don't. Enable it only if you want viewers to *also* be able to
submit and check status from Discord DMs, on top of the site/API intake.

`bot/discord_bot.py` is a stateless, DM-first assistant that lives entirely
on this app's bot API — it stores nothing itself and can run on any host
(including the same machine as the site; one running instance per bot token).

| Command | What it does |
|---|---|
| `/submit` | Send a sound (name, Twitch username, file, visibility, description) into the same review queue |
| `/status` | Report pending, approved (with the final `!`/`#` trigger), or rejected-with-reason |
| `/help` | What the bot does |
| `/approve`, `/reject` | Admin review from Discord — **off by default** (below) |

Setup:

1. Admin panel → **Settings → Discord bot**: enable the bot API and set or
   generate the API token. Copy it to the bot host's `SPEEDOFSOUND_API_TOKEN`.
2. Create a bot at <https://discord.com/developers/applications> and set
   `DISCORD_BOT_TOKEN` on the bot host (never commit it).
3. Set `SPEEDOFSOUND_API_URL` to this site's public base URL (defaults to
   `http://127.0.0.1:8080` for same-host setups — change it if your port
   differs).
4. Run it: `pip install -r bot/requirements-discord.txt && python bot/discord_bot.py`

Anti-spam is in settings: per-user cooldown (default **60s**) and a cap on
pending submissions per Discord user (default **3**). Admin commands stay
**disabled** until all three are set: the admin toggle, a separate admin API
token (`DISCORD_ADMIN_API_TOKEN` on the bot host), **and** an allowlist of
Discord user IDs in settings — the site re-checks the list on every call.

## Remote backend mode

For when the submission page lives on your existing site and this pipeline
runs elsewhere — e.g. a temporary VPS that only exists during the submission
window, torn down afterwards.

**Setup (this app):** Settings → Deployment profile: choose **Pipeline
backend** (which switches the built-in public form off), enable the remote
API, and generate a **Remote API token**. Then configure the integration to
suit the partner page under *Remote backend & identity*: which token header
it sends, whether it must include a job id, whether finished files are
fetched via the API or handed back as a direct URL, which webhook events it
receives (or polling only), and how identity is established. Defaults match
the original pipeline (either header, both events, job id optional, fetch
delivery). Set the partner's webhook callback URL + signing secret if
webhooks are on (leave the secret blank to sign with the API token itself).

**Jobs (partner server, server-to-server HTTPS):**

| Part | Detail |
|---|---|
| Auth | The deployment's configured header: `Authorization: Bearer <token>`, `X-SpeedOfSound-API-Token`, or either (default) |
| Create | `POST /api/jobs` — multipart: `name`, `twitch_username`, `description`, `visibility`, optional `external_id` (your job id; a replay returns the existing job instead of re-processing — required only if the deployment sets *Require the partner's job id*), and either `file` or `audio_url` (each can be disabled in deployment toggles). Processing runs on a background worker, so a new job answers **202** with `status: "processing"` — poll *Track* (or wait for the webhook) for `pending`/`error` |
| Track | `GET /api/jobs/<job_id>` — your `external_id` or our numeric submission id |
| Fetch | Default: `GET /api/jobs/<job_id>/file` — the finished sound, so your host keeps the permanent copy. With *Direct URL* delivery, job/status payloads (and webhooks) instead carry an absolute `file_url` (`file_delivery: "url"`) the partner can GET directly; the fetch endpoint still works |
| Push (optional) | Signed webhook JSON to your callback URL for the selected events — `submission.processed`, `submission.reviewed`, both (default), or none/polling-only (jobs must carry an `external_id`), header `X-SpeedOfSound-Signature: sha256=<hex HMAC-SHA256 of the raw body>` (plus `X-SpeedOfSound-Event` / `-Job-ID` / `-Delivery`). Best-effort by design — polling stays available as the reliable path |

**Identity:** if your page already logs viewers in with Twitch, choose
*Trusted assertion* instead of redoing OAuth. Your server signs
`twitch_login`, `twitch_user_id`, and `asserted_at` (unix seconds) as hex
HMAC-SHA256 of `"login\nuser_id\ntimestamp"` under the shared
`trusted_assertion_secret`, and sends those fields plus `assertion_signature`
with the job. The message is canonicalized before signing: login lowercased
and trimmed, user id trimmed, timestamp as plain integer seconds (so
`1700000000.0` and `1700000000` sign identically) — match that exactly if you
build the message by hand. Signature and a 5-minute freshness window are verified; the
asserted login becomes the submitter (it overrides any typed username).

Seasonal windows, upload limits, and loudness settings apply to remote jobs
exactly as elsewhere. And because the backend is disposable by design: take
the end-of-window archive from **Exports & ZIP** (DB file + sounds) before
tearing it down.

## URL intake

Viewers who already hosted a clip on sndup.net (etc.) can paste the link
instead of uploading. Both pasted links and direct file uploads are enabled
by default (flip *Intake: pasted audio links* / *Intake: direct file
uploads* under Settings → Submissions & limits); the
link is downloaded immediately and then processed like any upload:

- **HTTPS only**, no embedded credentials
- Host must match the `intake_url_hosts` allowlist (exact host, or a leading
  dot like `.sndup.net` for subdomains)
- Every redirect hop is re-validated; hosts resolving to
  private/loopback/link-local/reserved addresses are refused (SSRF guard)
- Streamed under the normal upload size cap

## Standalone pipeline CLI

The audio engine is a standalone stdlib+ffmpeg package (`soundpipeline/`) —
the same code the website uses, with no website attached. This is an
**operator tool, not a submission path**: viewers never touch it (they use
the website, the Discord bot, or a partner's page). It exists for jobs a web
UI is the wrong shape for:

- **Batch runs** — re-processing a whole folder of existing sounds at once
  (e.g. after changing the loudness target), with no server or uploads.
- **Automation** — scripts, cron jobs or CI steps that need deterministic
  loudness normalization on a schedule.
- **Debugging** — reproducing a processing failure outside the web process,
  or checking a file against a spec before it ever reaches the site.
- **As a library** — importing `process_file` into your own tooling
  (hand-editing clips one by one in a terminal is *not* the intended use).

Run it from the repository root:

```bash
python -m soundpipeline clip.wav --preset twitch                       # → clip.processed.mp3
python -m soundpipeline clip.wav --preset twitch-loud --trim-end 8 \
    --eq-high 2 --comp --limiter --fade-out-ms 300 --json              # full report as JSON
```

| Preset | Loudness | True peak | Max length | Bitrate | Channels |
|---|---|---|---|---|---|
| `twitch` (default) | -20 LUFS | -1.5 dBFS | 10s | 192 kbps | stereo |
| `twitch-loud` | -16 LUFS | -1.5 dBFS | 10s | 192 kbps | stereo |
| `youtube` | -14 LUFS | -1.0 dBFS | 60s | 192 kbps | stereo |
| `podcast` | -16 LUFS | -1.5 dBFS | 3600s | 128 kbps | mono |

Spec flags (`--lufs`, `--true-peak`, `--bitrate`, `--max-seconds`, …) override
any preset value; edit flags (trim, silence trim, 3-band EQ, compression,
limiter, gain, fades) are the same ones the review screen uses. As a library:

```python
from soundpipeline import process_file, PRESETS

result = process_file("in.mp3", "out.mp3", {**PRESETS["twitch"], "edits": {...}})
# result: ok, error, duration_seconds, loudness_lufs, raw_decode_ok
```

## Security

- Admin passwords: salted **PBKDF2-HMAC-SHA256** (1.2M iterations); sessions
  are opaque random tokens stored hashed server-side, in HttpOnly cookies
  (marked `Secure` whenever the request arrives over HTTPS); changing the
  password signs out every other session
- IP-based login rate-limiting with lockout (attempts and duration
  configurable), plus a 3× account-wide tier so rotating IPs can't grind the
  admin account indefinitely
- Dependencies carry security-fix minimums (Starlette ≥1.11.2 for the Dec
  2026 multipart/router advisories, aiohttp ≥3.14.4 in the bot requirements)
  — keep them; don't lower the floors in `requirements.txt`
- Treat the **database file as credential-equivalent**: API tokens and
  storage keys are stored in it (the admin UI masks them, but they are
  readable in the raw file). Restrict its permissions and back it up
  carefully
- Settings are validated on save (backend/mode companions, ranges, URL
  schemes, seasonal datetimes in UTC) so a broken combination is refused
  with the field named instead of failing later per-submission
- CSRF protection on forms; upload size limits and file-type validation;
  storage keys confined to the storage directory (path-traversal safe); only
  stored files are served
- Bot/remote APIs authenticate with scoped tokens (empty token = always
  rejected); webhooks are HMAC-signed (with one retry); URL intake is
  allowlist + SSRF-guarded, with each connection pinned to the validated IP
  (no DNS-rebinding window) and redirects re-validated hop by hop
- Spreadsheet/CSV/XLSX exports escape leading `=`, `+`, `-`, `@` in text
  cells so viewer-controlled text can't become formulas
- Sound files are served by their (guessed-from-the-name) keys on purpose —
  clips are meant to be played. The preserved *originals* are not reachable
  that way: they stay behind the admin download route. The unauthenticated
  `/api/sounds.json` feed contains no server paths and no private-sound URLs
- Put the site behind **HTTPS** (e.g. a reverse proxy) for production

## Development

```bash
python -m pytest tests/ -q    # engine, edits, intake, remote API, auth, storage, exports/ZIP, bots, e2e
python scripts/smoke_test.py  # end-to-end check against the real app (generates real audio; exits non-zero on failure)
```

## Project layout

```
app/
  main.py          FastAPI routes (public site + admin + bot/remote APIs + exports)
  processing.py    submission orchestration (validate → process → store → record)
  audio.py         shim re-exporting the standalone pipeline engine
  intake.py        pasted-link intake (allowlist, SSRF guard, size caps)
  remote.py        remote-job webhooks + trusted Twitch assertions
  storage.py       local / S3 storage backends
  spreadsheet.py   CSV / XLSX / Google Sheets / web-table backends
  exports.py       export formats, custom layouts, filters, ZIP bundles
  indexing.py      bot-ready JSON index generation
  auth.py          password hashing, sessions, CSRF, rate limiting
  config.py        settings defaults (76) + deployment profiles/modules
  database.py      SQLite schema and helpers
  templates/       Jinja2 UI
  static/          CSS
soundpipeline/     standalone pipeline engine (library + CLI, see above)
bot/
  discord_bot.py   optional DM-first Discord bot (submit / status / admin review)
  twitch_bot.py    optional standalone Twitch chat bot (!name / #name, stdlib only)
run.py             entry point (uvicorn, port from SOUNDTST_PORT)
Dockerfile         website image (ffmpeg included; data on a volume)
scripts/smoke_test.py
tests/
data/              runtime data (gitignored): DB, uploads, originals, sounds,
                   spreadsheets, bot index, exports
```
