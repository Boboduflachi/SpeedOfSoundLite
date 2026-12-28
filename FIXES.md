# Fix list

> **Status: all 25 items fixed** (see *Resolution* at the bottom). Decisions
> taken with the owner: storage switches are **dual-read** (no copying);
> processing runs on a **background worker** with a real `processing` state
> (remote `POST /api/jobs` answers **202**, poll for completion); exports
> **default to Approved** but an explicit admin choice of All/pending/
> rejected is always honored (with a warning in the UI). Sound files stay
> fetchable by their trigger-name keys by design (clips are meant to be
> played; the owner's call) — what changed is that the public index no
> longer leaks server paths or private-sound URLs, and preserved *originals*
> are never web-addressable. Over-length clips are **not** auto-trimmed
> (silent shortening is worse than a clear error); the original is kept so
> the admin can retry after raising the limit.

Working list from a full-codebase review. Nothing here is fixed yet.
Ordered roughly by impact. “Hole” means: a feature does not do what the
UI, settings, or README imply under some configuration — usually silently.

Scope reviewed: submission pipeline, approval/edit rendering, storage
(local/S3), spreadsheet + bot-index recording, exports/ZIP, remote job
API + webhooks + identity, Discord/Twitch bots, auth/sessions, settings
validation, module/profile gates, templates/JS previews, Docker/entry
points, and README claims.

---

## P0 — core behavior silently wrong or missing

### 1. Manual approval edits do not render on S3 storage

- **Evidence:** `processing._render_approved_file` works on local file
  paths only. With non-local storage it raises for trim/EQ/compression/
  limiter/fades (clip stays `pending`), and for gain-only it returns no
  render while `review()` still records `applied_gain_db` — the stored
  audio never changes. The preserved original *is* saved to the bucket,
  but the renderer cannot read it back (storage layer has no read op).
- **Fix:** add `read()` to the storage interface (local + S3); download
  the original to a temp file, render, upload back under the same key.
  Cover gain-only too. Remove/retire the Local-storage warnings added
  to README + admin settings/dashboard once fixed.
- **Check:** fake-S3 test approves with edits + gain and asserts the
  stored bytes/duration/loudness actually changed.

### 2. “Output format” setting does not change the encoding

- **Evidence:** `process_submission` always renders to a temp `.mp3`;
  the saved key's extension is taken from `output_format`. Choosing WAV
  or M4A produces MP3 bytes in a `.wav`/`.m4a` file (wrong container,
  wrong advertised bitrate semantics for WAV).
- **Fix:** thread the target format into the spec/encode step (temp
  filename and encoder arguments must actually produce that container),
  or restrict the setting to MP3 until supported.
- **Check:** for each format setting, probe the stored output's real
  codec/container — not just its extension.

### 3. Switching storage backend (or local path) orphans existing files

- **Evidence:** file serving, ZIP export reading, bot-index
  `local_path`, and edit rendering all resolve through the *currently
  configured* backend/path. Files stored under the old backend become
  unreachable after a switch; there is no migration or warning.
- **Fix:** migrate objects on switch, or dual-read (try current backend,
  fall back to the other), or block/warn loudly in settings when
  submissions already exist.
- **Check:** submit under local → switch to S3 → file still plays,
  exports, and is fetchable (and vice versa).

### 4. Spreadsheet / bot-index sync failures are mostly invisible — and can 500 a submission

- **Evidence:** `sync_recording()` returns `(spreadsheet_error,
  index_error)` but insert/review/delete paths discard it. Only the
  undocumented `/admin/refresh` endpoint surfaces errors, and no admin
  page calls it. Worse, sync is not isolated: `sync_recording` resolves
  storage unconditionally (misconfigured S3 raises), and Google Sheets
  API errors are not `OSError`, so they propagate *after* the row is
  inserted — turning a recorded submission into a 500 (with duplicate/
  retry confusion).
- **Fix:** isolate recording sync from the submission response (never
  raise into intake), log failures, and show sync health/errors in the
  admin UI (wire up the refresh endpoint or a status banner).
- **Check:** break the spreadsheet backend (bad path / missing deps /
  bad credentials) and submit — submission still succeeds, admin sees
  the sync error.

### 5. “Private” sounds are publicly fetchable; public index leaks server paths

- **Evidence:** processed files are served unauthenticated at
  predictable keys (`/files/<slug>.mp3`, slug = trigger name).
  `/api/sounds.json` is also unauthenticated and includes *private*
  sounds' `file_url` plus absolute server `local_path` values.
- **Fix:** unguessable storage keys (or signed/expiring URLs) for
  private sounds; strip `local_path` (and private entries' URLs) from
  the public index payload; keep the rich index file for the local bot.
- **Check:** fetch `/api/sounds.json` anonymously — no server paths, no
  private-sound URLs; guess a private file URL — not fetchable.

### 6. Error submissions are dead ends; repair coverage has gaps

- **Evidence:** validation failures and processing failures record a
  row but retain **no audio** (staged temp file is deleted; uploads are
  never stored), so the admin cannot listen, trim-fix, or reprocess —
  despite sounds coming from sndup links whose `source_url` is stored
  but never surfaced for retry. Also: `process_file` returns an error
  before any repair attempt when duration can't be probed, and
  over-length clips fail before decode/repair/trim is considered.
- **Fix:** preserve the original (size-capped) for error rows too and
  add a reprocess/retry action (source URL or stored original); attempt
  transcode-repair when probing fails; decide whether over-length clips
  get an auto-trim-to-max attempt.
- **Check:** submit a corrupt-but-repairable file, an over-length file,
  and an unprobeable file — each either lands `pending` repaired or can
  be retried/fixed from the admin page.

### 7. Exports/ZIP default to “All statuses”

- **Evidence:** export and ZIP forms default the status filter to
  *All*, so a downstream bundle can silently include `pending` and
  `rejected` sounds (files included). The bot index is approved-only;
  exports have no equivalent guardrail or warning.
- **Fix:** default ZIP/DB exports to `approved`, and/or warn when the
  selection includes unapproved statuses.
- **Check:** generate a default ZIP — contains approved sounds only.

---

## P1 — configuration does not mean what it appears to mean

### 8. Settings save performs almost no cross-field validation

- **Evidence:** saving accepts S3 selected with no bucket and/or no
  `boto3` installed (failures surface per-submission as errors),
  Google Sheets selected without ID/deps/credentials, Twitch sign-in
  required without client ID/secret (blocks *all* submissions),
  Discord enabled with no token, callback URLs with non-HTTPS schemes,
  and invalid seasonal datetimes (silently ignored at runtime — see
  #13). Failures appear later, far from the setting that caused them.
- **Fix:** validate on save (and warn inline): required fields per
  backend/mode, dependency import checks, URL schemes, datetime parse.
- **Check:** each misconfiguration above is refused or loudly flagged
  at save time with the field identified.

### 9. Module toggles mostly hide UI; routes don't enforce them

- **Evidence:** `module_review` and `module_exports` are never checked
  in `main.py` — `/admin/exports` and its POSTs and `POST
  /admin/review` keep working when “disabled” (nav links hide, settings
  text claims modules “stop running”). Discord admin review also
  bypasses `module_review`.
- **Fix:** enforce in routes (403/redirect when off) or relabel the
  toggles honestly as navigation/UI visibility only.
- **Check:** with review/exports disabled, direct URLs and POSTs are
  refused (or the settings text no longer claims they stop).

### 10. Identity settings overlap and mislead per-surface

- **Evidence:** two independent switches (`twitch_auth_required` and
  `auth_mode`) both drive web-form Twitch requirement. In
  `twitch_oauth` mode, *remote* jobs still accept a typed username
  unverified (only `trusted_assertion` is checked) — the admin label
  “This site's Twitch sign-in” doesn't say that. Trusted assertion
  likewise only applies to remote jobs, not the web form.
- **Fix:** one identity model with per-surface clarity (web form vs
  remote API), and enforce/document what each mode actually verifies
  on each surface.
- **Check:** each mode's effect on web vs remote submissions is
  enforced as labelled, with a test per combination.

### 11. Remote/Discord submissions silently lose CITB and skip web-form validation limits

- **Evidence:** remote job creation hardcodes `citb=False` and the bot
  API has no CITB field, so API/Discord submissions can never carry the
  flag that web submissions (and exports/index) support. Name/
  description lengths are only browser-enforced on the web form; APIs
  accept unbounded values that later fail trigger validation at
  approval or bloat records.
- **Fix:** accept and validate `citb` (+ length caps) in the bot/remote
  APIs, or document CITB as web-form-only in settings/README.
- **Check:** a remote job with `citb=on` records CITB; over-long API
  fields are rejected with 400s.

### 12. No canonical public base URL; derived URLs break behind proxies this isn't configured for

- **Evidence:** the default Twitch redirect URI and remote
  direct-URL delivery (`remote_file_delivery=url`) are built from
  `request.base_url`. Behind a proxy/internal host that can yield
  unreachable absolute URLs. There is a Twitch-specific override but
  no general site-base-URL setting.
- **Fix:** add a site base URL setting used for generated absolute
  URLs (or document exact proxy requirements in settings).
- **Check:** behind a proxy with a public hostname, generated
  callback/file URLs use the public host.

### 13. Seasonal datetimes: timezone unstated, invalid values silently ignored

- **Evidence:** settings uses `datetime-local` inputs with no timezone
  label, but naive values are interpreted as **UTC**. An invalid
  stored datetime is skipped (`except: continue`) — the window just
  stays open/closed contrary to the admin's intent.
- **Fix:** label the fields “UTC”, validate on save, and surface
  parse failures.
- **Check:** set a window in a non-UTC timezone mindset — UI makes the
  UTC basis obvious; garbage input is refused at save.

### 14. “Fully configurable outputs” overclaims fixed schemas

- **Evidence:** export layouts are configurable, but the live
  spreadsheet is a hardcoded 12-column schema in fixed order (Google
  Sheets sync also hardcodes `A:L`, never deletes rows for
  removed/renamed submissions, and builds ranges from unquoted sheet
  titles). The bot-index JSON schema is likewise fixed. README/admin
  wording should not promise database-matching configurability for
  these surfaces.
- **Fix:** either make spreadsheet/index schemas configurable, or
  scope the claim to exports/ZIP/audio/storage paths; fix Sheets
  reconcile (delete stale rows) and title quoting.
- **Check:** delete/rename a submission — Google Sheet reflects it;
  docs match what is actually configurable.

### 15. Twitch bot index portability: absolute server `local_path` wins over `file_url`

- **Evidence:** the optional Twitch bot plays `local_path` first. An
  index generated on the backend host contains that host's absolute
  paths; copied to the Pi those don't exist and it never falls back to
  `file_url`. Playback also reports “Playing …!” even when the player
  command exits non-zero.
- **Fix:** prefer/existence-check paths, fall back to `file_url`,
  report player failure honestly; document co-location requirements.
- **Check:** index generated on host A, sounds on host B — bot plays
  via URL fallback or says why it can't.

---

## P2 — robustness, security hygiene, and misleading previews

### 16. Processing is synchronous inside the request; no queued state

- **Evidence:** web, bot, and remote submissions run the full ffmpeg
  chain (multiple subprocess passes, each up to 180s timeout) inside
  the HTTP request. Slow-pathological files can hang a request for
  minutes; clients may time out and retry (remote idempotency only
  helps when the partner sends `external_id`). The dashboard's
  “Processing” status filter can never match anything.
- **Fix:** background worker/queue with a real `processing` state, or
  at minimum tighter per-file budgets + documented timeout behavior.
- **Check:** a slow file doesn't hold the submit request open; status
  is observable while processing.

### 17. Web upload reads up to 32 MB into memory before size validation

- **Evidence:** the web form reads 32 MB regardless of the configured
  `max_upload_mb` (default 5); remote/bot paths correctly read
  max+1. Needless memory pressure on the public, unauthenticated form.
- **Fix:** cap the web read at configured max (+1) like the APIs.
- **Check:** oversized web upload is rejected streaming-style without
  buffering the whole body.

### 18. URL intake DNS check is resolve-then-connect (rebinding residual)

- **Evidence:** `validate_url` resolves and blocks private answers,
  then `urlopen` re-resolves by hostname — a rebinding authoritative
  server can answer public first, private second (noted in code
  comments, not in README).
- **Fix:** connect to the validated IP with proper Host/SNI, or
  document the residual risk where the SSRF guard is described.
- **Check:** rebinding test host cannot reach a private address.

### 19. Secrets at rest and in the admin page

- **Evidence:** all settings secrets (S3 keys, Twitch secret, API
  tokens, assertion secret) are stored plaintext in SQLite; the S3
  secret key field is `type="text"` (others are masked), though all
  values are rendered into the page HTML for the logged-in admin.
- **Fix:** mask the S3 secret field like the others; document that
  the DB file is credential-equivalent (backup/permissions guidance),
  or move secrets to env/encrypted storage.
- **Check:** no secret renders as readable text in settings HTML
  beyond masked password inputs.

### 20. Cookies lack the `Secure` flag

- **Evidence:** session, CSRF, submitter, rejection, and Twitch
  cookies are set with `httponly`/`samesite` but never `secure`, even
  though production is supposed to be HTTPS — cookie-downgrade leakage
  if the site is ever reachable over HTTP.
- **Fix:** set `Secure` whenever the request is HTTPS (or via a
  behind-proxy setting).
- **Check:** over HTTPS, `Set-Cookie` includes `Secure`.

### 21. Login lockout is IP-only

- **Evidence:** lockout counts failures per `request.client.host`.
  Behind a shared proxy/NAT, everyone shares one budget (admin
  self-DoS); rotating IPs bypass it. Forwarded-IP handling depends on
  server/proxy flags that aren't documented or configurable.
  Password change also doesn't invalidate existing sessions.
- **Fix:** account+IP counting, documented trusted-proxy handling,
  and session revocation on password change.
- **Check:** lockout behavior verified behind the documented proxy
  setup; old sessions die on password change.

### 22. Browser edit preview is approximate and partial — silently

- **Evidence:** the review preview simulates gain/EQ/compression via
  WebAudio only. Limiter, trims, fades, and silence-trim are not
  previewed (the note mentions trims/fades render-only, but not the
  limiter), and the simulation won't match ffmpeg's render exactly.
  On S3 this compounds #1 (preview heard ≠ file approved).
- **Fix:** label the preview “approximate — limiter/trims/fades apply
  on approval”, or render a true preview server-side.
- **Check:** admin UI states exactly what the preview does/doesn't
  include.

### 23. Original-preservation failure silently falls back to editing the processed copy

- **Evidence:** if saving the preserved original throws, it's swallowed
  (`original_key = None`) and later edits render from the already-
  processed file — while the UI/README say edits render “from the
  preserved original”. Quality/source mismatch with no admin signal.
- **Fix:** surface “original not preserved” on the review card (and
  fall back explicitly), or fail the edit approval with that reason.
- **Check:** force an original-save failure — review UI shows it.

### 24. Spreadsheet/CSV formula injection from viewer-controlled text

- **Evidence:** name/submitter/description flow unsanitized into CSV
  (and XLSX/Google Sheets) cells; values beginning `=`, `+`, `-`, `@`
  can become formulas when the admin opens the file.
- **Fix:** prefix-escape leading formula characters in spreadsheet and
  CSV export writers.
- **Check:** a description starting with `=` exports as inert text.

### 25. Assorted config-coherence and retention papercuts

- Duplicate bot-index switches (legacy `bot_index_enabled` *and*
  module toggle) — both must be on, explained only in small print.
- Discord bot's local attachment cap (`DISCORD_MAX_UPLOAD_MB`, default
  5) is independent of the site's `max_upload_mb` — silent mismatch
  either way.
- Generated export files accumulate forever (no retention/cleanup),
  and deleted submissions remain inside old export snapshots.
- Trusted-assertion canonicalization (login lowercased before signing)
  is only in the reference implementation — partner pages implementing
  the documented formula from scratch can mismatch on case.
- Webhook threads are daemonized fire-and-forget: a shutdown right
  after the response can lose a callback (polling is the documented
  reliable path, but worth a delivery log).

---

## Reviewed, no hole found (for the record)

- Every settings key (71) is both editable in the admin UI and wired
  into backend logic; no dead settings found.
- ZIP bundle internals line up (`File Path` relative to the DB file)
  and unreadable stored files fail the bundle loudly instead of
  silently omitting sounds.
- Token checks fail closed on empty configured tokens; remote/bot
  APIs are token-scoped; webhook signatures verified in tests.
- Local-storage upload → process → approve/edit → export → bot-index
  path is covered end-to-end by the test suite (52 passing at last
  run).


---

## Resolution (all items)

- **#1 S3 edits** — storage gained `read()`; approval renders from the
  preserved original fetched from whichever backend holds it and saves back
  on the current backend. Gain-only approvals re-render too. The admin
  "Local storage only" warnings are gone; README/settings/dashboard updated.
- **#2 output_format** — the engine really transcodes (mp3/wav/m4a/aac/ogg/
  opus/flac codec args in `soundpipeline/engine.py`); verified by magic
  bytes (RIFF/fLaC/ftyp) in tests.
- **#3 storage switch** — dual-read everywhere (file serving, ZIP, edits,
  bot index, remote file fetch, delete from both backends). Check passes
  both directions.
