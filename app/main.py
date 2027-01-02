"""FastAPI application: public submission site + admin review panel."""
from __future__ import annotations

import datetime
import os
import secrets
from contextlib import asynccontextmanager
from typing import Optional, Tuple

from fastapi import Depends, FastAPI, File, Form, Request, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

from . import auth, exports, intake, lite_import, processing, spreadsheet, storage
from . import remote as remote_api
from . import twitch as twitch_auth
from .config import (
    EDITABLE_KEYS,
    PROFILE_PRESETS,
    effective_modules,
    ensure_defaults,
    get_all,
    resolve_path,
)
from .database import STATUSES, init_db

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
STATIC_DIR = os.path.join(BASE_DIR, "static")
TEMPLATES_DIR = os.path.join(BASE_DIR, "templates")

CSRF_COOKIE = "soundtst_csrf"
SEEN_REJECTION_COOKIE = "soundtst_seen_rejection"  # last rejection id shown as a popup
TWITCH_COOKIE = "soundtst_twitch_user"
TWITCH_STATE_COOKIE = "soundtst_twitch_state"

def _cookie_secure(request: Request) -> bool:
    """Set the Secure flag on cookies whenever this request arrived over
    HTTPS (directly or via a trusted X-Forwarded-Proto)."""
    if request.url.scheme == "https":
        return True
    proto = (request.headers.get("x-forwarded-proto") or "").strip().lower()
    return proto == "https"


def _base_url(request: Request, settings: dict) -> str:
    """Canonical public base URL for generated absolute URLs.

    Uses the `site_base_url` setting when configured (the right answer
    behind proxies); otherwise derives from the current request.
    """
    configured = (settings.get("site_base_url") or "").strip().rstrip("/")
    if configured:
        return configured
    return str(request.base_url).rstrip("/")


def _read_capped(stream, cap: int) -> tuple[bytes, bool]:
    """Read at most cap+1 bytes from an upload stream in chunks.
    Returns (data, exceeded_cap). Bounds memory on unauthenticated
    uploads regardless of the configured limit."""
    chunks: list[bytes] = []
    total = 0
    while True:
        chunk = stream.read(min(64 * 1024, cap + 1 - total))
        if not chunk:
            break
        chunks.append(chunk)
        total += len(chunk)
        if total > cap:
            return b"".join(chunks), True
    return b"".join(chunks), False


def _field_too_long(name: str, submitter: str, description: str, settings: Optional[dict] = None) -> str:
    """Length guard shared by bot/remote APIs (the web form's caps are
    browser-enforced; APIs must enforce their own)."""
    try:
        max_name_len = int((settings or {}).get("max_name_length") or 20)
    except (TypeError, ValueError):
        max_name_len = 20
    if len(name or "") > max_name_len:
        return f"Sound name is too long (max {max_name_len} characters)."
    if len((submitter or "").strip()) > 64:
        return "Submitter name is too long (max 64 characters)."
    if len(description or "") > 2000:
        return "Description is too long (max 2000 characters)."
    return ""


_MEDIA_TYPES = {
    "mp3": "audio/mpeg", "wav": "audio/wav", "m4a": "audio/mp4",
    "ogg": "audio/ogg", "opus": "audio/ogg", "webm": "audio/webm",
    "flac": "audio/flac", "aac": "audio/aac", "m4b": "audio/mp4",
    "aiff": "audio/aiff",
}


@asynccontextmanager
async def lifespan(app: FastAPI):
    init_db()
    ensure_defaults()
    exports.ensure_default_layouts()
    for d in ("staging", "processed"):
        os.makedirs(resolve_path(d), exist_ok=True)
    # Rows left in `processing` by a previous run finish now.
    try:
        processing.resume_processing()
    except Exception as exc:  # noqa: BLE001 - never block startup on this
        print(f"[soundtst] Could not resume processing queue: {exc}")
    admin = auth.get_admin()
    if admin is None:
        env_pw = os.environ.get("SOUNDTST_ADMIN_PASSWORD")
        if env_pw:
            auth.create_admin("admin", env_pw)
            print("[soundtst] Admin account created from SOUNDTST_ADMIN_PASSWORD.")
        else:
            print("[soundtst] No admin account yet — open /admin/setup to create one.")
    else:
        print(f"[soundtst] Admin account ready ({admin['username']}).")
    yield


app = FastAPI(title="SpeedOfSound", lifespan=lifespan)
app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")
templates = Jinja2Templates(directory=TEMPLATES_DIR)


# ---------------------------------------------------------------------------
# CSRF cookie middleware (double-submit for the public form)
# ---------------------------------------------------------------------------
@app.middleware("http")
async def upload_size_middleware(request: Request, call_next):
    """Reject absurd Content-Lengths on intake endpoints before Starlette
    spools the multipart body to a temp file. Handlers additionally cap
    the actual read at the configured upload limit."""
    if request.url.path in ("/submit", "/api/bot/submit", "/api/jobs"):
        raw = request.headers.get("content-length") or ""
        try:
            declared = int(raw)
        except ValueError:
            declared = 0
        if declared > 0:
            cap_mb = _float_setting(get_all(), "max_upload_mb", 5.0)
            limit = int(cap_mb * 1024 * 1024) + 2 * 1024 * 1024
            if declared > limit:
                return JSONResponse({"error": "Upload too large."}, status_code=413)
    return await call_next(request)


@app.middleware("http")
async def csrf_cookie_middleware(request: Request, call_next):
    token = request.cookies.get(CSRF_COOKIE)
    if not token:
        token = secrets.token_urlsafe(32)
        request.state.csrf = token
        response = await call_next(request)
        response.set_cookie(
            CSRF_COOKIE, token, httponly=True, samesite="lax",
            secure=_cookie_secure(request),
            max_age=60 * 60 * 24 * 30,
        )
        return response
    request.state.csrf = token
    return await call_next(request)


def render(request: Request, template: str, **context) -> HTMLResponse:
    session = current_admin(request)
    context.setdefault("request", request)
    context.setdefault("csrf", session["csrf_token"] if session else getattr(request.state, "csrf", ""))
    context.setdefault("admin", session)
    context.setdefault("msg", request.query_params.get("msg", ""))
    context.setdefault("err", request.query_params.get("err", ""))
    _settings: dict = {}
    try:
        _settings = get_all()
        _modules = effective_modules(_settings)
        context.setdefault("modules", _modules)
        context.setdefault("deployment_profile", _settings.get("deployment_profile", "full"))
        context.setdefault("public_form_enabled", _modules["module_public_form"])
        context.setdefault("show_tutorial", bool(session) and str(_settings.get("tutorial_dismissed", "false")).strip().lower() not in ("true", "1", "yes", "on"))
        context.setdefault("show_header_branding", str(_settings.get("show_header_branding", "true")).strip().lower() not in ("false", "0", "off", "no"))
    except Exception:  # noqa: BLE001 - nav flags are decorative if settings unavailable
        context.setdefault("modules", {})
        context.setdefault("public_form_enabled", True)
        context.setdefault("show_header_branding", True)
    if session:
        _practice = False
        try:
            _account_row = auth.get_account_by_id(session["admin_id"])
            context.setdefault("current_account", _account_row)
            context.setdefault(
                "admin_username",
                _account_row["username"] if _account_row else "",
            )
            context.setdefault(
                "admin_is_primary",
                bool(_account_row is not None and auth.is_primary(_account_row)),
            )
            context.setdefault(
                "current_ui_mode",
                auth.ui_mode_of(_account_row) if _account_row is not None else "advanced",
            )
            context.setdefault(
                "show_simple_guide",
                auth.simple_guide_of(_account_row) if _account_row is not None else True,
            )
            _practice = auth.practice_mode_of(_account_row) if _account_row is not None else False
            context.setdefault("current_practice_mode", _practice)
        except Exception:  # noqa: BLE001 - sidebar label is decorative
            context.setdefault("current_account", None)
            context.setdefault("admin_username", "")
            context.setdefault("admin_is_primary", False)
            context.setdefault("current_ui_mode", "advanced")
            context.setdefault("show_simple_guide", True)
            context.setdefault("current_practice_mode", False)
        try:
            _stats = processing.stats(practice=_practice)
            context.setdefault("admin_pending_count", _stats.get("pending", 0))
            context.setdefault("admin_stats", _stats)
        except Exception:  # noqa: BLE001 - sidebar counts are decorative
            context.setdefault("admin_pending_count", 0)
            context.setdefault("admin_stats", {})
        try:
            context.setdefault("lite_batches", lite_import.confirmed_batches_pending(practice=_practice))
        except Exception:  # noqa: BLE001 - sidebar batch notice is decorative
            context.setdefault("lite_batches", [])
        try:
            context.setdefault("simple_next", _simple_guidance(practice=_practice))
        except Exception:  # noqa: BLE001 - sidebar guidance is decorative
            context.setdefault("simple_next", {
                "imports": [], "detected_import": None, "confirmed_import": None,
                "batches": [], "next_batch": None, "next_step": 1,
                "pending_count": 0, "error_count": 0, "stats": {},
            })
    # Popup notice: rejection notices are tied to the signed-in Twitch
    # account. If this visitor is signed in and their latest submission
    # was rejected (and not shown yet), attach it to the page once.
    notice_id = None
    if not request.url.path.startswith("/admin"):
        try:
            viewer = _twitch_user(request, _settings)
        except Exception:  # noqa: BLE001 - the notice is decorative if unavailable
            viewer = None
        if viewer:
            notice = processing.latest_rejection_for(viewer)
            if notice and str(notice["id"]) != request.cookies.get(SEEN_REJECTION_COOKIE, ""):
                context["rejection_notice"] = notice
                notice_id = notice["id"]
    response = templates.TemplateResponse(request, template, context)
    if notice_id is not None:
        response.set_cookie(
            SEEN_REJECTION_COOKIE, str(notice_id),
            httponly=True, samesite="lax", path="/", max_age=60 * 60 * 24 * 180,
            secure=_cookie_secure(request),
        )
    return response


def _setting_on(settings: dict, key: str) -> bool:
    return str(settings.get(key, "")).strip().lower() in ("1", "true", "yes", "on")


def _int_setting(settings: dict, key: str, fallback: int) -> int:
    """Parse an integer setting with a fallback (a hand-edited/corrupt DB
    value must never 500 a page — the settings form validates on save)."""
    try:
        return int(float(str(settings.get(key, "")).strip()))
    except (TypeError, ValueError):
        return fallback


def _float_setting(settings: dict, key: str, fallback: float) -> float:
    try:
        return float(str(settings.get(key, "")).strip())
    except (TypeError, ValueError):
        return fallback


def _twitch_redirect_uri(request: Request, settings: dict) -> str:
    configured = (settings.get("twitch_redirect_uri") or "").strip()
    if configured:
        return configured
    return f"{_base_url(request, settings)}/auth/twitch/callback"


def _twitch_user(request: Request, settings: dict) -> Optional[str]:
    return twitch_auth.verify_cookie(
        request.cookies.get(TWITCH_COOKIE), settings.get("twitch_client_secret", "")
    )


def _submit_context(request: Request) -> dict:
    settings = get_all()
    modules = effective_modules(settings)
    auth_mode = (settings.get("auth_mode") or "typed").strip().lower()
    return {
        "settings": settings,
        "modules": modules,
        "auth_mode": auth_mode,
        # The Require toggle alone gates submission; auth_mode only picks
        # how identity is established when sign-in is used.
        "twitch_required": _setting_on(settings, "twitch_auth_required"),
        "twitch_user": _twitch_user(request, settings),
        "submissions_open": processing.submissions_open_now(settings),
        "public_form_enabled": modules["module_public_form"],
        "intake_upload_enabled": modules["intake_upload_enabled"],
        "intake_url_enabled": modules["intake_url_enabled"],
        "edit_tools_enabled": modules["edit_tools_enabled"],
    }


def current_admin(request: Request):
    session = auth.get_session(request.cookies.get(auth.SESSION_COOKIE))
    if session is None:
        return None
    # A session whose account was deleted out from under it is not a login.
    if auth.get_account_by_id(session["admin_id"]) is None:
        return None
    return session


def current_account(request: Request):
    """The signed-in account row (primary or extra login), or None."""
    session = current_admin(request)
    if session is None:
        return None
    return auth.get_account_by_id(session["admin_id"])


def get_admin_session(request: Request):
    """FastAPI dependency: returns the session row, or None.

    Every login (primary or extra) gets the same admin workspace; only
    the login-management page is restricted to the primary account.
    """
    return current_admin(request)


