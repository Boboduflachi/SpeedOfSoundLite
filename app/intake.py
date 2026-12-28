"""URL intake: download a sound pasted as a link (e.g. from sndup.net).

Deliberately defensive, because a submitted URL is attacker-controlled
input pointed at our server:

- HTTPS only, no URL credentials.
- Host must match the admin allowlist (`intake_url_hosts`); an entry is an
  exact host or a suffix starting with "." (e.g. ".sndup.net" matches any
  subdomain; "sndup.net" matches only that host).
- Every hop (including each redirect) is re-validated, and the hostname is
  resolved and checked against private/loopback/link-local/reserved ranges
  so a public name cannot smuggle us onto the local network (SSRF guard).
  Note: like most simple guards this resolves-then-connects, so a hostile
  DNS server could rebind between check and connect; the allowlist is the
  primary control and downloads run with tight timeouts/size caps.
- The body is streamed with a hard size cap equal to the upload limit.
"""
from __future__ import annotations

import ipaddress
import os
import socket
import urllib.error
import urllib.parse
import urllib.request
from typing import Optional, Tuple

_MAX_REDIRECTS = 5
_USER_AGENT = "SpeedOfSound-URL-Intake/1.0"

_CONTENT_TYPE_EXT = {
    "audio/mpeg": ".mp3",
    "audio/mp3": ".mp3",
    "audio/wav": ".wav",
    "audio/x-wav": ".wav",
    "audio/mp4": ".m4a",
    "audio/x-m4a": ".m4a",
    "audio/ogg": ".ogg",
    "audio/opus": ".opus",
    "audio/webm": ".webm",
    "audio/flac": ".flac",
    "audio/x-flac": ".flac",
    "audio/aac": ".aac",
    "audio/aiff": ".aiff",
    "application/octet-stream": ".mp3",
}


class IntakeError(ValueError):
    """Raised for any rejected/failed URL intake."""


def _allowed_hosts(settings: dict) -> list[str]:
    raw = settings.get("intake_url_hosts") or ""
    hosts = []
    for part in str(raw).replace(";", ",").split(","):
        part = part.strip().lower()
        if not part:
            continue
        part = part.split("://")[-1].split("/")[0].split(":")[0].strip()
        if part:
            hosts.append(part)
    return hosts


def _host_allowed(host: str, allowed: list[str]) -> bool:
    host = host.strip().lower().rstrip(".")
    for entry in allowed:
        if entry.startswith("."):
            if host.endswith(entry) and len(host) > len(entry):
                return True
        elif host == entry:
            return True
    return False


def _is_blocked_ip(ip: str) -> bool:
    try:
        addr = ipaddress.ip_address(ip)
    except ValueError:
        return True
    return (
        addr.is_private
        or addr.is_loopback
        or addr.is_link_local
        or addr.is_multicast
        or addr.is_reserved
        or addr.is_unspecified
    )


def _resolve(host: str, resolver=None) -> list[str]:
    fn = resolver or socket.getaddrinfo
    infos = fn(host, 443, proto=socket.IPPROTO_TCP)
    ips = []
    for info in infos:
        sockaddr = info[4]
        if sockaddr and sockaddr[0] not in ips:
            ips.append(sockaddr[0])
    return ips


def validate_url(url: str, settings: dict, resolver=None) -> Tuple[bool, str]:
    """Validate one URL hop. Returns (ok, human-readable error)."""
    url = (url or "").strip()
    if not url:
        return False, "No URL was provided."
    try:
        parsed = urllib.parse.urlparse(url)
    except ValueError:
        return False, "That URL could not be read."
    if parsed.scheme.lower() != "https":
        return False, "Only https:// links can be used."
    host = (parsed.hostname or "").strip().lower()
    if not host:
        return False, "That URL has no host name."
    if parsed.username or parsed.password:
        return False, "Links with embedded credentials are not accepted."
    allowed = _allowed_hosts(settings)
    if not allowed:
        return False, "URL intake is enabled but no allowed hosts are configured."
    if not _host_allowed(host, allowed):
        return False, f"Links from {host} are not on the allowed list."
    # Literal IPs: check directly. Names: resolve and check every answer.
    try:
        literal = ipaddress.ip_address(host)
        ips = [str(literal)]
    except ValueError:
        try:
            ips = _resolve(host, resolver=resolver)
        except (socket.gaierror, OSError):
            return False, f"The host {host} could not be resolved."
    if not ips:
        return False, f"The host {host} could not be resolved."
    for ip in ips:
        if _is_blocked_ip(ip):
            return False, "That link points at a non-public network address and was refused."
    return True, ""