- **#4 sync failures** — `sync_recording` never raises (Google Sheets API
  errors included), logs, and the dashboard shows a "Recording sync problem"
  banner from `last_sync_errors()`.
- **#5 private/index** — `/api/sounds.json` strips `local_path` always and
  private `file_url`s; files stay fetchable by name by design (owner's
  decision); originals are unreachable via `/files/`.
- **#6 error dead ends** — originals preserved (size-capped by intake) for
  validation, pipeline, and exception failures; admin can download the
  original and **Retry processing**; engine attempts transcode-repair when
  probing fails; no auto-trim for over-length (retry after raising max).
- **#7 exports default** — forms default to Approved (server-side default
  too when the field is absent); explicit All/pending/rejected honored with
  an on-page warning.
- **#8 settings validation** — `validate_settings` on save: enums, ranges,
  companion-field rules (S3 bucket, Sheets ID, Twitch creds, tokens,
  assertion secret, URL hosts), https callback rule, seasonal parse.
- **#9 module gates** — review/retry/bot-admin refuse when `module_review`
  is off; all exports routes refuse when `module_exports` is off; settings
  text says so.
- **#10 identity overlap** — documented per surface in settings/README;
  `twitch_oauth` requires this site's sign-in for the web form (remote
  jobs keep typed/assertion identity, now labelled as such); trusted
  assertion remains remote-only by design and labelled.