def require_admin(request: Request):
    """Returns (session_row, redirect_response)."""
    session = current_admin(request)
    if session is None:
        return None, RedirectResponse(url="/admin/login", status_code=303)
    return session, None


def require_primary(request: Request):
    """Returns (session_row, account_row, redirect_response).

    Only the primary login may manage other logins.
    """
    session, redirect = require_admin(request)
    if redirect is not None:
        return None, None, redirect
    account = auth.get_account_by_id(session["admin_id"])
    if account is None or not auth.is_primary(account):
        return session, None, RedirectResponse(
            url="/admin?err=" + _quote("Only the primary login can manage other logins."),
            status_code=303,
        )
    return session, account, None


def public_csrf_ok(request: Request, token: str) -> bool:
    """Accept either the double-submit cookie token or a valid session token."""
    cookie = request.cookies.get(CSRF_COOKIE)
    if cookie and token == cookie:
        return True
    session = current_admin(request)
    if session is not None and token == session["csrf_token"]:
        return True
    return False


# ---------------------------------------------------------------------------
# Public site
# ---------------------------------------------------------------------------
@app.get("/")
def index(request: Request):
    # Lite version: no public landing/submit front door — admins land on
    # the admin login (the submit page itself is removed in the later
    # strip pass; until then it remains reachable at /submit).
    return RedirectResponse(url="/admin/login", status_code=303)


@app.get("/submit", response_class=HTMLResponse)
def submit_form(request: Request, msg: Optional[str] = None, err: Optional[str] = None, result: Optional[dict] = None):
    return render(request, "submit.html", msg=msg, err=err, result=result, **_submit_context(request))


@app.post("/submit", response_class=HTMLResponse)
def submit(
    request: Request,
    name: str = Form(...),
    submitter: str = Form(...),
    description: str = Form(""),
    visibility: str = Form("public"),
    citb: Optional[str] = Form(None),
    csrf: str = Form(...),
    audio_url: str = Form(""),
    intake_method: Optional[str] = Form(None),
    file: Optional[UploadFile] = File(None),
):
    if not public_csrf_ok(request, csrf):
        return render(request, "submit.html", err="Your session expired — please try again.", **_submit_context(request))

    settings = get_all()
    # The Require toggle is the gate. auth_mode=twitch_oauth on its own
    # must not block typed submissions (admins turn Require off to test
    # uploads); a valid Twitch cookie, when present, is authoritative.
    twitch_required = _setting_on(settings, "twitch_auth_required")
    viewer = _twitch_user(request, settings)
    if twitch_required and not viewer:
        return render(
            request, "submit.html",
            err="Please sign in with Twitch before submitting a sound.",
            **_submit_context(request),
        )
    if viewer:
        submitter = viewer  # the signed-in account is authoritative
    citb_on = False  # CITB disabled: it belongs to the streamer's external bot; flag kept dormant

    if not processing.submissions_open_now(settings):
        return render(
            request, "submit.html",
            err="Submissions are currently closed. They only open during announced windows — please check back on stream or in Discord.",
            **_submit_context(request),
        )

    modules = effective_modules(settings)
    if not modules["module_public_form"]:
        return render(
            request, "submit.html",
            err="This deployment takes submissions through the partner site's own submission page, not this form.",
            **_submit_context(request),
        )

    max_mb = _float_setting(settings, "max_upload_mb", 5.0)
    max_bytes = int(max_mb * 1024 * 1024)
    submitted_url = (audio_url or "").strip()
    data: Optional[bytes] = None
    filename = ""
    source = "upload"
    # The form's Upload / Paste-a-link choice (intake_method) decides which
    # input is used; clients that post no method keep the old URL-first
    # precedence.
    _method = (intake_method or "").strip().lower()
    _want_url = _method == "url" or (_method != "upload" and bool(submitted_url))
    if _want_url:
        if not modules["intake_url_enabled"]:
            return render(request, "submit.html", err="Link submissions are not enabled on this site — please upload the file instead.", **_submit_context(request))
        if not submitted_url:
            return render(request, "submit.html", err="Please paste a link to your sound.", **_submit_context(request))
        source = "url"
        try:
            filename, data = intake.download_url(submitted_url, settings, max_bytes=max_bytes)
        except intake.IntakeError as exc:
            return render(request, "submit.html", err=str(exc), **_submit_context(request))
    elif file is not None and (file.filename or ""):
        if not modules["intake_upload_enabled"]:
            return render(request, "submit.html", err="Direct uploads are not enabled on this site — please paste an audio link instead.", **_submit_context(request))
        # Bounded read at the configured limit (+1 byte to detect overflow):
        # validation below turns an oversized file into an error row.
        data, too_big = _read_capped(file.file, max_bytes)
        filename = file.filename or "upload.bin"
        if too_big:
            return render(request, "submit.html", err=f"That file is too large — the limit is {max_mb:g} MB. Nothing was submitted; please send a smaller file.", **_submit_context(request))
    else:
        hint = "paste an audio link or choose a sound file" if modules["intake_url_enabled"] else "choose a sound file"
        return render(request, "submit.html", err=f"Please {hint} to submit.", **_submit_context(request))

    # Upfront length/size rejection for the web form: the viewer sees a
    # clear error on this page and nothing is stored or recorded. (The
    # upload branch already rejects oversized files above; the size line
    # here covers link downloads. Unknown duration (corrupt header)
    # falls through to the recorded-error path for admin retry.)
    if data is not None and len(data) > max_bytes:
        return render(request, "submit.html", err=f"That file is too large — the limit is {max_mb:g} MB. Nothing was submitted; please send a smaller file.", **_submit_context(request))
    _dur_limit = _float_setting(settings, "max_duration_seconds", 10.0)
    _dur = processing.probe_upload_duration(data or b"", filename)
    if _dur is not None and _dur > _dur_limit:
        return render(request, "submit.html", err=f"That clip is {_dur:.1f}s long \u2014 the limit is {_dur_limit:g}s. Nothing was submitted; please trim it to {_dur_limit:g}s or less and try again.", **_submit_context(request))

    try:
        row = processing.process_submission(
            name=name,
            submitter=submitter,
            description=description,
            visibility=visibility,
            filename=filename,
            data=data or b"",
            settings=settings,
            citb=citb_on,
            source=source,
            source_url=submitted_url or None,
        )
    except ValueError as exc:
        return render(request, "submit.html", err=str(exc), **_submit_context(request))

    def _respond(response: HTMLResponse) -> HTMLResponse:
        return response

    if row["status"] == "error":
        return _respond(render(request, "submit.html", err=row["error"], result=row, **_submit_context(request)))
    if row["status"] == "processing":
        return _respond(render(request, "submit.html", msg="Submission received — it's being processed right now (usually a few seconds). It will appear in the review queue as soon as processing finishes.", result=row, **_submit_context(request)))
    return _respond(render(request, "submit.html", msg="Submission received and processed. It is now in the admin review queue.", result=row, **_submit_context(request)))


@app.get("/faq", response_class=HTMLResponse)
def faq(request: Request):
    return render(request, "faq.html", settings=get_all())


# ---------------------------------------------------------------------------
# Optional Twitch sign-in for submitters (enabled in admin Settings)
# ---------------------------------------------------------------------------
@app.get("/auth/twitch/login")
def twitch_login(request: Request):
    settings = get_all()
    if not settings.get("twitch_client_id") or not settings.get("twitch_client_secret"):
        return RedirectResponse(url="/submit?err=Twitch+sign-in+is+not+configured+yet.", status_code=303)
    state = secrets.token_urlsafe(16)
    response = RedirectResponse(
        url=twitch_auth.authorize_url(
            settings["twitch_client_id"], _twitch_redirect_uri(request, settings), state
        ),
        status_code=303,
    )
    response.set_cookie(
        TWITCH_STATE_COOKIE, state, httponly=True, samesite="lax",
        path="/auth/twitch", max_age=600, secure=_cookie_secure(request),
    )
    return response


@app.get("/auth/twitch/callback")
def twitch_callback(request: Request, code: str = "", state: str = "", error: str = ""):
    settings = get_all()
    if error or not code:
        return RedirectResponse(url="/submit?err=Twitch+sign-in+was+cancelled.", status_code=303)
    if not state or state != request.cookies.get(TWITCH_STATE_COOKIE, ""):
        return RedirectResponse(url="/submit?err=Twitch+sign-in+session+expired.+Please+try+again.", status_code=303)
    try:
        token = twitch_auth.exchange_code(
            code, settings["twitch_client_id"], settings["twitch_client_secret"],
            _twitch_redirect_uri(request, settings),
        )
        username = twitch_auth.fetch_username(token, settings["twitch_client_id"])
    except ValueError as exc:
        return RedirectResponse(url=f"/submit?err={_quote(str(exc))}", status_code=303)
    response = RedirectResponse(url="/submit?msg=Signed+in+with+Twitch.", status_code=303)
    response.set_cookie(
        TWITCH_COOKIE,
        twitch_auth.cookie_value(username, settings["twitch_client_secret"]),
        httponly=True, samesite="lax", path="/", max_age=60 * 60 * 24 * 30,
        secure=_cookie_secure(request),
    )
    response.delete_cookie(TWITCH_STATE_COOKIE, path="/auth/twitch")
    return response


@app.get("/auth/twitch/logout")
def twitch_logout(request: Request):
    response = RedirectResponse(url="/submit", status_code=303)
    response.delete_cookie(TWITCH_COOKIE, path="/")
    return response


# ---------------------------------------------------------------------------
# Discord bot API (scoped tokens; viewer endpoints + opt-in admin review)
# The bot is a thin, stateless client — see bot/discord_bot.py.
# ---------------------------------------------------------------------------
def _token_ok(request: Request, expected: str, header_mode: str = "either") -> bool:
    """Check a shared-secret token presented in the configured header(s).

    Modes: "either" (X-SpeedOfSound-API-Token or Authorization: Bearer,
    the original behaviour), "bearer" only, or "x_token" only.
    """
    expected = (expected or "").strip()
    if not expected:
        return False
    ip = request.client.host if request.client else ""
    if auth.api_token_blocked(ip):
        return False
    mode = str(header_mode or "either").strip().lower()
    x_token = (request.headers.get("X-SpeedOfSound-API-Token") or "").strip()
    bearer = ""
    auth_header = request.headers.get("Authorization", "")
    if auth_header.lower().startswith("bearer "):
        bearer = auth_header[7:].strip()
    if mode in ("bearer", "authorization", "authorization_bearer"):
        supplied = bearer
    elif mode in ("x_token", "x-token", "x", "header"):
        supplied = x_token
    else:
        supplied = x_token or bearer
    ok = bool(supplied) and secrets.compare_digest(supplied, expected)
    if not ok:
        auth.record_api_token_failure(ip)
    return ok


def _bot_token_ok(request: Request, settings: dict, key: str = "discord_api_token") -> bool:
    return _token_ok(request, settings.get(key, ""), "either")


def _discord_rate_state(settings: dict, discord_id: str) -> str:
    """Return a rate-limit error message for a Discord user, or '' if OK."""
    rows = [
        s for s in processing.get_submissions(practice=False)
        if str(s.get("discord_id") or "") == str(discord_id)
    ]
    try:
        max_pending = int(settings.get("discord_max_pending") or 3)
    except ValueError:
        max_pending = 3
    # Held backups count too: each one is fully processed on arrival, so
    # not counting them would let a user flood past the cap with backups.
    pending = sum(1 for s in rows if s.get("status") in ("pending", "processing", "backup"))
    if max_pending > 0 and pending >= max_pending:
        return "You already have the maximum number of sounds waiting for review. Please wait for those to be reviewed first."
    try:
        cooldown = int(settings.get("discord_cooldown_seconds") or 60)
    except ValueError:
        cooldown = 60
    if cooldown > 0 and rows:
        try:
            last = datetime.datetime.fromisoformat(
                str(rows[0].get("created_at") or "").replace("Z", "+00:00")
            )
            if last.tzinfo is None:
                last = last.replace(tzinfo=datetime.timezone.utc)
            elapsed = (datetime.datetime.now(datetime.timezone.utc) - last).total_seconds()
            if elapsed < cooldown:
                return f"Please wait {int(cooldown - elapsed) + 1}s before submitting another sound."
        except ValueError:
            pass
    return ""


def _bot_summary(s: dict) -> dict:
    command = s.get("command") or s.get("name") or ""
    trigger = None
    if s.get("status") == "approved":
        trigger = ("!" if s.get("visibility") == "public" else "#") + command
    return {
        "id": s.get("id"),
        "name": s.get("name"),
        "command": command,
        "trigger": trigger,
        "visibility": s.get("visibility"),
        "status": s.get("status"),
        "review_note": s.get("review_note") if s.get("status") == "rejected" else None,
        "error": s.get("error") or None,
        "created_at": s.get("created_at"),
    }


