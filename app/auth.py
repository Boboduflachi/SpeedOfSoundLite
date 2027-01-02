"""Admin authentication.

- Passwords: PBKDF2-HMAC-SHA256, 1.2M iterations, per-user random salt.
- Sessions: opaque random token in an HttpOnly cookie; only the SHA-256
  hash of the token is stored server-side, with an expiry.
- CSRF: per-session token validated on every state-changing admin form.
- Rate limiting: repeated failed logins per IP are counted and locked out.
"""
from __future__ import annotations

import hashlib
import hmac
import secrets
import datetime
import re
from typing import Optional

from .database import get_conn, now_iso

PBKDF2_ITERATIONS = 1_200_000
PBKDF2_ALGO = "pbkdf2_sha256"
SESSION_COOKIE = "soundtst_session"
SESSION_TTL_DAYS = 7
UI_MODES = ("simple", "advanced")


def _hash_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    dk = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, PBKDF2_ITERATIONS)
    return f"{PBKDF2_ALGO}${PBKDF2_ITERATIONS}${salt.hex()}${dk.hex()}"


def verify_password(password: str, stored: str) -> bool:
    try:
        algo, iterations, salt_hex, dk_hex = stored.split("$")
        if algo != PBKDF2_ALGO:
            return False
        dk = hashlib.pbkdf2_hmac(
            "sha256", password.encode("utf-8"), bytes.fromhex(salt_hex), int(iterations)
        )
        return hmac.compare_digest(dk.hex(), dk_hex)
    except (ValueError, TypeError):
        return False


def password_is_strong(password: str) -> bool:
    """Minimum 12 chars and at least 3 of: lower, upper, digit, symbol."""
    if len(password) < 12:
        return False
    checks = [
        bool(re.search(r"[a-z]", password)),
        bool(re.search(r"[A-Z]", password)),
        bool(re.search(r"\d", password)),
        bool(re.search(r"[^A-Za-z0-9]", password)),
    ]
    return sum(checks) >= 3


def _row_values(row) -> dict:
    if row is None:
        return {}
    try:
        return dict(row)
    except Exception:  # noqa: BLE001 - defensive; callers pass sqlite rows
        return {}


def is_primary(row) -> bool:
    """True for the primary (first) login account.

    Extra logins have role ``user`` and get the same app access as the
    primary, except they cannot manage other logins. The role check is
    authoritative after `init_db` migration; the earliest-id fallback
    covers a pre-migration row handed to us directly.
    """
    if row is None:
        return False
    if isinstance(row, int):
        row = get_account_by_id(row)
        if row is None:
            return False
    values = _row_values(row)
    if str(values.get("role") or "").strip().lower() == "admin":
        return True
    if values.get("role"):
        return False
    with get_conn() as conn:
        primary = conn.execute("SELECT MIN(id) AS pid FROM admins").fetchone()
    return bool(
        primary is not None
        and primary["pid"] is not None
        and values.get("id") == primary["pid"]
    )


def get_primary_admin():
    """The primary login account (role `admin`, else the earliest account)."""
    with get_conn() as conn:
        try:
            row = conn.execute(
                "SELECT * FROM admins WHERE role='admin' ORDER BY id LIMIT 1"
            ).fetchone()
        except Exception:  # noqa: BLE001 - pre-migration DB without role col
            row = None
        if row is not None:
            return row
        return conn.execute(
            "SELECT * FROM admins ORDER BY id LIMIT 1"
        ).fetchone()


def get_admin():
    """Backwards-compatible alias: the primary login account."""
    return get_primary_admin()


def get_account(username: str):
    """Account with this username (case-insensitive), or None."""
    cleaned = (username or "").strip()
    if not cleaned:
        return None
    with get_conn() as conn:
        return conn.execute(
            "SELECT * FROM admins WHERE lower(username) = lower(?) ORDER BY id LIMIT 1",
            (cleaned,),
        ).fetchone()


def get_account_by_id(account_id: int):
    with get_conn() as conn:
        return conn.execute(
            "SELECT * FROM admins WHERE id = ?", (account_id,)
        ).fetchone()


def list_accounts():
    with get_conn() as conn:
        return conn.execute("SELECT * FROM admins ORDER BY id").fetchall()


