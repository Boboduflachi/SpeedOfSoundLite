"""Remote-backend integration helpers.

When SpeedOfSound runs as a pipeline backend attached to another site's
submission page, the two servers talk over HTTPS with shared secrets:

- Jobs arrive at ``POST /api/jobs`` with the ``remote_api_token`` bearer
  token (server-to-server). The partner site can also poll
  ``GET /api/jobs/{job_id}`` and fetch the finished file from
  ``GET /api/jobs/{job_id}/file``.
- Completions are pushed back to the partner's ``remote_callback_url`` as
  JSON webhooks signed with HMAC-SHA256 (``X-SpeedOfSound-Signature``).
- If the partner page already makes viewers log in with Twitch, it can
  *assert* that identity instead of us redoing OAuth: it signs
  ``twitch_login`` / ``twitch_user_id`` / timestamp with the shared
  ``trusted_assertion_secret`` and we verify signature + freshness.

Everything here is stdlib-only so the module stays portable.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import secrets
import time
import urllib.request
from typing import Optional

ASSERTION_MAX_AGE_SECONDS = 300


# ---------------------------------------------------------------------------
# Trusted Twitch assertions (delegated identity)
# ---------------------------------------------------------------------------
def _canonical_timestamp(asserted_at) -> str:
    """Canonical form of the assertion timestamp for signing.

    The message is ``login.lower() \\n user_id.strip() \\n ts`` where `ts` is
    the integer epoch second as plain decimal text. Float spellings like
    "1700000000.0" are normalized to "1700000000" so partner pages that
    build the message from scratch (rather than calling `sign_assertion`)
    don't mismatch on formatting.
    """
    text = str(asserted_at).strip()
    try:
        value = float(text)
    except (TypeError, ValueError):
        return text
    return str(int(value)) if value.is_integer() else text


def assertion_message(twitch_login: str, twitch_user_id: str, asserted_at) -> bytes:
    return (
        f"{str(twitch_login).strip().lower()}\n"
        f"{str(twitch_user_id).strip()}\n"
        f"{_canonical_timestamp(asserted_at)}"
    ).encode("utf-8")


def sign_assertion(secret: str, twitch_login: str, twitch_user_id: str, asserted_at) -> str:
    """Partner-side signing helper (also used by tests / integrations)."""
    return hmac.new(
        (secret or "").encode("utf-8"),
        assertion_message(twitch_login, twitch_user_id, asserted_at),
        hashlib.sha256,
    ).hexdigest()


def verify_assertion(
    secret: str,
    twitch_login: str,
    twitch_user_id: str,
    asserted_at,
    signature: str,
    now: Optional[float] = None,
    max_age: int = ASSERTION_MAX_AGE_SECONDS,
) -> tuple[bool, str]:
    """Verify a partner-signed Twitch assertion. Returns (ok, error)."""
    if not (secret or "").strip():
        return False, "Trusted assertions are not configured (no shared secret)."
    if not (twitch_login or "").strip():
        return False, "Missing asserted Twitch login."
    if not (twitch_user_id or "").strip():
        return False, "Missing asserted Twitch user ID."
    if not (signature or "").strip():
        return False, "Missing assertion signature."
    try:
        ts = int(float(str(asserted_at).strip()))
    except (TypeError, ValueError):
        return False, "Invalid assertion timestamp."
    current = time.time() if now is None else now
    if abs(current - ts) > max_age:
        return False, "Assertion has expired — please submit again from the partner page."
    expected = sign_assertion(secret, twitch_login, twitch_user_id, asserted_at)
    if not secrets.compare_digest(expected, str(signature).strip().lower()):
        return False, "Invalid assertion signature."
    return True, ""


# ---------------------------------------------------------------------------
# Signed webhook callbacks
# ---------------------------------------------------------------------------
def callback_secret(settings: dict) -> str:
    """HMAC key for outbound webhooks: dedicated secret, falling back to the
    remote API token so a one-secret setup still gets signed callbacks."""
    return (settings.get("remote_callback_secret") or "").strip() or (
        settings.get("remote_api_token") or ""
    ).strip()


def sign_body(secret: str, body: bytes) -> str:
    return hmac.new((secret or "").encode("utf-8"), body, hashlib.sha256).hexdigest()


def file_delivery_mode(settings) -> str:
    """How the partner retrieves the finished file: 'fetch' or 'url'."""
    mode = str((settings or {}).get("remote_file_delivery") or "fetch").strip().lower()
    return "url" if mode == "url" else "fetch"


def callback_event_enabled(settings, event: str) -> bool:
    """Whether a webhook for this event is enabled (default: both events)."""
    raw = str((settings or {}).get("remote_callback_events") or "both").strip().lower()
    if raw in ("", "both", "all"):
        return True
    if raw == "none":
        return False
    parts = {part.strip() for part in raw.replace(";", ",").split(",") if part.strip()}
    if event == "submission.processed":
        return "processed" in parts or "submission.processed" in parts
    if event == "submission.reviewed":
        return "reviewed" in parts or "submission.reviewed" in parts
    return event in parts


def build_payload(row: dict, event: str, settings=None) -> dict:
    """JSON body delivered to the partner site for a finished job/review."""
    command = row.get("command") or row.get("name") or ""
    trigger = None
    if row.get("status") == "approved":
        trigger = ("!" if row.get("visibility") == "public" else "#") + command
    return {
        "event": event,
        "job_id": row.get("external_id") or str(row.get("id") or ""),
        "submission_id": row.get("id"),
        "name": row.get("name"),
        "command": command or None,
        "trigger": trigger,
        "visibility": row.get("visibility"),
        "status": row.get("status"),
        "submitter": row.get("submitter"),
        "file_url": row.get("file_url"),
        "file_delivery": file_delivery_mode(settings),
        "duration_seconds": row.get("duration_seconds"),
        "loudness_lufs": row.get("loudness_lufs"),
        "source": row.get("source"),
        "source_url": row.get("source_url"),
        "error": row.get("error") or None,
        "review_note": row.get("review_note") if row.get("status") == "rejected" else None,
        "created_at": row.get("created_at"),
        "reviewed_at": row.get("reviewed_at"),
    }


def send_callback(
    row: dict,
    settings: dict,
    event: str = "submission.processed",
    opener=None,
    timeout: float = 8.0,
) -> bool:
    """POST the signed payload to the configured callback URL.

    Returns True on a 2xx response. Failures are swallowed (polling remains
    available as the reliable path) — this only ever reports, never raises.
    """
    url = (settings.get("remote_callback_url") or "").strip()
    if not url or not row.get("external_id"):
        return False
    if not callback_event_enabled(settings, event):
        return False
    body = json.dumps(build_payload(row, event, settings), sort_keys=True).encode("utf-8")
    headers = {
        "Content-Type": "application/json",
        "X-SpeedOfSound-Event": event,
        "X-SpeedOfSound-Job-ID": str(row.get("external_id")),
        "X-SpeedOfSound-Delivery": secrets.token_urlsafe(12),
    }
    secret = callback_secret(settings)
    if secret:
        headers["X-SpeedOfSound-Signature"] = f"sha256={sign_body(secret, body)}"
    request = urllib.request.Request(url, data=body, headers=headers, method="POST")
    open_fn = opener or urllib.request.urlopen
    try:
        with open_fn(request, timeout=timeout) as resp:
            status = getattr(resp, "status", 200)
            return 200 <= int(status) < 300
    except Exception as exc:  # noqa: BLE001 - webhook is best-effort by design
        print(f"[soundtst] Remote callback for job {row.get('external_id')} failed: {exc}")
        return False
