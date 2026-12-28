# SpeedOfSound

> **In short:** viewers submit short clips; every clip is **checked,
> loudness-normalized, repaired if needed, recorded, and reviewed** — with
> nobody hand-processing files one by one.

| | |
|---|---|
| **Submission page** | Built in — **or switched off, with your own site's page in front** |
| **Also accepts** | Pasted audio links · Discord DMs · `POST /api/jobs` · CLI batch files |
| **Hands back** | Bot JSON index · spreadsheet · CSV/XLSX/JSON/TSV + ZIP · finished file + webhook |
| **Configuration** | **63 runtime settings** · 3 deployment profiles · 10 module toggles |

Automated Twitch sound submissions and audio pipeline:

- **Checks** every clip (duration, full decode/playback)
- **Fixes** loudness and broken encodings automatically
- **Records** every submission, errors included
- **Reviews** in the browser, with editing tools
- **Exports** in whatever layout your downstream setup expects

---

## Main features

### No hand-processing per clip

Processing runs on arrival — no opening each file in an editor:

- Duration check (default max **10s**) and full decode/playback test
- Two-pass loudness normalization (default **-20 LUFS**, true-peak **-1.5 dBFS**)
- Broken encodings auto-repaired by transcode, then re-tested
- Output verified; failures saved with the exact ffmpeg **error**
- Spreadsheet sync, bot index, and ZIP bundles (DB file + sounds, lined up by
  the `File Path` column) generated automatically — no manual rows, renaming,
  or zipping
- Seasonal intake windows (switch + optional scheduled open/close); status
  checks and reviews keep working while intake is closed

### Review and edit in the browser

- Listen to the pending clip, then **trim, silence-trim, EQ, compress, limit,
  fade, or fine-tune loudness** with a live level meter
- Edits are **non-destructive** — the original upload is preserved
- Approving renders *original + edits*, with loudness normalization always last
- Approve/reject (rejection reasons reach the submitter), delete,
  search/filter history

### Our submission page is optional

> **Don't want our page? Turn it off.** The *Pipeline backend* profile switches
> the built-in public form off entirely — submissions then arrive from your own
> site, the Discord bot, or the CLI, while this app just processes, reviews,
> and exports.

| Setup | Submission page | Pipeline runs | Typical fit |
|---|---|---|---|
| **All-in-one** | Built in | This app | Default quick start |
| **Your page + this backend** | **Your existing site** | Headless, on a separate (even disposable) host | You already have a page/login; host the pipeline only for the submission window |
| **Batch only** | None | `soundpipeline` CLI/library anywhere | Bulk/local processing, no website |

Split setup, in flow:

```
VIEWERS ──▶ YOUR SITE's page ──▶ POST /api/jobs ──▶ SpeedOfSound pipeline
(separate host, ffmpeg here)        │                      │
                                    │   poll or signed     │ review queue
                                    └── webhook ◀──────────┘ + exports
                                        finished file: GET /api/jobs/<id>/file
```

- Jobs take a file upload **or** an `audio_url`, with an idempotent
  `external_id` (retries never duplicate)
- *Trusted assertion* mode: your page asserts the viewer's Twitch identity
  with one HMAC — no second OAuth login to build
- The Discord bot is likewise a separate stateless process on any host,
  forwarding to this app's API and storing nothing itself

### Configured for your setup — 63 settings, no code changes

All runtime admin settings, applied immediately (no redeploys):

| Area | Examples |
|---|---|
| **Audio** | Loudness target, true-peak ceiling, loudness range, format/bitrate/sample rate/channels, duration & size caps, allowed input types |
| **Storage** | Local directory or S3-compatible bucket |
| **Spreadsheet** | CSV, XLSX, Google Sheets, or web table — plus paths/IDs |
| **Exports / ZIP** | Extract & audio directories, DB file name, custom layouts (fields, order, headers) per format |
| **Intake & seasons** | Upload on/off, pasted links on/off + host allowlist, seasonal open/close + datetimes |
| **Discord bot** | API/admin tokens, per-user cooldown & pending caps, admin allowlist |
| **Remote backend** | Job API on/off, API token, webhook callback + signing secret, identity mode (typed / Twitch OAuth / trusted assertion) |
| **Security** | Session lifetime, login attempt limits, lockout duration |

