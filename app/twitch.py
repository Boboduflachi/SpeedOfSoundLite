"""Optional Twitch sign-in for submitters (OAuth2 authorization-code flow).

Only used when the admin enables "Require Twitch sign-in" in Settings and
provides a Twitch app Client ID/Secret (https://dev.twitch.tv/console).
The viewer identity is stored in a signed cookie so a submitted sound's
Twitch username always matches the signed-in account.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import urllib.error
import urllib.parse
import urllib.request

AUTHORIZE_URL = "https://id.twitch.tv/oauth2/authorize"
TOKEN_URL = "https://id.twitch.tv/oauth2/token"
USER_URL = "https://api.twitch.tv/helix/users"


def _sign(username: str, secret: str) -> str:
    mac = hmac.new(secret.encode("utf-8"), username.lower().encode("utf-8"), hashlib.sha256)
    return mac.hexdigest()


def cookie_value(username: str, secret: str) -> str:
    """Signed cookie payload: `<login>.<signature>`."""
    return f"{username.lower()}.{_sign(username, secret)}"


def verify_cookie(value: str | None, secret: str) -> str | None:
    """Return the Twitch login from a signed cookie, or None if invalid."""
    if not value or not secret or "." not in value:
        return None
    username, signature = value.rsplit(".", 1)
    if not username:
        return None
    if hmac.compare_digest(signature, _sign(username, secret)):
        return username
    return None


def authorize_url(client_id: str, redirect_uri: str, state: str) -> str:
    params = {
        "client_id": client_id,
        "redirect_uri": redirect_uri,
        "response_type": "code",
        "scope": "user:read:email",
        "state": state,
    }
    return f"{AUTHORIZE_URL}?{urllib.parse.urlencode(params)}"


def _request_json(url: str, data: bytes | None = None, headers: dict | None = None) -> dict:
    req = urllib.request.Request(url, data=data, headers=headers or {}, method="POST" if data else "GET")
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:  # noqa: S310 - fixed Twitch endpoints
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", "replace")[:300]
        raise ValueError(f"Twitch request failed ({exc.code}): {body}") from exc
    except (urllib.error.URLError, TimeoutError, json.JSONDecodeError) as exc:
        raise ValueError(f"Could not reach Twitch: {exc}") from exc


def exchange_code(code: str, client_id: str, secret: str, redirect_uri: str) -> str:
    """Trade an authorization code for an access token."""
    data = urllib.parse.urlencode({
        "client_id": client_id,
        "client_secret": secret,
        "code": code,
        "grant_type": "authorization_code",
        "redirect_uri": redirect_uri,
    }).encode("utf-8")
    payload = _request_json(TOKEN_URL, data=data, headers={
        "Content-Type": "application/x-www-form-urlencoded",
    })
    token = payload.get("access_token")
    if not token:
        raise ValueError("Twitch did not return an access token.")
    return token


def fetch_username(access_token: str, client_id: str) -> str:
    """Return the signed-in user's Twitch login name."""
    payload = _request_json(USER_URL, headers={
        "Authorization": f"Bearer {access_token}",
        "Client-Id": client_id,
    })
    users = payload.get("data") or []
    if not users or not users[0].get("login"):
        raise ValueError("Twitch did not return a user profile.")
    return str(users[0]["login"])