@app.post("/api/bot/submit")
async def bot_submit(
    request: Request,
    name: str = Form(...),
    twitch_username: str = Form(...),
    description: str = Form(""),
    visibility: str = Form("public"),
    discord_id: str = Form(...),
    citb: str = Form(""),
    file: UploadFile = File(...),
):
    settings = get_all()
    if not _setting_on(settings, "discord_bot_enabled"):
        return JSONResponse({"error": "Discord submissions are disabled."}, status_code=403)
    if not _bot_token_ok(request, settings):
        return JSONResponse({"error": "Invalid bot token."}, status_code=401)
    if not processing.submissions_open_now(settings):
        return JSONResponse(
            {"error": "Submissions are currently closed. They only open during announced windows."},
            status_code=403,
        )
    too_long = _field_too_long(name, twitch_username, description, settings)
    if too_long:
        return JSONResponse({"error": too_long}, status_code=400)
    rate_error = _discord_rate_state(settings, discord_id)
    if rate_error:
        return JSONResponse({"error": rate_error}, status_code=429)
    try:
        max_mb = _float_setting(settings, "max_upload_mb", 5.0)
    except ValueError:
        max_mb = 5.0
    data, _too_big = _read_capped(file.file, int(max_mb * 1024 * 1024))
    if _too_big:
        return JSONResponse({"error": f"File is too large (limit {max_mb:g} MB). Nothing was submitted."}, status_code=413)
    citb_on = False  # CITB disabled: it belongs to the streamer's external bot; flag kept dormant
    try:
        row = processing.process_submission(
            name=name,
            submitter=twitch_username,
            description=description,
            visibility=visibility,
            filename=file.filename or "upload.bin",
            data=data,
            settings=settings,
            citb=citb_on,
            discord_id=str(discord_id),
        )
    except ValueError as exc:
        return JSONResponse({"error": str(exc)}, status_code=429)
    return JSONResponse(_bot_summary(row))


@app.get("/api/bot/status")
def bot_status(request: Request, discord_id: str = "", name: str = "", twitch_username: str = ""):
    settings = get_all()
    if not _setting_on(settings, "discord_bot_enabled"):
        return JSONResponse({"error": "Discord bot features are disabled."}, status_code=403)
    if not _bot_token_ok(request, settings):
        return JSONResponse({"error": "Invalid bot token."}, status_code=401)
    rows = processing.get_submissions(practice=False)
    if discord_id:
        rows = [s for s in rows if str(s.get("discord_id") or "") == str(discord_id)]
    if twitch_username:
        wanted = twitch_username.strip().lower()
        rows = [s for s in rows if (s.get("submitter") or "").strip().lower() == wanted]
    if name:
        needle = name.strip().lower()
        rows = [
            s for s in rows
            if needle in (s.get("name") or "").lower()
            or needle in (s.get("command") or "").lower()
        ]
    return JSONResponse({"submissions": [_bot_summary(s) for s in rows[:10]]})


@app.post("/api/bot/admin/review")
async def bot_admin_review(request: Request):
    settings = get_all()
    if not _setting_on(settings, "discord_admin_commands_enabled"):
        return JSONResponse({"error": "Discord admin commands are disabled."}, status_code=403)
    if not _bot_token_ok(request, settings, "discord_admin_api_token"):
        return JSONResponse({"error": "Invalid admin bot token."}, status_code=401)
    if not effective_modules(settings)["module_review"]:
        return JSONResponse({"error": "The review module is disabled on this deployment."}, status_code=403)
    try:
        body = await request.json()
    except Exception:  # noqa: BLE001
        return JSONResponse({"error": "Expected a JSON body."}, status_code=400)
    allowed_ids = {
        x.strip() for x in str(settings.get("discord_admin_user_ids") or "").split(",") if x.strip()
    }
    admin_discord_id = str(body.get("discord_admin_id") or "")
    if admin_discord_id not in allowed_ids:
        return JSONResponse({"error": "This Discord account is not an approved admin."}, status_code=403)
    submission_id = body.get("submission_id")
    if not submission_id and body.get("name"):
        wanted = processing.slugify(str(body["name"]))
        for s in processing.get_submissions(status="pending"):
            if s.get("name") == wanted or (s.get("command") or "") == wanted:
                submission_id = s["id"]
                break
    if not submission_id:
        return JSONResponse({"error": "No pending submission found."}, status_code=404)
    action = str(body.get("action") or "")
    if action not in ("approve", "reject"):
        return JSONResponse({"error": "Action must be approve or reject."}, status_code=400)
    try:
        gain_db = float(body.get("gain_db") or 0)
    except (TypeError, ValueError):
        return JSONResponse({"error": "gain_db must be a number."}, status_code=400)
    edits = body.get("edits") if isinstance(body.get("edits"), dict) else None
    try:
        row = processing.review(
            int(submission_id),
            action,
            str(body.get("note") or ""),
            f"discord:{admin_discord_id}",
            command=str(body["command"]) if body.get("command") else None,
            visibility=str(body["visibility"]) if body.get("visibility") else None,
            gain_db=gain_db,
            edits=edits,
        )
    except ValueError as exc:
        return JSONResponse({"error": str(exc)}, status_code=400)
    return JSONResponse(_bot_summary(row))


# ---------------------------------------------------------------------------
# Remote-backend job API (another site's submission page -> this pipeline)
# Server-to-server HTTPS + bearer token; signed webhook callbacks on
# completion/review; polling by job_id; finished files fetched back over
# the same authenticated API. See app/remote.py and the README.
# ---------------------------------------------------------------------------
def _remote_summary(row: dict, request: Request = None) -> dict:
    settings = get_all()
    payload = remote_api.build_payload(row, "submission.status", settings)
    payload.pop("event", None)
    # "url" delivery: hand back an absolute file_url the partner can GET
    # directly, instead of expecting them to call /api/jobs/<id>/file.
    if remote_api.file_delivery_mode(settings) == "url" and request is not None:
        file_url = payload.get("file_url") or ""
        if file_url.startswith("/"):
            payload["file_url"] = _base_url(request, settings) + file_url
    return payload


def _find_remote_job(job_id: str):
    job_id = str(job_id or "").strip()
    if not job_id:
        return None
    row = processing.get_by_external_id(job_id)
    if row is not None:
        return row
    if job_id.isdigit():
        with processing.get_conn() as conn:
            found = conn.execute("SELECT * FROM submissions WHERE id = ?", (int(job_id),)).fetchone()
        return dict(found) if found is not None else None
    return None


def _remote_guard(request: Request, settings: dict):
    """Returns (error_payload, status_code) or (None, 200) when authorized."""
    if not _setting_on(settings, "remote_api_enabled"):
        return {"error": "The remote job API is disabled on this deployment."}, 403
    if not _token_ok(
        request,
        settings.get("remote_api_token", ""),
        settings.get("remote_auth_header") or "either",
    ):
        return {"error": "Invalid remote API token."}, 401
    return None, 200


@app.post("/api/jobs")
async def remote_create_job(request: Request):
    settings = get_all()
    error, status = _remote_guard(request, settings)
    if error:
        return JSONResponse(error, status_code=status)
    if not processing.submissions_open_now(settings):
        return JSONResponse(
            {"error": "Submissions are currently closed. They only open during announced windows."},
            status_code=403,
        )
    form = await request.form()

    def field(*names, default=""):
        for name in names:
            value = form.get(name)
            if value not in (None, ""):
                return str(value)
        return default

    external_id = field("external_id", "job_id", "idempotency_key").strip() or None
    if _setting_on(settings, "remote_require_external_id") and not external_id:
        return JSONResponse(
            {"error": "external_id is required on this deployment (send your job id for idempotent retries)."},
            status_code=400,
        )
    modules = effective_modules(settings)

    # Idempotent replay: same job id -> same job, no reprocessing.
    if external_id:
        existing = processing.get_by_external_id(external_id)
        if existing is not None:
            code = 202 if existing.get("status") == "processing" else 200
            return JSONResponse(_remote_summary(existing, request), status_code=code)

    auth_mode = (settings.get("auth_mode") or "typed").strip().lower()
    submitter = field("twitch_username", "submitter").strip()
    twitch_id = field("twitch_user_id").strip() or None
    if auth_mode == "trusted_assertion":
        ok, err = remote_api.verify_assertion(
            settings.get("trusted_assertion_secret", ""),
            field("twitch_login", "asserted_twitch_login"),
            field("twitch_user_id"),
            field("asserted_at", "assertion_timestamp", "timestamp"),
            field("assertion_signature", "signature"),
        )
        if not ok:
            return JSONResponse({"error": err}, status_code=401)
        submitter = field("twitch_login", "asserted_twitch_login").strip().lower()

    try:
        max_bytes = int(_float_setting(settings, "max_upload_mb", 5.0) * 1024 * 1024)
    except ValueError:
        max_bytes = 5 * 1024 * 1024

    submitted_url = field("audio_url", "url", "source_url").strip()
    upload = form.get("file")
    data = None
    filename = ""
    if submitted_url:
        if not modules["intake_url_enabled"]:
            return JSONResponse({"error": "URL intake is not enabled on this deployment."}, status_code=403)
        try:
            filename, data = intake.download_url(submitted_url, settings, max_bytes=max_bytes)
        except intake.IntakeError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
    elif upload is not None and getattr(upload, "filename", ""):
        if not modules["intake_upload_enabled"]:
            return JSONResponse({"error": "Direct uploads are not enabled on this deployment."}, status_code=403)
        data, _too_big = _read_capped(upload.file, max_bytes)
        filename = upload.filename or "upload.bin"
        if _too_big:
            return JSONResponse({"error": f"File is too large (limit {max_bytes / 1048576:g} MB). Nothing was submitted."}, status_code=413)
    else:
        return JSONResponse({"error": "Provide either a file upload or an audio URL."}, status_code=400)

    too_long = _field_too_long(field("name"), submitter, field("description"), settings)
    if too_long:
        return JSONResponse({"error": too_long}, status_code=400)
    citb_on = False  # CITB disabled (external bot feature); flag kept dormant
    try:
        row = processing.process_submission(
            name=field("name"),
            submitter=submitter,
            description=field("description"),
            visibility=field("visibility", default="public"),
            filename=filename,
            data=data or b"",
            settings=settings,
            citb=citb_on,
            source="remote",
            source_url=submitted_url or None,
            external_id=external_id,
            twitch_id=twitch_id,
        )
    except ValueError as exc:
        return JSONResponse({"error": str(exc)}, status_code=429)
    # Processing runs on the worker thread: 202 + poll GET /api/jobs/<id>
    # (or wait for the signed webhook) for the terminal state.
    code = 202 if row.get("status") == "processing" else 200
    return JSONResponse(_remote_summary(row, request), status_code=code)


@app.get("/api/jobs/{job_id}")
def remote_job_status(request: Request, job_id: str):
    settings = get_all()
    error, status = _remote_guard(request, settings)
    if error:
        return JSONResponse(error, status_code=status)
    row = _find_remote_job(job_id)
    if row is None:
        return JSONResponse({"error": "Job not found."}, status_code=404)
    return JSONResponse(_remote_summary(row, request))


@app.get("/api/jobs/{job_id}/file")
def remote_job_file(request: Request, job_id: str):
    settings = get_all()
    error, status = _remote_guard(request, settings)
    if error:
        return JSONResponse(error, status_code=status)
    row = _find_remote_job(job_id)
    if row is None or not row.get("file_key"):
        return JSONResponse({"error": "No finished file for this job yet."}, status_code=404)
    key = row["file_key"]
    storer = storage.get_storage(settings)
    if storer.is_local:
        path = storer.local_path(key)
        if path is None:
            return JSONResponse({"error": "File not found."}, status_code=404)
        ext = key.rsplit(".", 1)[-1].lower()
        return FileResponse(path, media_type=_MEDIA_TYPES.get(ext, "audio/mpeg"), filename=key)
    if row.get("file_url") and str(row["file_url"]).startswith("http"):
        return RedirectResponse(url=row["file_url"], status_code=303)
    data = storage.read_any(settings, key)
    if data is None:
        return JSONResponse({"error": "File not found."}, status_code=404)
    ext = key.rsplit(".", 1)[-1].lower()
    return Response(data, media_type=_MEDIA_TYPES.get(ext, "audio/mpeg"))