Plus **3 deployment profiles** (*Full*, *Pipeline backend*, *Batch*) and
**10 module toggles** — flip any one and the profile becomes *Custom*;
disabled modules leave the admin navigation and stop running:

`public form` · `review` · `exports` · `spreadsheet` · `bot index` ·
`upload intake` · `URL intake` · `edit tools` · `remote API` · `Discord bot`

### Everything else

- **Viewer submissions** — name, Twitch username, description, public
  `!name` / private `#name` visibility, optional CITB checkbox; upload
  **or** pasted link (e.g. sndup.net)
- **Admin security** — strong-password login (PBKDF2 1.2M iterations), hashed
  sessions, CSRF, login rate-limiting/lockout
- **Exports** — CSV/XLSX/JSON/TSV, filters, ZIP bundles, re-downloadable files
- **Optional Discord bot** — DM-first submit/status, cooldown/pending caps,
  opt-in allowlisted admin commands
- **Optional Twitch sign-in** — require real Twitch login, or trust a typed
  username
- **Standalone engine** — stdlib+ffmpeg `soundpipeline` package: library + CLI
  (`python -m soundpipeline`), presets `twitch` / `twitch-loud` / `youtube` /
  `podcast`

---

## Requirements

- Python 3.10+
- **ffmpeg** on the host. If it is not on the `PATH`, the app falls back to the
  static ffmpeg bundled by the `imageio-ffmpeg` package (installed by default).
  You can also point it at a binary with the `SPEEDOFSOUND_FFMPEG` (or legacy `SOUNDTST_FFMPEG`) env variable.

## Quick start

```bash
pip install -r requirements.txt

# First run: create the admin account
export SOUNDTST_ADMIN_PASSWORD='Your-Strong-Password-123!'
python run.py
```

Then open **http://localhost:8000**.

If you skip `SOUNDTST_ADMIN_PASSWORD`, the app prints a notice and you create the
admin at **/admin/setup** with a strong password (12+ chars, mixing letter cases,
digits and symbols).

### Docker

```bash
docker build -t soundtst .
docker run -p 8000:8000 -e SOUNDTST_ADMIN_PASSWORD='Your-Strong-Password-123!' \
  -v "$PWD/data:/app/data" soundtst
```

## The submission lifecycle

| Status | Meaning |
|---|---|
| `pending` | Passed all automated checks, waiting for admin review |
| `approved` | Admin approved — included in exports and the bot index |
| `rejected` | Admin rejected (rejection reason stored in the review note) |
| `error` | Failed automated processing — the error field holds the reason |

## Exports in detail

**Layouts** — every format (CSV / XLSX / JSON / TSV) has a default layout. On
the Exports page you can create custom layouts: choose the fields, drag them
into order, and rename the headers. Set one as the format's default, and every
export of that format uses it. This lets the export match whatever column
layout your database expects.

**ZIP bundles** — pick a format + layout, apply filters (e.g. approved only),
and generate a ZIP. Its structure:

```
<extract_dir>/submissions.csv        <- generated DB file
<extract_dir>/<audio_subdir>/airhorn.mp3
<extract_dir>/<audio_subdir>/hype-clap.mp3
```

- `extract_dir` — the directory the ZIP extracts into (admin DB config,
  default `sounds`).
- `audio_subdir` — where audio files live inside the ZIP, relative to the DB
  file (default `sounds`).
- The DB file's `File Path` column contains `<audio_subdir>/<filename>`, so the
  files line up with the database and a consumer can resolve each sound.

Example: with `extract_dir=sounds` and `audio_subdir=audio`, extracting the ZIP
places `sounds/submissions.csv` and `sounds/audio/*.mp3`, and the CSV's
`File Path` column reads `audio/airhorn.mp3` — exactly relative to the DB file.

## Settings (admin panel → /admin/settings)

All 63 settings are configurable at runtime by the admin — no code changes or redeploys needed:

**Audio pipeline:** target loudness (LUFS), true-peak ceiling, loudness range,
output format/bitrate/sample rate/channels, max clip length, max upload size,
allowed input file types.

**Storage:** `local` (directory path) or `s3` (bucket, endpoint, region, keys,
public base URL).

**Spreadsheet:** `csv`, `xlsx`, `sheets` (Google Sheet ID + service-account
JSON path — needs the optional `google-api-python-client` package), or `web`
(on-site table only).

**Exports / ZIP:** ZIP extract directory, ZIP audio subdirectory, generated DB
file base name, export storage directory.

**Bot index:** enable/disable, output path.

**Security:** session lifetime, max failed logins, lockout duration, and a
password-change form.

## Security notes

- Admin password stored as salted PBKDF2-HMAC-SHA256 (1.2M iterations); sessions
  are opaque random tokens stored hashed server-side, in HttpOnly cookies.
- Login rate-limiting with IP-based lockout; CSRF protection on all forms.
- Upload size limits and file-type validation; storage keys are confined to the
  storage directory (path-traversal safe); only stored files are served.
- Put the site behind HTTPS (e.g. a reverse proxy) for production.

## Discord bot (optional)

`bot/discord_bot.py` is a thin, stateless, DM-first assistant for viewers:
`/submit` sends a sound into the same review queue from Discord DMs, and
`/status` reports pending/approved (with the final `!`/`#` trigger word) or
rejected-with-reason. It stores nothing itself — it forwards everything to
this site's bot API — so it can run on any host you choose (the same VPS as
the site, a free bot host like Kerit, or split/standby arrangements; only
one running instance per bot token at a time).

Setup:

1. In the admin panel → **Settings → Discord bot**: enable the bot API and
   **Generate** an API token. Copy it into the bot host's
   `SPEEDOFSOUND_API_TOKEN` environment variable.
2. Create a Discord application/bot at https://discord.com/developers/applications
   and set `DISCORD_BOT_TOKEN` in the bot host's environment (never commit it).
3. Set `SPEEDOFSOUND_API_URL` to this site's public base URL (or
   `http://127.0.0.1:8080` when both run on the same host).
4. Install and run: `pip install -r bot/requirements-discord.txt && python bot/discord_bot.py`

Anti-spam (configurable in Settings → Discord bot): per-user submission
cooldown and a cap on pending submissions per Discord user. Admin commands
(`/approve`, `/reject`) are **disabled by default**; enabling them requires
the separate admin toggle, an admin API token, *and* an allowlist of Discord
user IDs in Settings — see the warning there. Everything admin needs is
already in the web dashboard.

**Submission windows:** intake can be closed seasonally (Settings →
Submissions & limits → *New submissions*, with optional auto open/close
datetimes). When closed, the website form and the bot both refuse new
submissions, while status checks keep working.

## Modular pipeline & remote backend

The audio engine is a standalone package (`soundpipeline/`) — stdlib +
ffmpeg only — usable as a library or CLI inside this app or anywhere else:

```bash
python -m soundpipeline clip.wav --preset twitch                    # → clip.processed.mp3
python -m soundpipeline clip.wav --preset twitch-loud --trim-end 8 \
    --eq-high 2 --comp --limiter --fade-out-ms 300 --json            # full report as JSON
```

Presets: `twitch` (−20 LUFS/10s), `twitch-loud` (−16 LUFS), `youtube`
(−14 LUFS/60s), `podcast` (−16 LUFS/mono/3600s). Spec flags override any
preset value; edit flags (trim, silence trim, 3-band EQ, compression,
limiter, gain, fades) are the same ones the review screen uses.

**Deployment profiles & module toggles** (Settings → Deployment profile &
modules): the full SpeedOfSound site is one preset; *Pipeline backend*
and *Batch processor* presets trim it down, and every function — public
form, review queue, exports, spreadsheet sync, bot index, file/URL
intake, edit tools, Discord bot, Twitch sign-in, CITB, seasonal windows —
can be switched individually. Disabled modules leave the admin navigation
and stop running. Nothing is removed; it's configured per deployment.