def has_any_account() -> bool:
    with get_conn() as conn:
        return conn.execute("SELECT 1 FROM admins LIMIT 1").fetchone() is not None


def _clean_username(username: str) -> str:
    cleaned = (username or "").strip()
    if not (3 <= len(cleaned) <= 40):
        raise ValueError("Username must be 3-40 characters long.")
    if any(ch.isspace() or ord(ch) < 32 for ch in cleaned):
        raise ValueError("Username cannot contain spaces or control characters.")
    return cleaned


def create_admin(username: str, password: str) -> None:
    """Create the primary account during first-time setup only.

    Refuses when any account already exists: the setup endpoint must
    never become a password-reset (or second-account) back door for
    unauthenticated callers. Extra logins are created afterwards by the
    signed-in primary via `create_account`.
    """
    username = _clean_username(username)
    if not password_is_strong(password):
        raise ValueError("Password must be at least 12 characters with at least 3 of: lowercase, uppercase, digits, symbols.")
    with get_conn() as conn:
        if conn.execute("SELECT 1 FROM admins LIMIT 1").fetchone():
            raise ValueError("An account already exists.")
        conn.execute(
            "INSERT INTO admins(username, password_hash, role, ui_mode, created_at) VALUES(?, ?, 'admin', 'advanced', ?)",
            (username, hash_password(password), now_iso()),
        )


def create_account(username: str, password: str, ui_mode: str = "advanced") -> int:
    """Create an extra login (role `user`). Caller must be the primary.

    `ui_mode` is the account's landing mode after login: the guided
    Simple page or the full Advanced dashboard.
    """
    username = _clean_username(username)
    ui_mode = (ui_mode or "advanced").strip().lower()
    if ui_mode not in UI_MODES:
        raise ValueError("Starting mode must be simple or advanced.")
    if not password_is_strong(password):
        raise ValueError("Password must be at least 12 characters with at least 3 of: lowercase, uppercase, digits, symbols.")
    with get_conn() as conn:
        duplicate = conn.execute(
            "SELECT 1 FROM admins WHERE lower(username) = lower(?) LIMIT 1",
            (username,),
        ).fetchone()
        if duplicate is not None:
            raise ValueError("That username is already taken.")
        cur = conn.execute(
            "INSERT INTO admins(username, password_hash, role, ui_mode, created_at) VALUES(?, ?, 'user', ?, ?)",
            (username, hash_password(password), ui_mode, now_iso()),
        )
        return int(cur.lastrowid)


def ui_mode_of(row) -> str:
    """An account's saved landing mode ('simple' or 'advanced')."""
    if isinstance(row, int):
        row = get_account_by_id(row)
    mode = str(_row_values(row).get("ui_mode") or "").strip().lower()
    return mode if mode in UI_MODES else "advanced"


def set_ui_mode(account_id: int, mode: str) -> None:
    """Save one account's landing mode. Other accounts are unaffected."""
    normalized = (mode or "").strip().lower()
    if normalized not in UI_MODES:
        raise ValueError("Mode must be simple or advanced.")
    with get_conn() as conn:
        if conn.execute(
            "SELECT 1 FROM admins WHERE id = ?", (account_id,)
        ).fetchone() is None:
            raise ValueError("No such account exists.")
        conn.execute(
            "UPDATE admins SET ui_mode = ? WHERE id = ?",
            (normalized, account_id),
        )


def simple_guide_of(row) -> bool:
    """Whether an account shows the Simple-mode 'Do this next' banner.

    Default is on — the guidance is there until the person who knows
    the workflow turns it off for their own login.
    """
    if isinstance(row, int):
        row = get_account_by_id(row)
    value = _row_values(row).get("show_simple_guide", 1)
    if isinstance(value, str):
        return value.strip().lower() not in ("0", "off", "false", "no")
    return bool(value)


def set_simple_guide(account_id: int, enabled: bool) -> None:
    """Save one account's 'Do this next' banner preference."""
    with get_conn() as conn:
        if conn.execute(
            "SELECT 1 FROM admins WHERE id = ?", (account_id,)
        ).fetchone() is None:
            raise ValueError("No such account exists.")
        conn.execute(
            "UPDATE admins SET show_simple_guide = ? WHERE id = ?",
            (1 if enabled else 0, account_id),
        )


