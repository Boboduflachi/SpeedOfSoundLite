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
  The connection is then *pinned* to the validated IP (with the original
  hostname for TLS SNI/certificate checks), so a hostile DNS server cannot
  rebind between the check and the connect. Redirects are followed
  manually, hop by hop, with the same validation+pinning — urllib's
  automatic redirect handling is disabled so no hop escapes the guard.
- The body is streamed with a hard size cap equal to the upload limit.
"""
from __future__ import annotations

import http.client
import ipaddress
import os
import socket
import ssl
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


def _validate_hop(url: str, settings: dict, resolver=None):
    """Validate one URL hop and resolve it. Returns (ok, error, ips, parsed).

    `ips` are the validated public addresses for the hop's host — the
    caller pins its connection to one of them (see download_url), closing
    the DNS-rebinding gap between check and connect.
    """
    url = (url or "").strip()
    if not url:
        return False, "No URL was provided.", [], None
    try:
        parsed = urllib.parse.urlparse(url)
    except ValueError:
        return False, "That URL could not be read.", [], None
    if parsed.scheme.lower() != "https":
        return False, "Only https:// links can be used.", [], parsed
    host = (parsed.hostname or "").strip().lower()
    if not host:
        return False, "That URL has no host name.", [], parsed
    if parsed.username or parsed.password:
        return False, "Links with embedded credentials are not accepted.", [], parsed
    allowed = _allowed_hosts(settings)
    if not allowed:
        return False, "URL intake is enabled but no allowed hosts are configured.", [], parsed
    if not _host_allowed(host, allowed):
        return False, f"Links from {host} are not on the allowed list.", [], parsed
    # Literal IPs: check directly. Names: resolve and check every answer.
    try:
        literal = ipaddress.ip_address(host)
        ips = [str(literal)]
    except ValueError:
        try:
            ips = _resolve(host, resolver=resolver)
        except (socket.gaierror, OSError):
            return False, f"The host {host} could not be resolved.", [], parsed
    if not ips:
        return False, f"The host {host} could not be resolved.", [], parsed
    for ip in ips:
        if _is_blocked_ip(ip):
            return False, "That link points at a non-public network address and was refused.", [], parsed
    return True, "", ips, parsed


def validate_url(url: str, settings: dict, resolver=None) -> Tuple[bool, str]:
    """Validate one URL hop. Returns (ok, human-readable error)."""
    ok, err, _ips, _parsed = _validate_hop(url, settings, resolver=resolver)
    return ok, err


def _idna_host(host: str) -> str:
    try:
        return host.encode("idna").decode("ascii")
    except (UnicodeError, ValueError):
        return host


def _connect_pinned(pinned_ip: str, port: int, timeout: float,
                    context: ssl.SSLContext, server_hostname: str,
                    source_address=None) -> socket.socket:
    """Open a TCP connection to the *validated* IP and wrap it in TLS with
    the original hostname for SNI + certificate verification."""
    addr = ipaddress.ip_address(pinned_ip)
    family = socket.AF_INET6 if addr.version == 6 else socket.AF_INET
    sock = socket.socket(family, socket.SOCK_STREAM)
    sock.settimeout(timeout)
    if source_address:
        sock.bind(source_address)
    sock.connect((pinned_ip, port))
    return context.wrap_socket(sock, server_hostname=server_hostname)


class _PinnedHTTPSConnection(http.client.HTTPSConnection):
    """HTTPS connection that dials the validated IP instead of re-resolving
    the hostname (which would reopen the DNS-rebinding window)."""

    def __init__(self, host, pinned_ip, server_hostname, **kwargs):
        super().__init__(host, **kwargs)
        self._pinned_ip = pinned_ip
        self._server_hostname = server_hostname

    def connect(self):
        context = self._context or ssl.create_default_context()
        self.sock = _connect_pinned(
            self._pinned_ip, self.port, self.timeout, context,
            self._server_hostname, source_address=self.source_address,
        )


class _PinnedHTTPSHandler(urllib.request.HTTPSHandler):
    def __init__(self, pinned_ip: str, server_hostname: str):
        super().__init__()
        self._pinned_ip = pinned_ip
        self._server_hostname = server_hostname

    def https_open(self, req):
        def factory(host, timeout=socket._GLOBAL_DEFAULT_TIMEOUT, **kwargs):
            return _PinnedHTTPSConnection(
                host, self._pinned_ip, self._server_hostname,
                timeout=timeout, **kwargs,
            )

        return self.do_open(factory, req)


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Refuse automatic redirect following: download_url follows redirects
    manually so every hop gets validated (and pinned) first."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _pinned_opener(pinned_ip: str, server_hostname: str):
    return urllib.request.build_opener(
        _PinnedHTTPSHandler(pinned_ip, server_hostname),
        _NoRedirectHandler(),
    )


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



def _upgrade_sndup(url: str) -> str:
    """sndup hands viewers http:// links; the same resource serves over
    https, so upgrade sndup-hosted http links instead of rejecting them.
    Only sndup.net (and subdomains — which only sndup can own) are
    upgraded; every other http link keeps the https-only rejection in
    _validate_hop. The upgraded URL still goes through full validation
    (host allowlist, credential check, DNS pinning) afterwards."""
    try:
        parsed = urllib.parse.urlparse((url or "").strip())
    except ValueError:
        return url
    if parsed.scheme.lower() != "http":
        return url
    host = (parsed.hostname or "").strip().lower()
    if host != "sndup.net" and not host.endswith(".sndup.net"):
        return url
    netloc = ""
    if parsed.username:
        netloc += urllib.parse.quote(parsed.username, safe="")
        if parsed.password:
            netloc += ":" + urllib.parse.quote(parsed.password, safe="")
        netloc += "@"
    netloc += host
    try:
        port = parsed.port
    except ValueError:
        port = None
    if port and port != 80:
        netloc += f":{port}"
    return urllib.parse.urlunparse(parsed._replace(scheme="https", netloc=netloc))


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
    `opener`/`resolver` are injectable for testing; without an injected
    opener the connection is pinned to the validated IP for each hop.
    """
    if max_bytes is None:
        try:
            max_bytes = int(float(settings.get("max_upload_mb") or 5) * 1024 * 1024)
        except (TypeError, ValueError):
            max_bytes = 5 * 1024 * 1024
    current = (url or "").strip()
    for _hop in range(_MAX_REDIRECTS + 1):
        current = _upgrade_sndup(current)
        ok, err, ips, parsed = _validate_hop(current, settings, resolver=resolver)
        if not ok:
            raise IntakeError(err)
        request = urllib.request.Request(
            current, headers={"User-Agent": _USER_AGENT, "Accept": "audio/*, application/octet-stream"}
        )
        try:
            if opener is not None:
                resp = opener(request, timeout=timeout)
            else:
                host = (parsed.hostname or "").strip().lower()
                pinned = ips[0]
                resp = _pinned_opener(pinned, _idna_host(host)).open(request, timeout=timeout)
        except urllib.error.HTTPError as exc:
            # With automatic redirect following disabled, a redirect hop
            # surfaces as HTTPError — follow it manually (next loop
            # iteration re-validates and re-pins).
            location = exc.headers.get("Location") if exc.headers else None
            if _is_redirect(exc.code) and location:
                current = urllib.parse.urljoin(current, location)
                continue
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
