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


def get_admin():
    with get_conn() as conn:
        return conn.execute("SELECT * FROM admins ORDER BY id LIMIT 1").fetchone()


def create_admin(username: str, password: str) -> None:
    if not password_is_strong(password):
        raise ValueError("Password must be at least 12 characters with at least 3 of: lowercase, uppercase, digits, symbols.")
    with get_conn() as conn:
        conn.execute(
            "INSERT INTO admins(username, password_hash, created_at) VALUES(?, ?, ?) "
            "ON CONFLICT(username) DO UPDATE SET password_hash = excluded.password_hash",
            (username, hash_password(password), now_iso()),
        )


def set_admin_password(new_password: str) -> None:
    if not password_is_strong(new_password):
        raise ValueError("Password must be at least 12 characters with at least 3 of: lowercase, uppercase, digits, symbols.")
    with get_conn() as conn:
        row = conn.execute("SELECT id FROM admins ORDER BY id LIMIT 1").fetchone()
        if row is None:
            raise ValueError("No admin account exists.")
        conn.execute(
            "UPDATE admins SET password_hash = ? WHERE id = ?",
            (hash_password(new_password), row["id"]),
        )


def _count_failures(ip: str, minutes: int) -> int:
    cutoff = (datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(minutes=minutes)).isoformat()
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT success, created_at FROM login_attempts WHERE ip = ? ORDER BY id DESC LIMIT 20",
            (ip,),
        ).fetchall()
    return sum(1 for r in rows if not r["success"] and r["created_at"] >= cutoff)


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


def authenticate(username: str, password: str, ip: str, lockout_minutes: int = 15, max_attempts: int = 5):
    """Returns (admin_row, error_message). admin_row is None on failure."""
    if _count_failures(ip, lockout_minutes) >= max_attempts:
        return None, f"Too many failed login attempts. Locked out for {lockout_minutes} minutes."
    admin = get_admin()
    ok = False
    if admin is not None and hmac.compare_digest(str(admin["username"]).lower(), username.strip().lower()):
        ok = verify_password(password, admin["password_hash"])
    _record_attempt(ip, username.strip().lower(), ok)
    if not ok:
        return None, "Invalid username or password."
    return admin, None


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


def csrf_valid(session_row, submitted_token: str) -> bool:
    return bool(session_row) and bool(submitted_token) and hmac.compare_digest(
        session_row["csrf_token"], submitted_token
    )