def practice_mode_of(row) -> bool:
    """Whether an account is currently in practice mode.

    Practice mode is per login: while on, that login works only with
    practice-tagged sounds/imports, and practice-tagged work never
    surfaces in any login's real-job views. Default off (real job).
    """
    if isinstance(row, int):
        row = get_account_by_id(row)
    value = _row_values(row).get("practice_mode", 0)
    if isinstance(value, str):
        return value.strip().lower() in ("1", "on", "true", "yes")
    return bool(value)


def set_practice_mode(account_id: int, enabled: bool) -> None:
    """Save one account's practice-mode state."""
    with get_conn() as conn:
        if conn.execute(
            "SELECT 1 FROM admins WHERE id = ?", (account_id,)
        ).fetchone() is None:
            raise ValueError("No such account exists.")
        conn.execute(
            "UPDATE admins SET practice_mode = ? WHERE id = ?",
            (1 if enabled else 0, account_id),
        )


def set_account_password(account_id: int, new_password: str) -> None:
    """Set one account's password (its own change, or a primary reset)."""
    if not password_is_strong(new_password):
        raise ValueError("Password must be at least 12 characters with at least 3 of: lowercase, uppercase, digits, symbols.")
    with get_conn() as conn:
        if conn.execute(
            "SELECT 1 FROM admins WHERE id = ?", (account_id,)
        ).fetchone() is None:
            raise ValueError("No such account exists.")
        conn.execute(
            "UPDATE admins SET password_hash = ? WHERE id = ?",
            (hash_password(new_password), account_id),
        )


def set_admin_password(new_password: str, account_id: int | None = None) -> None:
    """Backwards-compatible helper: set the primary's password by default,
    or a specific account's when `account_id` is given."""
    if account_id is None:
        primary = get_primary_admin()
        if primary is None:
            raise ValueError("No admin account exists.")
        account_id = primary["id"]
    set_account_password(account_id, new_password)


def delete_account(account_id: int) -> None:
    """Delete an extra login and its sessions. The primary cannot be deleted."""
    with get_conn() as conn:
        row = conn.execute(
            "SELECT * FROM admins WHERE id = ?", (account_id,)
        ).fetchone()
        if row is None:
            raise ValueError("No such account exists.")
        if is_primary(row):
            raise ValueError("The primary login cannot be deleted.")
        conn.execute("DELETE FROM sessions WHERE admin_id = ?", (account_id,))
        conn.execute("DELETE FROM admins WHERE id = ?", (account_id,))


def _count_failures(ip: str, minutes: int, subject: str = "") -> tuple[int, int]:
    """(failures_from_this_ip, failures_for_this_account) in the window.

    Lockout is primarily per-IP, with a higher account-wide threshold so
    rotating IPs can't grind a single admin account forever — while one
    abusive IP can't lock the admin out from everywhere at the normal
    per-IP limit.
    """
    cutoff = (datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(minutes=minutes)).isoformat()
    with get_conn() as conn:
        by_ip = conn.execute(
            "SELECT success, created_at FROM login_attempts WHERE ip = ? ORDER BY id DESC LIMIT 50",
            (ip,),
        ).fetchall()
        by_subject = []
        if subject:
            by_subject = conn.execute(
                "SELECT success, created_at FROM login_attempts WHERE subject = ? ORDER BY id DESC LIMIT 100",
                (subject.strip().lower(),),
            ).fetchall()
    ip_n = sum(1 for r in by_ip if not r["success"] and r["created_at"] >= cutoff)
    subj_n = sum(1 for r in by_subject if not r["success"] and r["created_at"] >= cutoff)
    return ip_n, subj_n


def _record_attempt(ip: str, subject: str, success: bool) -> None:
    with get_conn() as conn:
        conn.execute(
            "INSERT INTO login_attempts(ip, subject, success, created_at) VALUES(?, ?, ?, ?)",
            (ip, subject, 1 if success else 0, now_iso()),
        )
        # Housekeeping: drop attempts older than 2 days.
        conn.execute(
            "DELETE FROM login_attempts WHERE created_at < ?",
            ((datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(days=2)).isoformat(),),
        )