- **#11 CITB/caps** — remote + bot APIs accept `citb` (gated by the same
  `citb_enabled` setting; Discord bot exposes it too); name/submitter/
  description length caps enforced server-side (400s on APIs).
- **#12 base URL** — new `site_base_url` setting used for Twitch redirect
  and remote direct file URLs.
- **#13 seasonal** — fields labelled UTC, validated on save, stored as
  normalized naive-UTC (round-trips in `datetime-local`), invalid legacy
  values fail closed at runtime.
- **#14 spreadsheet schema** — `spreadsheet_columns` setting (any Exports
  fields, custom order); Google Sheets fully regenerated per sync (no stale
  rows) with quoted sheet titles and dynamic column range; README claim
  scoped honestly (bot-index JSON is the one fixed schema).
- **#15 Twitch bot** — existence-checked `local_path`, `file_url` fallback,
  player exit codes reported honestly ("Could not play …").
- **#16 background queue** — single worker thread, `processing` state,
  crash-resume on startup, review refused while processing; dashboard
  filter now matches.
- **#17 bounded reads** — web/bot/remote uploads read capped at the
  configured max (+1 overflow byte) in 64 KB chunks.
- **#18 DNS pinning** — connections pinned to the validated IP with
  SNI/cert verification against the original hostname; redirects followed
  manually hop-by-hop (urllib auto-redirect disabled); socket-level test.
