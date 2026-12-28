# SpeedOfSound

Automated Twitch sound submission site. Fans submit short sound clips through a
web form; the app automatically checks, volume-equalizes, converts, and
play-tests every submission, records it with an error field if anything went
wrong, and gives the admin **flexible exports** — any format, admin-configurable
column layouts, plus ZIP bundles that package the sound files together with the
generated database file. **The site never interacts with the Pi** — it just
produces the files the streamer's custom bot consumes.

## Features

- **Public submission form** — sound name, Twitch username, short description,
  the audio file, and public (`!name`) or private (`#name`, owner-only) visibility.
- **Fully automated pipeline** (ffmpeg) — for every file:
  1. **Runtime check** — rejects clips longer than the configured maximum (default 10s).
  2. **Playback test** — fully decodes the file; any encoding/corruption problem is caught.
  3. **Loudness equalization** — every clip is normalized to the admin's target
     loudness (LUFS, configurable; default **-20 LUFS**, true peak -1.5 dBFS)
     using two-pass loudnorm.
  4. **Diagnosis + auto-fix** — if the file throws an error or won't play, the
     exact ffmpeg error is captured; the file is then transcoded to a clean MP3
     (default 192 kbps, 44.1 kHz) and re-tested automatically.
  5. **Verification** — the produced file is decode-tested, duration-checked, and
     its measured loudness confirmed against the target.
  6. **Flagging** — anything that still fails is saved with the error reason in
     its **error field**; the admin reviews it like any other submission.
- **Admin review panel** — strong-password login (PBKDF2 1.2M iterations, hashed
  sessions, CSRF protection, login rate-limiting/lockout), pending queue with an
  in-browser player, approve/reject with a rejection note, delete, and full
  settings.
- **Flexible exports** (admin panel → Exports):
  - **Formats:** CSV, XLSX (Excel), JSON, TSV — plus the always-current
    auto-synced spreadsheet.
  - **Default layouts** ship with every format; the admin can create **custom
    layouts** (pick fields, reorder them, rename headers) so exports match the
    column setup of their downstream database. One layout per format can be
    marked **default**.
  - **Filters** — export by status (e.g. only approved), visibility, or search
    by name/user.
  - **ZIP bundles** — package the generated DB file together with all matching
    sound files. The files line up: the DB's `File Path` column contains the
    audio path relative to the DB file, and everything extracts into a
    directory the admin configures (plus a configurable audio subdirectory).
- **Storage backends** — local server storage or S3-compatible cloud (AWS S3,
  Backblaze B2, etc.), switched in settings.
- **Bot-ready JSON index** — approved sounds are also exported to
  `bot_index/sounds.json` (and served at `/api/sounds.json`) as a ready-to-read
  file. An optional standalone Twitch bot (`bot/twitch_bot.py`, stdlib only) is
  included for convenience, but the site itself never touches the Pi.

## Requirements

- Python 3.10+
- **ffmpeg** on the host. If it is not on the `PATH`, the app falls back to the
  static ffmpeg bundled by the `imageio-ffmpeg` package (installed by default).
  You can also point it at a binary with the `SOUNDTST_FFMPEG` env variable.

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

All configurable at runtime by the admin — no code changes needed:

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

## Development

```bash
python -m pytest tests/ -q        # 24 tests: pipeline, auth, storage, spreadsheet, exports/ZIP, e2e, bot
python scripts/smoke_test.py      # end-to-end smoke test (generates real audio)
```

## Project layout

```
app/
  main.py          FastAPI routes (public site + admin + exports)
  processing.py    submission orchestration (validate → process → store → record)
  audio.py         ffmpeg pipeline (probe, decode test, loudnorm, verify)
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
scripts/smoke_test.py
tests/
data/              runtime data (gitignored): DB, staging, processed files,
                   sounds, spreadsheets, bot index, exports
```