# ---------------------------------------------------------------------------
# File serving (local storage directly; S3 proxied when no public URL)
# ---------------------------------------------------------------------------
@app.get("/files/{key}")
def get_file(request: Request, key: str):
    # Sound files are addressed by their (public) trigger-name keys — anyone
    # who knows a sound's name can fetch its clip. That is by design for
    # this app (clips are meant to be played); the preserved originals live
    # under originals/ and are NOT reachable here (the key pattern has no
    # slash, and they are only served through the admin download route).
    if not storage._KEY_RE.match(key):
        return HTMLResponse("Not found", status_code=404)
    settings = get_all()
    data = storage.read_any(settings, key)
    if data is None:
        return HTMLResponse("Not found", status_code=404)
    ext = key.rsplit(".", 1)[-1].lower()
    return Response(data, media_type=_MEDIA_TYPES.get(ext, "application/octet-stream"))


@app.get("/api/sounds.json")
def api_sounds():
    """Bot-ready index of approved sounds (live, same data as the index file)."""
    settings = get_all()
    with processing.get_conn() as conn:
        rows = [dict(r) for r in conn.execute(
            "SELECT * FROM submissions WHERE COALESCE(is_practice, 0) = 0 ORDER BY id")]
    # Unauthenticated feed: no server paths, no private-sound URLs.
    index = processing.indexing.build_index(rows, public_feed=True)
    return JSONResponse(index)


# ---------------------------------------------------------------------------
# Admin: auth
# ---------------------------------------------------------------------------
@app.get("/admin/login", response_class=HTMLResponse)
def admin_login_form(request: Request, err: Optional[str] = None):
    if auth.get_admin() is None:
        return RedirectResponse(url="/admin/setup", status_code=303)
    return render(request, "admin_login.html", err=err)


@app.post("/admin/login")
def admin_login(
    request: Request,
    username: str = Form(...),
    password: str = Form(...),
    csrf: str = Form(...),
):
    if not public_csrf_ok(request, csrf):
        return RedirectResponse(url="/admin/login?err=Session+expired.", status_code=303)
    client_ip = request.client.host if request.client else "unknown"
    ttl = _int_setting(get_all(), "session_ttl_days", 7)
    admin, error = auth.authenticate(
        username,
        password,
        ip=client_ip,
        lockout_minutes=_int_setting(get_all(), "login_lockout_minutes", 15),
        max_attempts=_int_setting(get_all(), "login_max_attempts", 5),
    )
    if error:
        return RedirectResponse(url=f"/admin/login?err={_quote(error)}", status_code=303)
    auth.purge_expired_sessions()
    token, _csrf = auth.create_session(admin["id"], ttl_days=ttl)
    landing = "/admin/simple" if auth.ui_mode_of(admin) == "simple" else "/admin"
    response = RedirectResponse(url=landing, status_code=303)
    response.set_cookie(
        auth.SESSION_COOKIE, token,
        httponly=True, samesite="lax", max_age=ttl * 24 * 3600,
        secure=_cookie_secure(request),
    )
    return response


@app.post("/admin/logout")
def admin_logout(request: Request, csrf: str = Form("")):
    session, _redirect = require_admin(request)
    if session is not None and not auth.csrf_valid(session, csrf):
        return RedirectResponse(url="/admin", status_code=303)
    auth.destroy_session(request.cookies.get(auth.SESSION_COOKIE))
    response = RedirectResponse(url="/admin/login", status_code=303)
    response.delete_cookie(auth.SESSION_COOKIE)
    return response


@app.post("/admin/ui-mode")
def admin_ui_mode(request: Request, mode: str = Form(...), csrf: str = Form(...)):
    """Switch the signed-in account's landing mode (Simple/Advanced).

    This changes only where this account lands after login and which
    front door the switch buttons offer; both workspaces share the same
    data and the Advanced dashboard/editor are unchanged.
    """
    session, redirect = require_admin(request)
    if redirect is not None:
        return redirect
    account = auth.get_account_by_id(session["admin_id"])
    current = auth.ui_mode_of(account)
    fallback = "/admin/simple" if current == "simple" else "/admin"
    if not auth.csrf_valid(session, csrf):
        return RedirectResponse(url=f"{fallback}?err=Invalid+request.", status_code=303)
    try:
        auth.set_ui_mode(session["admin_id"], mode)
    except ValueError as exc:
        return RedirectResponse(
            url=f"{fallback}?err={_quote(str(exc))}", status_code=303
        )
    normalized = (mode or "").strip().lower()
    target = "/admin/simple" if normalized == "simple" else "/admin"
    label = "Simple" if normalized == "simple" else "Advanced"
    return RedirectResponse(
        url=f"{target}?msg={_quote('Switched to ' + label + ' mode.')}",
        status_code=303,
    )


@app.post("/admin/simple-guide")
def admin_simple_guide(
    request: Request,
    enabled: str = Form("1"),
    csrf: str = Form(...),
):
    """Turn this account's 'Do this next' banner on/off (own login only)."""
    session, redirect = require_admin(request)
    if redirect is not None:
        return redirect
    account = auth.get_account_by_id(session["admin_id"])
    fallback = "/admin/simple" if auth.ui_mode_of(account) == "simple" else "/admin"
    if not auth.csrf_valid(session, csrf):
        return RedirectResponse(url=f"{fallback}?err=Invalid+request.", status_code=303)
    raw = (enabled or "").strip().lower()
    if raw in ("1", "true", "on", "yes"):
        value = True
    elif raw in ("0", "false", "off", "no", ""):
        value = False
    else:
        return RedirectResponse(
            url=f"{fallback}?err={_quote('Invalid guide setting.')}",
            status_code=303,
        )
    try:
        auth.set_simple_guide(session["admin_id"], value)
    except ValueError as exc:
        return RedirectResponse(
            url=f"{fallback}?err={_quote(str(exc))}", status_code=303
        )
    msg = (
        "Do this next guidance turned on."
        if value
        else "Do this next guidance turned off for your login."
    )
    return RedirectResponse(
        url=f"/admin/simple?msg={_quote(msg)}", status_code=303
    )


@app.post("/admin/practice-mode")
def admin_practice_mode(
    request: Request,
    enabled: str = Form("1"),
    csrf: str = Form(...),
    next_url: str = Form("", alias="next"),
):
    """Enter/leave practice mode for this login only.

    Entering makes sure a practice import exists (creating the sample
    sounds on first entry). practice-tagged sounds/imports never mix
    into the real job: admin views are scoped by this flag and
    cross-mode actions are refused server-side. The UI always asks
    for confirmation before leaving.
    """
    session, redirect = require_admin(request)
    if redirect is not None:
        return redirect
    account = auth.get_account_by_id(session["admin_id"])
    fallback = "/admin/simple" if auth.ui_mode_of(account) == "simple" else "/admin"
    nxt = str(next_url or "")
    if nxt in ("/admin", "/admin/simple", "/admin/lite") or (
        nxt.startswith("/admin/lite/") and nxt.endswith("/confirm") and "//" not in nxt
    ):
        target = nxt
    else:
        target = fallback
    if not auth.csrf_valid(session, csrf):
        return RedirectResponse(url=f"{target}?err=Invalid+request.", status_code=303)
    raw = (enabled or "").strip().lower()
    if raw in ("1", "true", "on", "yes"):
        value = True
    elif raw in ("0", "false", "off", "no", ""):
        value = False
    else:
        return RedirectResponse(
            url=f"{target}?err={_quote('Invalid practice-mode setting.')}",
            status_code=303,
        )
    try:
        auth.set_practice_mode(session["admin_id"], value)
    except ValueError as exc:
        return RedirectResponse(
            url=f"{target}?err={_quote(str(exc))}", status_code=303
        )
    if value:
        msg = "Practice mode on — fake sounds only. Nothing here touches the real job."
        if not lite_import.list_imports(practice=True):
            new_id = lite_import.create_sample_import()
            target = f"/admin/lite/{new_id}/confirm"
    else:
        msg = (
            "You left practice mode — you're back on the real job. "
            "Practice sounds stay in the practice area."
        )
        if not (str(next_url or "") in ("/admin", "/admin/simple", "/admin/lite")):
            target = fallback
    sep = "&" if "?" in target else "?"
    return RedirectResponse(url=f"{target}{sep}msg={_quote(msg)}", status_code=303)


@app.get("/admin/setup", response_class=HTMLResponse)
def admin_setup_form(request: Request):
    if auth.get_admin() is not None:
        return RedirectResponse(url="/admin", status_code=303)
    return render(request, "admin_setup.html")


@app.post("/admin/setup")
def admin_setup(request: Request, username: str = Form(...), password: str = Form(...), csrf: str = Form(...)):
    if not public_csrf_ok(request, csrf):
        return RedirectResponse(url="/admin/setup", status_code=303)
    if auth.get_admin() is not None:
        # An admin already exists — never allow setup to mint another
        # account or reset the existing password.
        return RedirectResponse(url="/admin", status_code=303)
    try:
        auth.create_admin(username.strip() or "admin", password)
    except ValueError as exc:
        return RedirectResponse(url=f"/admin/setup?err={_quote(str(exc))}", status_code=303)
    return RedirectResponse(url="/admin/login?msg=Admin+account+created.+Please+log+in.", status_code=303)


def _quote(text: str) -> str:
    from urllib.parse import quote_plus
    return quote_plus(text)


# ---------------------------------------------------------------------------
# Admin: dashboard & review
# ---------------------------------------------------------------------------
@app.get("/admin", response_class=HTMLResponse)
@app.get("/admin/submissions", response_class=HTMLResponse)
def admin_dashboard(request: Request, session=Depends(get_admin_session)):
    if session is None:
        return RedirectResponse(url="/admin/login", status_code=303)
    settings = get_all()
    _practice = _session_practice(session)
    backup_keys = {processing.user_key_for_row(r)
                   for r in processing.get_submissions(status="backup", practice=_practice)}

    def _annotate(rows):
        for r in rows:
            r["_has_backup"] = processing.user_key_for_row(r) in backup_keys
        return rows

    return render(
        request,
        "admin_dashboard.html",
        pending=processing.get_submissions(status="pending", practice=_practice),
        processing_rows=processing.get_submissions(status="processing", practice=_practice),
        errored=_annotate(processing.get_submissions(status="error", practice=_practice)),
        history=processing.recent_processed(practice=_practice),
        recent=_annotate(processing.get_submissions(practice=_practice)),
        stats=processing.stats(practice=_practice),
        settings=settings,
        submissions_open=processing.submissions_open_now(settings),
        lite_batches=lite_import.confirmed_batches_pending(practice=_session_practice(session)),
        simple_next=_simple_guidance(practice=_session_practice(session)),
        simple_banner_page="review",
        admin_view="all" if request.url.path.startswith("/admin/submissions") else "review",
        sync_errors=processing.last_sync_errors(),
    )


@app.post("/admin/review")
async def admin_review(request: Request):
    session, redirect = require_admin(request)
    if redirect:
        return redirect
    if not effective_modules(get_all())["module_review"]:
        return RedirectResponse(url="/admin?err=" + _quote("The review module is disabled in deployment settings."), status_code=303)
    form = await request.form()
    if not auth.csrf_valid(session, form.get("csrf", "")):
        return RedirectResponse(url="/admin?err=Invalid+request.", status_code=303)
    try:
        submission_id = int(form.get("submission_id", "0") or 0)
        gain_db = float(form.get("gain_db") or 0)
    except (TypeError, ValueError):
        return RedirectResponse(url="/admin?err=Invalid+review+values.", status_code=303)
    _row = processing.get_submission(submission_id)
    if _row is not None and bool(_row.get("is_practice")) != _session_practice(session):
        return RedirectResponse(url=f"/admin?err={_quote(_mode_mismatch_message(bool(_row.get('is_practice'))))}", status_code=303)
    account_row = auth.get_account_by_id(session["admin_id"])
    admin_username = account_row["username"] if account_row else "admin"
    try:
        edits = processing.edits_from_form(form) if _setting_on(get_all(), "edit_tools_enabled") else {}
        reviewed = processing.review(
            submission_id,
            str(form.get("action") or ""),
            str(form.get("note") or ""),
            admin_username,
            command=str(form.get("command") or "") or None,
            visibility=str(form.get("command_visibility") or "") or None,
            gain_db=gain_db,
            edits=edits or None,
        )
        # Lite imports: upload the approved final back to the configured
        # destination (best-effort; the failure is recorded on the lite row).
        try:
            _up_err = lite_import.on_submission_reviewed(reviewed)
            if _up_err:
                print(f"[soundtst] Lite upload-back: {_up_err}")
        except Exception as exc:  # noqa: BLE001 - never fail a review over upload-back
            print(f"[soundtst] Lite upload-back failed: {exc}")
    except ValueError as exc:
        return RedirectResponse(url=f"/admin?err={_quote(str(exc))}", status_code=303)
    return RedirectResponse(url="/admin?msg=Review+updated.", status_code=303)