- **#19 secrets** — S3 secret field masked like the others; README security
  section documents the DB as credential-equivalent.
- **#20 Secure cookies** — set whenever the request is HTTPS (direct or
  X-Forwarded-Proto).
- **#21 lockout/sessions** — per-IP lockout plus a 3× account-wide tier;
  password change revokes all other sessions.
- **#22 preview honesty** — browser preview now approximates limiter,
  trims, and fades too; the note states silence-trim is render-only and the
  preview is approximate.
- **#23 preservation failures** — logged, warned on the row (`error` field)
  and visible on the review card; background intake fails loudly instead
  of enqueueing without source audio.
- **#24 formula injection** — `escape_formula_cell` in spreadsheet +
  CSV/XLSX exports (genuine numbers untouched).
- **#25 papercuts** — duplicate bot-index switch removed (module toggle is
  authoritative, legacy key kept in sync); Discord cap mismatch documented
  (bot reads the file first; site enforces its own cap — bot message says
  the site limit when rejected); assertion message canonicalized
  (lowercase login, integer timestamp); webhook send retries once;
  export-file retention left manual (generated files are listed on the
  Exports page for download/delete-by-hand via filesystem) — not
  auto-purged so an end-of-window archive can't vanish unexpectedly.

Dependency security (checked Dec 2026): `requirements.txt`/`bot/
requirements-discord.txt` now floor Starlette 1.11.2 (CVE-2026-155725
multipart-charset DoS, CVE-2026-155940/156195 router newline,
CVE-2026-152758 NTFS streams), python-multipart 0.0.37, Jinja2 3.1.6,
aiohttp 3.14.4, discord.py 2.7.1. Bundled ffmpeg (imageio-ffmpeg ≥0.5.1)
should be kept current; the Dec 2026 ffmpeg CVEs are in video filters this
app never invokes.