**Approval-time edit tools**: each review card has an *Edit tools*
expander (trim, silence trim, EQ low/mid/high, compression
threshold/ratio/attack/release, peak limiter, fades). Edits are
non-destructive — the original upload is preserved, approval renders
original + edits with the loudness normalization always as the final
pass, and the browser preview covers gain/EQ/compression live.

**URL intake**: enable pasted links (Settings → Deployment profile &
modules → *Intake: pasted audio links*). Viewers who already hosted a
clip on sndup.net etc. paste the link instead of uploading; it's
downloaded immediately, HTTPS-only, from an admin allowlist of hosts
(`intake_url_hosts`, e.g. `sndup.net` or `.sndup.net` for subdomains),
streamed under the normal upload size cap, with every redirect
re-validated and private/local network addresses refused (SSRF guard).

**Remote backend mode** — for when the submission page lives on your
existing site host and this pipeline runs elsewhere (e.g. a temporary
VPS that only exists during submission windows):

1. Settings → Deployment profile: choose **Pipeline backend**, generate a
   **Remote API token**, and set the partner page's webhook URL + signing
   secret under *Remote backend & identity*.
2. The partner server (server-to-server HTTPS, `Authorization: Bearer
   <token>`) posts jobs:
   `POST /api/jobs` — multipart `name`, `twitch_username`, `description`,
   `visibility`, optional `external_id` (your job id; replays are
   idempotent), and either `file` or `audio_url`.
3. Track completion by polling `GET /api/jobs/<job_id>` (your
   `external_id` or our submission id), or receive signed webhooks:
   `POST` JSON to your callback URL with header
   `X-SpeedOfSound-Signature: sha256=<hex HMAC-SHA256 of the raw body>`
   (events `submission.processed`, `submission.reviewed`). Polling stays
   available as the reliable path; webhooks are best-effort.
4. Fetch each finished file back with `GET /api/jobs/<job_id>/file` so
   your host keeps the permanent copy. Before tearing the backend down,
   take the end-of-window archive from **Exports & ZIP** (DB file +
   sounds bundle) — the backend is disposable by design.
5. **Identity**: if your page already logs viewers in with Twitch, pick
   *Trusted assertion* instead of redoing OAuth. Your server signs
   `twitch_login`, `twitch_user_id`, `asserted_at` (unix seconds) as hex
   HMAC-SHA256 of `"login\nuser_id\ntimestamp"` under the shared
   `trusted_assertion_secret` and sends those fields plus
   `assertion_signature` with the job. We verify signature and a
   5-minute freshness window; the asserted login becomes the submitter.

The seasonal submission window, upload limits and loudness settings
apply to remote jobs exactly as they do to the website and Discord bot.

## Development

```bash
python -m pytest tests/ -q        # pipeline/engine, edits, intake, remote API, auth, storage, exports/ZIP, e2e, bot
python soundpipeline/   standalone pipeline engine (library + CLI, see above)
scripts/smoke_test.py      # end-to-end smoke test (generates real audio)
```

## Project layout

```
app/
  main.py          FastAPI routes (public site + admin + exports)
  processing.py    submission orchestration (validate → process → store → record)
  audio.py         shim re-exporting the standalone pipeline engine
  intake.py        pasted-link intake (allowlist, SSRF guard, size caps)
  remote.py        remote-job webhooks + trusted Twitch assertions
  storage.py       local / S3 storage backends
  spreadsheet.py   CSV / XLSX / Google Sheets / web-table backends
  exports.py       export formats, custom layouts, filters, ZIP bundles
  indexing.py      bot-ready JSON index generation
  auth.py          password hashing, sessions, CSRF, rate limiting
  config.py        settings defaults + DB-backed configuration
  database.py      SQLite schema and helpers
  templates/       Jinja2 UI
  static/          CSS
bot/
  twitch_bot.py    optional standalone Twitch bot (!name / #name)
  discord_bot.py   optional DM-first Discord bot (submit / status)
soundpipeline/   standalone pipeline engine (library + CLI, see above)
scripts/smoke_test.py
tests/
data/              runtime data (gitignored): DB, staging, processed files,
                   sounds, spreadsheets, bot index, exports
```