def _filename_for(url: str, content_type: str = "") -> str:
    path = urllib.parse.urlparse(url).path or ""
    base = os.path.basename(urllib.parse.unquote(path)).strip()
    ext = ""
    if "." in base:
        candidate = "." + base.rsplit(".", 1)[-1].lower()
        if candidate[1:].isalnum() and 1 < len(candidate) <= 6:
            ext = candidate
    if not ext:
        ctype = (content_type or "").split(";")[0].strip().lower()
        ext = _CONTENT_TYPE_EXT.get(ctype, ".mp3")
    stem = base.rsplit(".", 1)[0] if "." in base else base
    stem = "".join(c if c.isalnum() or c in "-_" else "-" for c in stem).strip("-_") or "linked-sound"
    return f"{stem[:40]}{ext}"


def download_url(
    url: str,
    settings: dict,
    max_bytes: Optional[int] = None,
    opener=None,
    resolver=None,
    timeout: float = 15.0,
) -> Tuple[str, bytes]:
    """Download `url` defensively. Returns (filename, bytes).

    Raises IntakeError with a user-facing message on any refusal/failure.
    `opener`/`resolver` are injectable for testing.
    """
    if max_bytes is None:
        try:
            max_bytes = int(float(settings.get("max_upload_mb") or 5) * 1024 * 1024)
        except (TypeError, ValueError):
            max_bytes = 5 * 1024 * 1024
    open_fn = opener or urllib.request.urlopen
    current = (url or "").strip()
    for _hop in range(_MAX_REDIRECTS + 1):
        ok, err = validate_url(current, settings, resolver=resolver)
        if not ok:
            raise IntakeError(err)
        request = urllib.request.Request(
            current, headers={"User-Agent": _USER_AGENT, "Accept": "audio/*, application/octet-stream"}
        )
        try:
            resp = open_fn(request, timeout=timeout)
        except urllib.error.HTTPError as exc:
            raise IntakeError(f"Downloading that link failed (HTTP {exc.code}).") from exc
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            raise IntakeError(f"Downloading that link failed: {exc}") from exc
        try:
            status = getattr(resp, "status", 200) or 200
            headers = getattr(resp, "headers", None) or {}
            location = headers.get("Location") if hasattr(headers, "get") else None
            if _is_redirect(status) and location:
                current = urllib.parse.urljoin(current, location)
                continue
            if status >= 400:
                raise IntakeError(f"Downloading that link failed (HTTP {status}).")
            ctype = headers.get("Content-Type", "") if hasattr(headers, "get") else ""
            chunks: list[bytes] = []
            total = 0
            while True:
                chunk = resp.read(64 * 1024)
                if not chunk:
                    break
                total += len(chunk)
                if total > max_bytes:
                    raise IntakeError(
                        f"That file is larger than the {max_bytes / 1024 / 1024:g} MB limit."
                    )
                chunks.append(chunk)
            data = b"".join(chunks)
            if not data:
                raise IntakeError("That link returned an empty file.")
            return _filename_for(current, ctype), data
        finally:
            close = getattr(resp, "close", None)
            if callable(close):
                try:
                    close()
                except Exception:  # noqa: BLE001
                    pass
    raise IntakeError("That link redirected too many times.")


def _is_redirect(status: int) -> bool:
    return status in (301, 302, 303, 307, 308)