Addendum — full retest pass (Dec 2026, `tests/test_matrix.py`, 132 cases;
suite total 214 passing): a settings/configuration matrix flipped every
option that can be set more than one way (storage backend/path/bucket,
audio spec, formats, intake surfaces, identity modes, remote options,
spreadsheet/export variants, module gates, profiles). Residual defects
found and fixed:

- **Storage path/bucket switches orphaned files** (same class as the
  backend switch in #1): changing only `storage_local_path` or the S3
  bucket made earlier files 404. `set_settings` now records the previous
  local directory / S3 bucket (internal `*_fallbacks` settings, cap 5)
  and reads/deletes fall back through them before crossing backends.
- **FLAC output always failed**: after loudnorm's internal 192 kHz stage
  the flac encoder computed an invalid block size. Fixed with an explicit
  `-frame_size 4096`.
- **Opus output failed at the default 44.1 kHz**: libopus only accepts
  8/12/16/24/48 kHz. The engine now snaps rates the codec can't take
  (opus → 48 kHz, mp3 → nearest LAME rate, AAC capped at 96 kHz) and
  clamps bitrates to each codec's maximum instead of failing the job.
- **`export_dir` setting was ignored**: generated exports always went to
  `<data>/exports`. The setting is now honored.
- **Twitch OAuth mode not enforced server-side**: with
  `auth_mode=twitch_oauth` and "require sign-in" off, the template hid
  the form but a direct POST still accepted a typed name, and a signed-in
  user's typed text overrode their account. The submit handler now
  treats OAuth mode as requiring sign-in, matching the page context.
- **Stale profile label**: saving preset-managed toggles without posting
  a profile left the old preset name (e.g. "batch") on settings that no
  longer matched it; such saves are now labeled "custom".