API_TOKEN_MAX_FAILURES = 30
API_TOKEN_WINDOW_MINUTES = 5


def api_token_blocked(ip: str) -> bool:
    """True when this IP has burned its API-token failure budget in the
    window (per-IP, so an attacker can't lock out the legitimate bot,
    which presents one stable IP and a correct token)."""
    if not ip:
        return False
    failures, _ = _count_failures(ip, API_TOKEN_WINDOW_MINUTES)
    return failures >= API_TOKEN_MAX_FAILURES


def record_api_token_failure(ip: str) -> None:
    if ip:
        _record_attempt(ip, "apitoken", False)


# Account-wide lockout threshold multiplier: rotating IPs share this
# larger budget, so a single hostile IP cannot lock the admin out
# everywhere at the per-IP limit.
ACCOUNT_LOCKOUT_MULTIPLIER = 3


def authenticate(username: str, password: str, ip: str, lockout_minutes: int = 15, max_attempts: int = 5):
    """Returns (admin_row, error_message). admin_row is None on failure."""
    ip_failures, account_failures = _count_failures(ip, lockout_minutes, subject=username)
    if ip_failures >= max_attempts or account_failures >= max_attempts * ACCOUNT_LOCKOUT_MULTIPLIER:
        return None, f"Too many failed login attempts. Locked out for {lockout_minutes} minutes."
    account = get_account(username)
    ok = False
    if account is not None:
        ok = verify_password(password, account["password_hash"])
    _record_attempt(ip, username.strip().lower(), ok)
    if not ok:
        return None, "Invalid username or password."
    return account, None


def create_session(admin_id: int, ttl_days: int = SESSION_TTL_DAYS) -> tuple[str, str]:
    """Returns (raw_token, csrf_token). Only the token hash is stored."""
    token = secrets.token_urlsafe(32)
    csrf = secrets.token_urlsafe(32)
    expires = (
        datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(days=ttl_days)
    ).isoformat(timespec="seconds")
    with get_conn() as conn:
        conn.execute(
            "INSERT INTO sessions(token_hash, admin_id, csrf_token, created_at, expires_at) VALUES(?, ?, ?, ?, ?)",
            (_hash_token(token), admin_id, csrf, now_iso(), expires),
        )
    return token, csrf


def get_session(raw_token: Optional[str]):
    """Returns the session row if valid (not expired), else None."""
    if not raw_token:
        return None
    with get_conn() as conn:
        row = conn.execute(
            "SELECT * FROM sessions WHERE token_hash = ?", (_hash_token(raw_token),)
        ).fetchone()
        if row is None:
            return None
        if row["expires_at"] <= now_iso():
            conn.execute("DELETE FROM sessions WHERE token_hash = ?", (row["token_hash"],))
            return None
        return row


def destroy_session(raw_token: Optional[str]) -> None:
    if raw_token:
        with get_conn() as conn:
            conn.execute("DELETE FROM sessions WHERE token_hash = ?", (_hash_token(raw_token),))


def destroy_other_sessions(admin_id: int, keep_raw_token: Optional[str] = None) -> int:
    """Invalidate every session for an admin except the caller's own.
    Used after a password change so a stolen/old session dies with the
    old password. Returns how many sessions were revoked."""
    keep_hash = _hash_token(keep_raw_token) if keep_raw_token else ""
    with get_conn() as conn:
        if keep_hash:
            cur = conn.execute(
                "DELETE FROM sessions WHERE admin_id = ? AND token_hash != ?",
                (admin_id, keep_hash),
            )
        else:
            cur = conn.execute("DELETE FROM sessions WHERE admin_id = ?", (admin_id,))
    return cur.rowcount or 0


def purge_expired_sessions() -> int:
    """Drop expired sessions and ancient login attempts. Returns the
    number of sessions removed. Called at login time as housekeeping."""
    now = now_iso()
    with get_conn() as conn:
        cur = conn.execute("DELETE FROM sessions WHERE expires_at <= ?", (now,))
    return cur.rowcount or 0


def csrf_valid(session_row, submitted_token: str) -> bool:
    return bool(session_row) and bool(submitted_token) and hmac.compare_digest(
        session_row["csrf_token"], submitted_token
    )