@app.post("/admin/delete")
def admin_delete(request: Request, submission_id: int = Form(...), csrf: str = Form(...)):
    session, redirect = require_admin(request)
    if redirect:
        return redirect
    if not auth.csrf_valid(session, csrf):
        return RedirectResponse(url="/admin?err=Invalid+request.", status_code=303)
    _row = processing.get_submission(submission_id)
    if _row is not None and bool(_row.get("is_practice")) != _session_practice(session):
        return RedirectResponse(url=f"/admin?err={_quote(_mode_mismatch_message(bool(_row.get('is_practice'))))}", status_code=303)
    processing.delete_submission(submission_id, get_all())
    return RedirectResponse(url="/admin?msg=Submission+deleted.", status_code=303)


@app.post("/admin/return-to-queue")
def admin_return_to_queue(request: Request, submission_id: int = Form(...), csrf: str = Form(...), next_url: str = Form("", alias="next")):
    """Send an approved sound back to the review queue (All submissions page).
    Recording sync (spreadsheet + bot index) runs inside return_to_pending."""
    session, redirect = require_admin(request)
    if redirect:
        return redirect
    if not effective_modules(get_all())["module_review"]:
        return RedirectResponse(url="/admin?err=" + _quote("The review module is disabled in deployment settings."), status_code=303)
    if not auth.csrf_valid(session, csrf):
        return RedirectResponse(url="/admin?err=Invalid+request.", status_code=303)
    target = next_url if next_url in ("/admin", "/admin/submissions") else "/admin/submissions"
    _row = processing.get_submission(submission_id)
    if _row is not None and bool(_row.get("is_practice")) != _session_practice(session):
        return RedirectResponse(url=f"{target}?err={_quote(_mode_mismatch_message(bool(_row.get('is_practice'))))}", status_code=303)
    try:
        row = processing.return_to_pending(submission_id, get_all())
    except ValueError as exc:
        return RedirectResponse(url=f"{target}?err={_quote(str(exc))}", status_code=303)
    return RedirectResponse(url=target + "?msg=" + _quote(f"'{row['name']}' sent back to the review queue."), status_code=303)


@app.post("/admin/promote-backup")
async def admin_promote_backup(request: Request):
    """Manually promote a user's earliest viable backup after a rejection
    (processing errors promote automatically — see processing._finish_queued)."""
    session, redirect = require_admin(request)
    if redirect:
        return redirect
    if not effective_modules(get_all())["module_review"]:
        return RedirectResponse(url="/admin?err=" + _quote("The review module is disabled in deployment settings."), status_code=303)
    if not _setting_on(get_all(), "backups_enabled"):
        return RedirectResponse(url="/admin?err=" + _quote("Backup sounds are disabled in settings."), status_code=303)
    form = await request.form()
    if not auth.csrf_valid(session, form.get("csrf", "")):
        return RedirectResponse(url="/admin?err=Invalid+request.", status_code=303)
    try:
        submission_id = int(form.get("submission_id", "0") or 0)
    except (TypeError, ValueError):
        return RedirectResponse(url="/admin?err=Invalid+submission.", status_code=303)
    row = processing.get_submission(submission_id)
    if row is None:
        return RedirectResponse(url="/admin?err=Unknown+submission.", status_code=303)
    if bool(row.get("is_practice")) != _session_practice(session):
        return RedirectResponse(url=f"/admin?err={_quote(_mode_mismatch_message(bool(row.get('is_practice'))))}", status_code=303)
    promoted = processing.promote_earliest_backup(processing.user_key_for_row(row), practice=bool(row.get("is_practice")))
    if promoted is None:
        return RedirectResponse(url="/admin?err=" + _quote("No backup sound is waiting for this submitter."), status_code=303)
    return RedirectResponse(url="/admin?msg=" + _quote(f"Backup '{promoted['name']}' promoted into the review queue."), status_code=303)


@app.post("/admin/retry")
def admin_retry(request: Request, submission_id: int = Form(...), csrf: str = Form(...)):
    """Re-run processing for an errored submission from its preserved
    original (background; the row returns to the queue as `processing`)."""
    session, redirect = require_admin(request)
    if redirect:
        return redirect
    if not effective_modules(get_all())["module_review"]:
        return RedirectResponse(url="/admin?err=" + _quote("The review module is disabled in deployment settings."), status_code=303)
    if not auth.csrf_valid(session, csrf):
        return RedirectResponse(url="/admin?err=Invalid+request.", status_code=303)
    _row = processing.get_submission(submission_id)
    if _row is not None and bool(_row.get("is_practice")) != _session_practice(session):
        return RedirectResponse(url=f"/admin?err={_quote(_mode_mismatch_message(bool(_row.get('is_practice'))))}", status_code=303)
    try:
        processing.retry_submission(submission_id, get_all())
    except ValueError as exc:
        return RedirectResponse(url=f"/admin?err={_quote(str(exc))}", status_code=303)
    return RedirectResponse(url="/admin?msg=Reprocessing+started.+It+will+reappear+below+when+finished.", status_code=303)


@app.get("/admin/submissions/{submission_id}/original")
def admin_download_original(request: Request, submission_id: int):
    """Download the preserved original upload for a submission (admin only).
    Works on either backend (dual-read), so errored rows can be inspected,
    hand-fixed, and resubmitted."""
    session, redirect = require_admin(request)
    if redirect:
        return redirect
    row = processing.get_submission(submission_id)
    if row is None:
        return HTMLResponse("Not found", status_code=404)
    if bool(row.get("is_practice")) != _session_practice(session):
        return HTMLResponse("Not found", status_code=404)
    settings = get_all()
    key = row.get("original_key") or row.get("file_key") or ""
    data = storage.read_any(settings, key) if key else None
    if data is None:
        return HTMLResponse("No stored audio for this submission.", status_code=404)
    ext = key.rsplit(".", 1)[-1].lower() if "." in key else "mp3"
    filename = f"{row.get('name') or 'sound'}-original.{ext}"
    return Response(
        data,
        media_type=_MEDIA_TYPES.get(ext, "application/octet-stream"),
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


# ---------------------------------------------------------------------------
# Admin: Lite import (external submission DB -> review queue -> export DB)
# ---------------------------------------------------------------------------
def _lite_gate(request: Request):
    """Require an admin session + the review module for lite pages."""
    session, redirect = require_admin(request)
    if redirect:
        return None, redirect
    if not effective_modules(get_all())["module_review"]:
        return None, RedirectResponse(url="/admin?err=" + _quote("The review module is disabled in deployment settings."), status_code=303)
    return session, None


def _session_practice(session) -> bool:
    """Practice-mode flag for the signed-in account (False if unknown)."""
    if not session:
        return False
    try:
        return auth.practice_mode_of(auth.get_account_by_id(session["admin_id"]))
    except Exception:  # noqa: BLE001 - decorative state
        return False


def _mode_mismatch_message(row_is_practice: bool) -> str:
    """Why a sound/import from the other world was refused."""
    if row_is_practice:
        return "That one is a practice sound — it's kept out of the real job. Enter practice mode to work with it."
    return "That one belongs to the real job — leave practice mode to work with it."


def _simple_guidance(practice=None) -> dict:
    """Job state behind the Simple-mode 'Do this next' guidance.

    Shared by the Simple page itself and the banner shown on the
    load / column-check / review screens, so every step names the
    same next action. The next step is derived from the actual
    state: check an unconfirmed layout, review what's already
    waiting, fetch more only once the queue is clear, otherwise
    download the finished DB.
    """
    imports = []
    for rec in lite_import.list_imports(practice=practice):
        item = dict(rec)
        total = int(item.get("total_rows") or 0)
        fetched = int(item.get("fetched_rows") or 0)
        item["remaining_rows"] = max(total - fetched, 0)
        item["progress_pct"] = int((fetched * 100 / total) if total else 0)
        imports.append(item)

    detected = [item for item in imports if item.get("status") != "confirmed"]
    confirmed = [item for item in imports if item.get("status") == "confirmed"]
    stats = processing.stats(practice=practice)
    pending_count = int(stats.get("pending", 0) or 0)
    error_count = int(stats.get("error", 0) or 0)
    batches = lite_import.confirmed_batches_pending(practice=practice)
    detected_import = detected[0] if detected else None
    confirmed_import = confirmed[0] if confirmed else None

    if detected_import is not None:
        next_step = 2
    elif pending_count > 0:
        next_step = 4
    elif batches:
        next_step = 3
    elif confirmed_import is not None and error_count > 0:
        next_step = 4
    elif confirmed_import is not None:
        next_step = 5
    elif imports:
        next_step = 2
    else:
        next_step = 1

    return {
        "imports": imports,
        "detected_import": detected_import,
        "confirmed_import": confirmed_import,
        "batches": batches,
        "next_batch": batches[0] if batches else None,
        "next_step": next_step,
        "pending_count": pending_count,
        "error_count": error_count,
        "stats": stats,
    }


@app.get("/admin/simple", response_class=HTMLResponse)
def admin_simple_page(request: Request, session=Depends(get_admin_session)):
    """Guided Simple-mode front door over the existing Lite/review flow.

    Nothing here replaces the Advanced dashboard: loading, fetching,
    exporting, and the full review editor remain the existing pages and
    endpoints. This page just puts them in order, shows progress, and
    makes the next action obvious.
    """
    if session is None:
        return RedirectResponse(url="/admin/login", status_code=303)
    if not effective_modules(get_all())["module_review"]:
        return RedirectResponse(url="/admin?err=" + _quote("The review module is disabled in deployment settings."), status_code=303)

    guidance = _simple_guidance(practice=_session_practice(session))
    imports = guidance["imports"]
    confirmed = [item for item in imports if item.get("status") == "confirmed"]
    resume_import = confirmed[0] if confirmed else (imports[0] if imports else None)
    stats = guidance["stats"]
    pending_count = guidance["pending_count"]
    error_count = guidance["error_count"]
    batches = guidance["batches"]
    detected_import = guidance["detected_import"]
    confirmed_import = guidance["confirmed_import"]
    next_step = guidance["next_step"]

    step_states = {step: "waiting" for step in range(1, 6)}
    if imports:
        step_states[1] = "done"
    if confirmed_import is not None and detected_import is None:
        step_states[2] = "done"
    if confirmed_import is not None and not batches:
        step_states[3] = "done"
    if (
        resume_import is not None
        and int(resume_import.get("fetched_rows") or 0) > 0
        and pending_count == 0
        and error_count == 0
    ):
        step_states[4] = "done"
    if confirmed_import is not None:
        step_states[5] = "available"
    step_states[next_step] = "next"

    return render(
        request,
        "admin_simple.html",
        simple_mode_page=True,
        imports=imports[:5],
        resume_import=resume_import,
        detected_import=detected_import,
        confirmed_import=confirmed_import,
        batches=batches,
        next_step=next_step,
        next_batch=batches[0] if batches else None,
        step_states=step_states,
        pending_count=pending_count,
        error_count=error_count,
        stats=stats,
    )


@app.get("/admin/lite", response_class=HTMLResponse)
def admin_lite_page(request: Request, session=Depends(get_admin_session)):
    if session is None:
        return RedirectResponse(url="/admin/login", status_code=303)
    if not effective_modules(get_all())["module_review"]:
        return RedirectResponse(url="/admin?err=" + _quote("The review module is disabled in deployment settings."), status_code=303)
    return render(
        request, "admin_lite.html",
        imports=lite_import.list_imports(practice=_session_practice(session)),
        settings=get_all(),
        simple_next=_simple_guidance(practice=_session_practice(session)),
        simple_banner_page="lite",
    )


@app.post("/admin/lite/import")
async def admin_lite_import(request: Request):
    session, redirect = _lite_gate(request)
    if redirect:
        return redirect
    form = await request.form()
    if not auth.csrf_valid(session, form.get("csrf", "")):
        return RedirectResponse(url="/admin/lite?err=Invalid+request.", status_code=303)
    file = form.get("dbfile")
    if file is None or not hasattr(file, "read"):
        return RedirectResponse(url="/admin/lite?err=No+DB+file+was+uploaded.", status_code=303)
    data, too_big = _read_capped(file.file, 25 * 1024 * 1024)
    if too_big:
        return RedirectResponse(url="/admin/lite?err=" + _quote("That DB file is too large (25 MB limit)."), status_code=303)
    try:
        fmt, headers, rows = lite_import.parse_db_bytes(data, file.filename or "import.db")
        import_id = lite_import.create_import(
            file.filename or "import.db", fmt, headers, rows,
            practice=_session_practice(session))
    except ValueError as exc:
        return RedirectResponse(url=f"/admin/lite?err={_quote(str(exc))}", status_code=303)
    return RedirectResponse(url=f"/admin/lite/{import_id}/confirm", status_code=303)


@app.get("/admin/lite/{import_id}/confirm", response_class=HTMLResponse)
def admin_lite_confirm_page(import_id: int, request: Request, session=Depends(get_admin_session)):
    if session is None:
        return RedirectResponse(url="/admin/login", status_code=303)
    rec = lite_import.get_import(import_id)
    if rec is None:
        return RedirectResponse(url="/admin/lite?err=" + _quote("Import not found."), status_code=303)
    if bool(rec.get("is_practice")) != _session_practice(session):
        return RedirectResponse(url="/admin/lite?err=" + _quote(_mode_mismatch_message(bool(rec.get("is_practice")))), status_code=303)
    return render(
        request, "admin_lite_confirm.html",
        rec=rec,
        layout=lite_import.layout_or_default(rec),
        sample=lite_import.first_row_sample(rec),
        fields=list(exports.FIELDS) + lite_import.IMPORT_FIELDS,
        field_labels={**exports.FIELD_LABELS, **dict(lite_import.IMPORT_FIELDS)},
        append_candidates=lite_import.APPEND_FIELDS,
        formats=exports.EXPORT_FORMATS,
        simple_next=_simple_guidance(practice=_session_practice(session)),
        simple_banner_page="confirm",
    )


@app.post("/admin/lite/{import_id}/confirm")
async def admin_lite_confirm(import_id: int, request: Request):
    session, redirect = _lite_gate(request)
    if redirect:
        return redirect
    rec = lite_import.get_import(import_id)
    if rec is None:
        return RedirectResponse(url="/admin/lite?err=" + _quote("Import not found."), status_code=303)
    if bool(rec.get("is_practice")) != _session_practice(session):
        return RedirectResponse(url="/admin/lite?err=" + _quote(_mode_mismatch_message(bool(rec.get("is_practice")))), status_code=303)
    form = await request.form()
    if not auth.csrf_valid(session, form.get("csrf", "")):
        return RedirectResponse(url=f"/admin/lite/{import_id}/confirm?err=Invalid+request.", status_code=303)
    headers = rec.get("headers") or []
    labels = form.getlist("label")
    fields = form.getlist("map_field")
    includes = {str(v) for v in form.getlist("include")}
    columns = []
    for i, header in enumerate(headers):
        columns.append({
            "header": header,
            "label": labels[i] if i < len(labels) else header,
            "field": fields[i] if i < len(fields) else "",
            "include": str(i) in includes,
        })
    try:
        lite_import.save_layout(
            import_id,
            {"columns": columns, "append_fields": form.getlist("append_field"),
             "backup_rule": str(form.get("backup_rule") or "settings")},
            source_base_path=str(form.get("source_base_path") or ""),
            source_base_url=str(form.get("source_base_url") or ""),
            output_format=str(form.get("output_format") or "csv"),
        )
        summary = lite_import.fetch_next_batch(import_id, lite_import.FETCH_BATCH)
    except ValueError as exc:
        return RedirectResponse(url=f"/admin/lite/{import_id}/confirm?err={_quote(str(exc))}", status_code=303)
    msg = (f"Fetched {summary['fetched']} file(s): {summary['ready']} ready for review, "
           f"{summary['errors']} with errors. {summary['remaining']} remain."
           if summary["fetched"] else "Layout confirmed. No unfetched rows remain.")
    return RedirectResponse(url=f"/admin?msg={_quote(msg)}", status_code=303)


@app.post("/admin/lite/fetch-next")
async def admin_lite_fetch_next(request: Request):
    session, redirect = _lite_gate(request)
    if redirect:
        return redirect
    form = await request.form()
    if not auth.csrf_valid(session, form.get("csrf", "")):
        return RedirectResponse(url="/admin/lite?err=Invalid+request.", status_code=303)
    try:
        import_id = int(form.get("import_id", "0") or 0)
    except (TypeError, ValueError):
        return RedirectResponse(url="/admin/lite?err=Invalid+import.", status_code=303)
    _rec = lite_import.get_import(import_id)
    if _rec is not None and bool(_rec.get("is_practice")) != _session_practice(session):
        return RedirectResponse(url="/admin/lite?err=" + _quote(_mode_mismatch_message(bool(_rec.get("is_practice")))), status_code=303)
    try:
        summary = lite_import.fetch_next_batch(import_id, lite_import.FETCH_BATCH)
    except ValueError as exc:
        return RedirectResponse(url=f"/admin/lite?err={_quote(str(exc))}", status_code=303)
    msg = (f"Fetched {summary['fetched']} file(s): {summary['ready']} ready, "
           f"{summary['errors']} with errors. {summary['remaining']} remain."
           if summary["fetched"] else "Nothing left to fetch — every row is in the review queue.")
    # Simple mode's Fetch buttons ask to return to the guide; every other
    # caller keeps the historical landing on the review dashboard.
    target = "/admin/simple" if str(form.get("next") or "") == "/admin/simple" else "/admin"
    return RedirectResponse(url=f"{target}?msg={_quote(msg)}", status_code=303)


@app.post("/admin/lite/upload-options")
async def admin_lite_upload_options(request: Request):
    session, redirect = _lite_gate(request)
    if redirect:
        return redirect
    form = await request.form()
    if not auth.csrf_valid(session, form.get("csrf", "")):
        return RedirectResponse(url="/admin/lite?err=Invalid+request.", status_code=303)
    updates = {
        "lite_upload_mode": str(form.get("lite_upload_mode") or "none"),
        "lite_upload_local_path": str(form.get("lite_upload_local_path") or ""),
        "lite_upload_http_url": str(form.get("lite_upload_http_url") or ""),
        "lite_upload_http_token": str(form.get("lite_upload_http_token") or ""),
    }
    from .config import set_settings, validate_settings

    problem = validate_settings(updates, get_all())
    if problem:
        return RedirectResponse(url=f"/admin/lite?err={_quote(problem)}", status_code=303)
    set_settings(updates)
    return RedirectResponse(url="/admin/lite?msg=Upload-back+options+saved.", status_code=303)


@app.post("/admin/lite/sample")
async def admin_lite_sample(request: Request):
    """Create a practice import (generated sounds in data/lite-sample/)."""
    session, redirect = _lite_gate(request)
    if redirect:
        return redirect
    form = await request.form()
    if not auth.csrf_valid(session, form.get("csrf", "")):
        return RedirectResponse(url="/admin/lite?err=Invalid+request.", status_code=303)
    auth.set_practice_mode(session["admin_id"], True)
    import_id = lite_import.create_sample_import()
    return RedirectResponse(url=f"/admin/lite/{import_id}/confirm?msg=" + _quote("Practice mode on — sample test import created. Check the layout, then fetch the first 5. Practice sounds never touch the real job."), status_code=303)


@app.get("/admin/lite/sample.zip")
def admin_lite_sample_zip(request: Request, session=Depends(get_admin_session)):
    if session is None:
        return RedirectResponse(url="/admin/login", status_code=303)
    return Response(
        lite_import.build_sample_zip(),
        media_type="application/zip",
        headers={"Content-Disposition": 'attachment; filename="lite-sample-pack.zip"'},
    )


@app.post("/admin/tutorial/dismiss")
async def admin_tutorial_dismiss(request: Request):
    """Dismiss the first-run tutorial for good (per this app's settings)."""
    session, redirect = require_admin(request)
    if redirect:
        return redirect
    form = await request.form()
    if not auth.csrf_valid(session, form.get("csrf", "")):
        return RedirectResponse(url="/admin?err=Invalid+request.", status_code=303)
    from .config import set_settings

    set_settings({"tutorial_dismissed": "true"})
    nxt = str(form.get("next") or "/admin")
    if not (nxt == "/admin" or nxt.startswith("/admin/")) or "//" in nxt:
        nxt = "/admin"
    sep = "&" if "?" in nxt else "?"
    return RedirectResponse(url=f"{nxt}{sep}msg=" + _quote("Tutorial dismissed. Reopen it anytime with the Tutorial button in the sidebar."), status_code=303)


@app.get("/admin/lite/{import_id}/export")
def admin_lite_export(import_id: int, request: Request, format: str = "", session=Depends(get_admin_session)):
    if session is None:
        return RedirectResponse(url="/admin/login", status_code=303)
    _rec = lite_import.get_import(import_id)
    if _rec is not None and bool(_rec.get("is_practice")) != _session_practice(session):
        return RedirectResponse(url="/admin/lite?err=" + _quote(_mode_mismatch_message(bool(_rec.get("is_practice")))), status_code=303)
    try:
        data, filename, fmt = lite_import.build_export(import_id, fmt_override=format)
    except ValueError as exc:
        return RedirectResponse(url=f"/admin/lite?err={_quote(str(exc))}", status_code=303)
    return Response(
        data,
        media_type=exports.FORMAT_MIME.get(fmt, "application/octet-stream"),
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


# ---------------------------------------------------------------------------
# Admin: settings & password
# ---------------------------------------------------------------------------
@app.get("/admin/settings", response_class=HTMLResponse)
def admin_settings_form(request: Request, section: str = "general", session=Depends(get_admin_session)):
    if session is None:
        return RedirectResponse(url="/admin/login", status_code=303)
    _known_exts = ["mp3", "wav", "m4a", "aac", "ogg", "flac", "opus",
                   "webm", "wma", "aiff", "m4b"]
    _current_exts = [e.strip().lower() for e in get_all().get("allowed_extensions", "").split(",") if e.strip()]
    _section = section if section in ("general", "audio", "submissions", "storage", "bots", "discord", "modules", "remote", "exports", "security") else "general"
    return render(request, "admin_settings.html", settings=get_all(), settings_section=_section,
                  known_extensions=_known_exts,
                  selected_extensions=_current_exts,
                  extension_other=",".join(e for e in _current_exts if e not in _known_exts))


@app.post("/admin/settings")
async def admin_settings_save(request: Request, session=Depends(get_admin_session)):
    if session is None:
        return RedirectResponse(url="/admin/login", status_code=303)
    form = await request.form()
    _section = str(form.get("settings_section") or "general").strip().lower()
    if _section not in ("general", "audio", "submissions", "storage", "bots", "discord", "modules", "remote", "exports", "security"):
        _section = "general"
    _settings_url = f"/admin/settings?section={_section}"
    if not auth.csrf_valid(session, form.get("csrf", "")):
        return RedirectResponse(url=f"{_settings_url}&err=Invalid+request.", status_code=303)
    if _session_practice(session):
        return RedirectResponse(url=f"{_settings_url}&err=" + _quote("App settings are shared with the real job — leave practice mode to change them."), status_code=303)
    updates = {}
    for key in EDITABLE_KEYS:
        if key in form:
            updates[key] = str(form[key]).strip()
    # Coerce numbers back so the DB never stores junk.
    for key in ("loudness_lufs", "true_peak_db", "loudness_range",
                "bitrate_kbps", "sample_rate", "channels",
                "max_duration_seconds", "max_upload_mb"):
        if key in updates:
            try:
                val = float(updates[key])
                if val.is_integer():
                    updates[key] = str(int(val))
                else:
                    updates[key] = str(val)
            except ValueError:
                return RedirectResponse(url=f"{_settings_url}&err=Invalid+numeric+value.", status_code=303)
    for key in ("session_ttl_days", "login_max_attempts", "login_lockout_minutes",
                "discord_cooldown_seconds", "discord_max_pending", "max_name_length"):
        if key in updates:
            try:
                updates[key] = str(int(updates[key]))
            except ValueError:
                return RedirectResponse(url=f"{_settings_url}&err=Invalid+numeric+value.", status_code=303)
    # Allowed-file-types picker (checkboxes + Other) assembles the canonical
    # comma-separated value; direct posts of allowed_extensions still work.
    if "allowed_extensions_form" in form:
        _picks = [str(v).strip().lower().lstrip(".") for v in form.getlist("allowed_extensions_pick")]
        _other = [t.strip().lower().lstrip(".") for t in str(form.get("allowed_extensions_other") or "").replace(";", ",").split(",") if t.strip()]
        _exts = [e for e in dict.fromkeys(_picks + _other) if e]
        if not _exts:
            return RedirectResponse(url=f"{_settings_url}&err=Select+at+least+one+allowed+file+type.", status_code=303)
        updates["allowed_extensions"] = ",".join(_exts)
    # Deployment profile preset wins over the individual toggles submitted
    # with it; choosing "custom" (auto-selected when a toggle changes in the
    # browser) keeps the individual values as-is.
    profile = str(updates.get("deployment_profile") or "custom").strip().lower()
    if profile in PROFILE_PRESETS:
        updates.update(PROFILE_PRESETS[profile])
        updates["deployment_profile"] = profile
    elif "deployment_profile" in updates:
        updates["deployment_profile"] = "custom"
    else:
        # No profile posted (API client, no-JS save): if the save changes
        # preset-managed toggles, the result no longer matches any preset —
        # label it custom instead of leaving a stale preset name behind.
        _preset_keys = set()
        for _preset in PROFILE_PRESETS.values():
            _preset_keys.update(_preset)
        if _preset_keys & set(updates):
            updates["deployment_profile"] = "custom"
    auth_mode = str(updates.get("auth_mode") or "typed").strip().lower()
    if auth_mode not in ("typed", "twitch_oauth", "trusted_assertion"):
        auth_mode = "typed"
    if "auth_mode" in updates:
        updates["auth_mode"] = auth_mode
    # Partner-integration enums: fall back to the original pipeline's choices.
    _enum_defaults = {
        "remote_auth_header": ("either", {"either", "bearer", "x_token"}),
        "remote_callback_events": ("both", {"both", "processed", "reviewed", "none"}),
        "remote_file_delivery": ("fetch", {"fetch", "url"}),
    }
    for _key, (_fallback, _allowed) in _enum_defaults.items():
        if _key in updates:
            _val = str(updates[_key] or "").strip().lower()
            updates[_key] = _val if _val in _allowed else _fallback
    if "remote_require_external_id" in updates:
        updates["remote_require_external_id"] = (
            "true" if _setting_on(updates, "remote_require_external_id") else "false"
        )
    # Seasonal windows are entered in UTC (labelled in the UI); store an
    # explicit Z suffix so the basis is never ambiguous.
    from .config import normalize_window_datetime, validate_settings
    for _wk in ("submissions_opens_at", "submissions_closes_at"):
        if _wk in updates:
            updates[_wk] = normalize_window_datetime(updates[_wk])
    # Normalize toggle-style fields (those whose shipped default is
    # "true"/"false") to canonical values so a crafted post can't store
    # junk like "banana" that silently behaves as "off".
    from .config import DEFAULTS as _SETTING_DEFAULTS
    for _key in list(updates):
        if _SETTING_DEFAULTS.get(_key) in ("true", "false"):
            updates[_key] = "true" if _setting_on(updates, _key) else "false"
    _current_settings = get_all()
    problem = validate_settings(updates, _current_settings)
    if problem:
        return RedirectResponse(url=f"{_settings_url}&err={_quote(problem)}", status_code=303)
    # Keep the legacy bot-index switch in step with the module toggle (the
    # settings form no longer shows bot_index_enabled separately).
    if "module_bot_index" in updates and "bot_index_enabled" not in form:
        updates["bot_index_enabled"] = updates["module_bot_index"]
    from .config import set_settings
    set_settings(updates)
    _effective = dict(_current_settings)
    _effective.update(updates)
    if (str(_effective.get("deployment_profile", "")).strip().lower() != "remote_backend"
            and str(_effective.get("auth_mode", "")).strip().lower() == "twitch_oauth"
            and (not str(_effective.get("twitch_client_id", "")).strip()
                 or not str(_effective.get("twitch_client_secret", "")).strip())):
        return RedirectResponse(url=f"{_settings_url}&msg=" + _quote(
            "Settings saved. Note: Twitch OAuth has no Client ID/Secret yet, "
            "so sign-in won't work until you add them under Remote & identity."
        ), status_code=303)
    return RedirectResponse(url=f"{_settings_url}&msg=Settings+saved.", status_code=303)


@app.post("/admin/password")
def admin_password_change(request: Request, new_password: str = Form(...), csrf: str = Form(...)):
    session, redirect = require_admin(request)
    if redirect:
        return redirect
    if not auth.csrf_valid(session, csrf):
        return RedirectResponse(url="/admin/settings?err=Invalid+request.", status_code=303)
    try:
        # Each login changes only its own password.
        auth.set_account_password(session["admin_id"], new_password)
    except ValueError as exc:
        return RedirectResponse(url=f"/admin/settings?err={_quote(str(exc))}", status_code=303)
    # A password change kills every other session for this account (a
    # stolen cookie dies with the old password); the browser making the
    # change stays signed in. Other accounts' sessions are unaffected.
    auth.destroy_other_sessions(session["admin_id"], request.cookies.get(auth.SESSION_COOKIE))
    return RedirectResponse(url="/admin/settings?msg=Password+changed.+Other+sessions+were+signed+out.", status_code=303)


# ---------------------------------------------------------------------------
# Admin: extra logins (primary account only)
#
# Extra logins get the same workspace as the primary — every admin page
# checks only for a valid session — except this page: managing logins
# (create / delete / reset password) is restricted to the primary.
# ---------------------------------------------------------------------------
@app.get("/admin/users", response_class=HTMLResponse)
def admin_users_page(request: Request, session=Depends(get_admin_session)):
    if session is None:
        return RedirectResponse(url="/admin/login", status_code=303)
    _session, account, redirect = require_primary(request)
    if redirect is not None:
        return redirect
    accounts = []
    for row in auth.list_accounts():
        item = dict(row)
        item["is_primary_account"] = auth.is_primary(row)
        accounts.append(item)
    return render(
        request,
        "admin_users.html",
        accounts=accounts,
        current_account=account,
    )


@app.post("/admin/users/create")
def admin_user_create(
    request: Request,
    username: str = Form(...),
    password: str = Form(...),
    ui_mode: str = Form("advanced"),
    csrf: str = Form(...),
):
    session, _account, redirect = require_primary(request)
    if redirect is not None:
        return redirect
    if not auth.csrf_valid(session, csrf):
        return RedirectResponse(url="/admin/users?err=Invalid+request.", status_code=303)
    try:
        auth.create_account(username, password, ui_mode=ui_mode)
    except ValueError as exc:
        return RedirectResponse(
            url=f"/admin/users?err={_quote(str(exc))}", status_code=303
        )
    return RedirectResponse(
        url=f"/admin/users?msg={_quote('Login created for ' + username.strip() + '.')}",
        status_code=303,
    )


@app.post("/admin/users/{account_id}/reset-password")
def admin_user_reset_password(
    account_id: int,
    request: Request,
    new_password: str = Form(...),
    csrf: str = Form(...),
):
    session, _account, redirect = require_primary(request)
    if redirect is not None:
        return redirect
    if not auth.csrf_valid(session, csrf):
        return RedirectResponse(url="/admin/users?err=Invalid+request.", status_code=303)
    try:
        auth.set_account_password(account_id, new_password)
    except ValueError as exc:
        return RedirectResponse(
            url=f"/admin/users?err={_quote(str(exc))}", status_code=303
        )
    # A reset signs that login out everywhere; it must sign in afresh
    # with the new password. (Resetting the primary's own password here
    # would also sign this browser out — use Settings → Security for that,
    # which keeps the current browser signed in.)
    auth.destroy_other_sessions(account_id)
    return RedirectResponse(
        url="/admin/users?msg=Password+reset.+That+login+was+signed+out+everywhere.",
        status_code=303,
    )


@app.post("/admin/users/{account_id}/delete")
def admin_user_delete(
    account_id: int,
    request: Request,
    csrf: str = Form(...),
):
    session, _account, redirect = require_primary(request)
    if redirect is not None:
        return redirect
    if not auth.csrf_valid(session, csrf):
        return RedirectResponse(url="/admin/users?err=Invalid+request.", status_code=303)
    try:
        auth.delete_account(account_id)
    except ValueError as exc:
        return RedirectResponse(
            url=f"/admin/users?err={_quote(str(exc))}", status_code=303
        )
    return RedirectResponse(
        url="/admin/users?msg=Login+deleted+and+signed+out+everywhere.",
        status_code=303,
    )


# ---------------------------------------------------------------------------
# Admin: live recording spreadsheet (own page, separate from the big
# settings form so backend/column changes save independently)
# ---------------------------------------------------------------------------
_SPREADSHEET_KEYS = ("spreadsheet_backend", "csv_path", "xlsx_path", "gsheet_id",
                     "gsheet_sa_path", "spreadsheet_columns")


@app.get("/admin/spreadsheet", response_class=HTMLResponse)
def admin_spreadsheet_page(request: Request, session=Depends(get_admin_session)):
    if session is None:
        return RedirectResponse(url="/admin/login", status_code=303)
    settings = get_all()
    if not effective_modules(settings)["module_spreadsheet"]:
        return RedirectResponse(url="/admin?err=" + _quote("The spreadsheet module is disabled in deployment settings."), status_code=303)
    return render(
        request, "admin_spreadsheet.html",
        settings=settings,
        fields=spreadsheet.available_fields(settings),
        custom_fields=spreadsheet.parse_custom_fields(settings),
        columns=spreadsheet.parse_columns(settings),
        status=spreadsheet.backend_status(settings),
        sync_error=processing.last_sync_errors()[0],
    )


@app.post("/admin/spreadsheet")
async def admin_spreadsheet_save(request: Request, session=Depends(get_admin_session)):
    if session is None:
        return RedirectResponse(url="/admin/login", status_code=303)
    form = await request.form()
    if not auth.csrf_valid(session, form.get("csrf", "")):
        return RedirectResponse(url="/admin/spreadsheet?err=Invalid+request.", status_code=303)
    settings = get_all()
    if not effective_modules(settings)["module_spreadsheet"]:
        return RedirectResponse(url="/admin?err=" + _quote("The spreadsheet module is disabled in deployment settings."), status_code=303)
    updates = {k: str(form[k]).strip() for k in _SPREADSHEET_KEYS if k in form}
    # The column picker posts checked fields in list order; assemble the
    # canonical comma-separated value the rest of the app reads.
    if "spreadsheet_columns_form" in form:
        picks = [str(v).strip() for v in form.getlist("spreadsheet_columns_pick") if str(v).strip()]
        updates["spreadsheet_columns"] = ",".join(picks)
    from .config import set_settings, validate_settings

    problem = validate_settings(updates, settings)
    if problem:
        return RedirectResponse(url="/admin/spreadsheet?err=" + _quote(problem), status_code=303)
    set_settings(updates)
    sp_err, _idx_err = processing.sync_recording()
    if sp_err:
        return RedirectResponse(url="/admin/spreadsheet?err=" + _quote(f"Saved, but spreadsheet sync failed: {sp_err}"), status_code=303)
    return RedirectResponse(url="/admin/spreadsheet?msg=Spreadsheet+settings+saved+and+regenerated.", status_code=303)


@app.post("/admin/spreadsheet/regenerate")
async def admin_spreadsheet_regenerate(request: Request, session=Depends(get_admin_session)):
    if session is None:
        return RedirectResponse(url="/admin/login", status_code=303)
    form = await request.form()
    if not auth.csrf_valid(session, form.get("csrf", "")):
        return RedirectResponse(url="/admin/spreadsheet?err=Invalid+request.", status_code=303)
    settings = get_all()
    if not effective_modules(settings)["module_spreadsheet"]:
        return RedirectResponse(url="/admin?err=" + _quote("The spreadsheet module is disabled in deployment settings."), status_code=303)
    sp_err, _idx_err = processing.sync_recording()
    if sp_err:
        return RedirectResponse(url="/admin/spreadsheet?err=" + _quote(f"Sync failed: {sp_err}"), status_code=303)
    return RedirectResponse(url="/admin/spreadsheet?msg=Spreadsheet+regenerated.", status_code=303)


@app.post("/admin/spreadsheet/custom-fields")
async def admin_spreadsheet_custom_add(request: Request, session=Depends(get_admin_session)):
    if session is None:
        return RedirectResponse(url="/admin/login", status_code=303)
    form = await request.form()
    if not auth.csrf_valid(session, form.get("csrf", "")):
        return RedirectResponse(url="/admin/spreadsheet?err=Invalid+request.", status_code=303)
    settings = get_all()
    if not effective_modules(settings)["module_spreadsheet"]:
        return RedirectResponse(url="/admin?err=" + _quote("The spreadsheet module is disabled in deployment settings."), status_code=303)
    label = str(form.get("label") or "").strip()
    template = str(form.get("template") or "")
    problem = spreadsheet.validate_custom_field(label, template)
    if problem:
        return RedirectResponse(url="/admin/spreadsheet?err=" + _quote(problem), status_code=303)
    defs = spreadsheet.parse_custom_fields(settings)
    defs.append({"key": spreadsheet.make_custom_key(defs), "label": label, "template": template})
    from .config import set_settings

    set_settings({"spreadsheet_custom_fields": spreadsheet.dump_custom_fields(defs)})
    sp_err, _idx_err = processing.sync_recording()
    if sp_err:
        return RedirectResponse(url="/admin/spreadsheet?err=" + _quote(f"Saved, but spreadsheet sync failed: {sp_err}"), status_code=303)
    return RedirectResponse(url="/admin/spreadsheet?msg=Custom+field+added.+Tick+it+in+the+Columns+picker+to+include+it.", status_code=303)


@app.post("/admin/spreadsheet/custom-fields/delete")
async def admin_spreadsheet_custom_delete(request: Request, session=Depends(get_admin_session)):
    if session is None:
        return RedirectResponse(url="/admin/login", status_code=303)
    form = await request.form()
    if not auth.csrf_valid(session, form.get("csrf", "")):
        return RedirectResponse(url="/admin/spreadsheet?err=Invalid+request.", status_code=303)
    settings = get_all()
    if not effective_modules(settings)["module_spreadsheet"]:
        return RedirectResponse(url="/admin?err=" + _quote("The spreadsheet module is disabled in deployment settings."), status_code=303)
    key = str(form.get("key") or "").strip()
    defs = spreadsheet.parse_custom_fields(settings)
    kept = [d for d in defs if d.get("key") != key]
    if len(kept) == len(defs):
        return RedirectResponse(url="/admin/spreadsheet?err=Unknown+custom+field.", status_code=303)
    tokens = [t.strip() for t in str(settings.get("spreadsheet_columns") or "").split(",")
              if t.strip() and t.strip() != key]
    from .config import set_settings

    set_settings({
        "spreadsheet_custom_fields": spreadsheet.dump_custom_fields(kept),
        "spreadsheet_columns": ",".join(tokens) if tokens else "name,status",
    })
    sp_err, _idx_err = processing.sync_recording()
    if sp_err:
        return RedirectResponse(url="/admin/spreadsheet?err=" + _quote(f"Saved, but spreadsheet sync failed: {sp_err}"), status_code=303)
    return RedirectResponse(url="/admin/spreadsheet?msg=Custom+field+deleted.", status_code=303)


@app.get("/admin/refresh", include_in_schema=False)
def admin_refresh(request: Request, session=Depends(get_admin_session)):
    """Regenerate the spreadsheet + bot index now (manual sync)."""
    if session is None:
        return RedirectResponse(url="/admin/login", status_code=303)
    sp_err, idx_err = processing.sync_recording()
    messages = []
    if not sp_err:
        messages.append("Spreadsheet synced")
    else:
        messages.append(f"Spreadsheet error: {sp_err}")
    if not idx_err:
        messages.append("Bot index synced")
    else:
        messages.append(f"Bot index error: {idx_err}")
    return JSONResponse({"ok": True, "messages": messages})


# ---------------------------------------------------------------------------
# Admin: exports (formats, custom layouts, ZIP bundles)
# ---------------------------------------------------------------------------
@app.get("/admin/exports", response_class=HTMLResponse)
def admin_exports_page(request: Request, session=Depends(get_admin_session)):
    if session is None:
        return RedirectResponse(url="/admin/login", status_code=303)
    if not effective_modules(get_all())["module_exports"]:
        return RedirectResponse(url="/admin?err=" + _quote("The exports module is disabled in deployment settings."), status_code=303)
    _statuses = list(STATUSES)
    for _row in processing.get_submissions(practice=False):
        _st = str(_row.get("status") or "").strip()
        if _st and _st not in _statuses:
            _statuses.append(_st)
    _statuses = _statuses[:len(STATUSES)] + sorted(_statuses[len(STATUSES):])
    return render(
        request,
        "admin_exports.html",
        layouts=exports.list_layouts(),
        files=exports.list_export_files(),
        fields=exports.FIELDS,
        formats=exports.EXPORT_FORMATS,
        export_statuses=_statuses,
        settings=get_all(),
    )


def _export_layout(form, fmt: str) -> Tuple[list, str]:
    layout_id = form.get("layout_id")
    try:
        layout_id = int(layout_id) if layout_id else None
    except (TypeError, ValueError):
        layout_id = None
    return exports.get_layout_for(fmt, layout_id)


def _export_statuses(form):
    """Status selection from the export/ZIP forms: ticked checkboxes post
    one `status` value each plus a status_form marker (marker with no
    boxes ticked = all statuses). Without the marker (old clients), a
    single status value is honored, defaulting to approved."""
    if "status_form" in form:
        return [str(v).strip() for v in form.getlist("status") if str(v).strip()]
    return str(form.get("status", "approved")).strip()


@app.post("/admin/exports/generate")
async def admin_exports_generate(request: Request, session=Depends(get_admin_session)):
    if session is None:
        return RedirectResponse(url="/admin/login", status_code=303)
    if not effective_modules(get_all())["module_exports"]:
        return RedirectResponse(url="/admin?err=" + _quote("The exports module is disabled in deployment settings."), status_code=303)
    form = await request.form()
    if not auth.csrf_valid(session, form.get("csrf", "")):
        return RedirectResponse(url="/admin/exports?err=Invalid+request.", status_code=303)
    if _session_practice(session):
        return RedirectResponse(url="/admin/exports?err=" + _quote("Practice mode makes no real exports — leave practice mode to generate a DB/ZIP. The practice import's own DB download is available from Lite import."), status_code=303)
    fmt = str(form.get("format", "csv")).strip().lower()
    if fmt not in exports.EXPORT_FORMATS:
        return RedirectResponse(url="/admin/exports?err=Unknown+export+format.", status_code=303)
    layout, layout_name = _export_layout(form, fmt)
    # No status field at all (e.g. an old bookmark) defaults to approved;
    # an explicit choice — including "All" — is always honored.
    submissions = exports.filter_submissions(
        processing.get_submissions(practice=False),
        status=_export_statuses(form),
        visibility=str(form.get("visibility", "")).strip(),
        query=str(form.get("q", "")).strip(),
    )
    db_basename = str(form.get("db_basename") or get_all().get("export_db_basename", "submissions")).strip() or "submissions"
    data, filename = exports.export(submissions, layout, fmt, db_basename=db_basename)
    if str(form.get("dest") or "both") == "pc":
        # Download to the admin's computer only — no copy kept on the server.
        return Response(data, media_type=exports.FORMAT_MIME[fmt],
                        headers={"Content-Disposition": f'attachment; filename="{filename}"'})
    saved = exports.save_export_file(data, filename)
    return FileResponse(saved, filename=filename, media_type=exports.FORMAT_MIME[fmt])


@app.post("/admin/exports/zip")
async def admin_exports_zip(request: Request, session=Depends(get_admin_session)):
    if session is None:
        return RedirectResponse(url="/admin/login", status_code=303)
    if not effective_modules(get_all())["module_exports"]:
        return RedirectResponse(url="/admin?err=" + _quote("The exports module is disabled in deployment settings."), status_code=303)
    form = await request.form()
    if not auth.csrf_valid(session, form.get("csrf", "")):
        return RedirectResponse(url="/admin/exports?err=Invalid+request.", status_code=303)
    if _session_practice(session):
        return RedirectResponse(url="/admin/exports?err=" + _quote("Practice mode makes no real exports — leave practice mode to generate a DB/ZIP. The practice import's own DB download is available from Lite import."), status_code=303)
    fmt = str(form.get("format", "csv")).strip().lower()
    if fmt not in exports.EXPORT_FORMATS:
        return RedirectResponse(url="/admin/exports?err=Unknown+export+format.", status_code=303)
    layout, layout_name = _export_layout(form, fmt)
    submissions = exports.filter_submissions(
        processing.get_submissions(practice=False),
        status=_export_statuses(form),
        visibility=str(form.get("visibility", "")).strip(),
        query=str(form.get("q", "")).strip(),
    )
    extract_dir = str(form.get("extract_dir") or get_all().get("zip_extract_dir", "sounds")).strip() or "sounds"
    audio_subdir = str(form.get("audio_subdir") or get_all().get("zip_audio_subdir", "sounds")).strip() or "sounds"
    db_basename = str(form.get("db_basename") or get_all().get("export_db_basename", "submissions")).strip() or "submissions"
    data, error = exports.build_zip(
        submissions, layout, fmt, extract_dir, audio_subdir, db_basename, get_all()
    )
    if error:
        return RedirectResponse(url=f"/admin/exports?err={_quote(error)}", status_code=303)
    filename = f"{db_basename}.zip"
    if str(form.get("dest") or "both") == "pc":
        return Response(data, media_type=exports.FORMAT_MIME["zip"],
                        headers={"Content-Disposition": f'attachment; filename="{filename}"'})
    saved = exports.save_export_file(data, filename)
    return FileResponse(saved, filename=filename, media_type=exports.FORMAT_MIME["zip"])


@app.post("/admin/exports/layouts")
async def admin_exports_save_layout(request: Request, session=Depends(get_admin_session)):
    if session is None:
        return RedirectResponse(url="/admin/login", status_code=303)
    if not effective_modules(get_all())["module_exports"]:
        return RedirectResponse(url="/admin?err=" + _quote("The exports module is disabled in deployment settings."), status_code=303)
    form = await request.form()
    if not auth.csrf_valid(session, form.get("csrf", "")):
        return RedirectResponse(url="/admin/exports?err=Invalid+request.", status_code=303)
    name = str(form.get("layout_name", "")).strip()
    fmt = str(form.get("layout_format", "csv")).strip().lower()
    definition = [
        {"field": f, "header": h}
        for f, h in zip(form.getlist("f_field"), form.getlist("f_header"))
        if f.strip()
    ]
    make_default = str(form.get("make_default", "")).lower() in ("1", "true", "yes", "on")
    try:
        exports.save_layout(name, fmt, definition, make_default=make_default)
    except ValueError as exc:
        return RedirectResponse(url=f"/admin/exports?err={_quote(str(exc))}", status_code=303)
    return RedirectResponse(url="/admin/exports?msg=Layout+saved.", status_code=303)


@app.post("/admin/exports/layouts/delete")
async def admin_exports_delete_layout(request: Request, session=Depends(get_admin_session)):
    if session is None:
        return RedirectResponse(url="/admin/login", status_code=303)
    if not effective_modules(get_all())["module_exports"]:
        return RedirectResponse(url="/admin?err=" + _quote("The exports module is disabled in deployment settings."), status_code=303)
    form = await request.form()
    if not auth.csrf_valid(session, form.get("csrf", "")):
        return RedirectResponse(url="/admin/exports?err=Invalid+request.", status_code=303)
    try:
        exports.delete_layout(int(form.get("layout_id", "0")))
    except (ValueError, TypeError) as exc:
        return RedirectResponse(url=f"/admin/exports?err={_quote(str(exc))}", status_code=303)
    return RedirectResponse(url="/admin/exports?msg=Layout+deleted.", status_code=303)


@app.post("/admin/exports/layouts/default")
async def admin_exports_set_default_layout(request: Request, session=Depends(get_admin_session)):
    if session is None:
        return RedirectResponse(url="/admin/login", status_code=303)
    if not effective_modules(get_all())["module_exports"]:
        return RedirectResponse(url="/admin?err=" + _quote("The exports module is disabled in deployment settings."), status_code=303)
    form = await request.form()
    if not auth.csrf_valid(session, form.get("csrf", "")):
        return RedirectResponse(url="/admin/exports?err=Invalid+request.", status_code=303)
    try:
        exports.set_default(int(form.get("layout_id", "0")))
    except (ValueError, TypeError) as exc:
        return RedirectResponse(url=f"/admin/exports?err={_quote(str(exc))}", status_code=303)
    return RedirectResponse(url="/admin/exports?msg=Default+layout+set.", status_code=303)


@app.get("/admin/exports/download/{name}")
def admin_exports_download(request: Request, name: str, session=Depends(get_admin_session)):
    if session is None:
        return RedirectResponse(url="/admin/login", status_code=303)
    if not effective_modules(get_all())["module_exports"]:
        return RedirectResponse(url="/admin?err=" + _quote("The exports module is disabled in deployment settings."), status_code=303)
    path = exports.export_file_path(name)
    if path is None:
        return HTMLResponse("File not found", status_code=404)
    ext = name.rsplit(".", 1)[-1].lower()
    media = exports.FORMAT_MIME.get(ext, "application/octet-stream")
    return FileResponse(path, filename=name, media_type=media)
