#!/usr/bin/env python3
"""Optional Twitch bot module (the admin can enable this too).

Connects to Twitch chat over raw IRC (stdlib only, no extra dependencies)
and implements the two sound commands:

  !<name>  — play a public sound (anyone may use it)
  #<name>  — play a private sound (only the submitter may use it)

Sound data comes from the bot index the Soundtst site generates
(bot_index/sounds.json by default), so the bot stays in sync with the
admin's approvals automatically.

Configuration (environment variables):
  TWITCH_IRC_TOKEN    OAuth token, e.g. oauth:xxxxxxxxxxxxxxxxxxxx   (required)
  TWITCH_CHANNEL      Channel to join, e.g. mychannel                (required)
  SOUNDTST_INDEX_PATH Path to the sounds.json index
                       (default: bot_index/sounds.json)
  SOUNDTST_PLAYER     Command used to play a file
                       (default: ffplay -nodisp -autoexit)
  TWITCH_IRC_HOST     IRC host (default: irc.chat.twitch.tv)
  TWITCH_IRC_PORT     IRC port (default: 666)

Run:  python bot/twitch_bot.py
"""
from __future__ import annotations

import json
import os
import re
import shlex
import socket
import subprocess
import threading
import time

IRC_HOST = os.environ.get("TWITCH_IRC_HOST", "irc.chat.twitch.tv")
IRC_PORT = int(os.environ.get("TWITCH_IRC_PORT", "666"))
TOKEN = os.environ.get("TWITCH_IRC_TOKEN", "")
CHANNEL = os.environ.get("TWITCH_CHANNEL", "")
INDEX_PATH = os.environ.get("SOUNDTST_INDEX_PATH", "bot_index/sounds.json")
PLAYER_CMD = os.environ.get("SOUNDTST_PLAYER", "ffplay -nodisp -autoexit")

_play_lock = threading.Lock()


def load_sounds() -> dict:
    with open(INDEX_PATH, "r", encoding="utf-8") as fh:
        return json.load(fh)


def find_sound(name: str) -> dict | None:
    key = name.strip().lower().lstrip("!#")
    for sound in load_sounds().get("sounds", []):
        if sound["name"].lower() == key:
            return sound
    return None


def can_play(sound: dict, sender: str) -> tuple[bool, str]:
    """Return (allowed, reason_message)."""
    sender = (sender or "").strip().lower()
    if sound.get("public"):
        return True, ""
    owner = (sound.get("owner") or "").strip().lower()
    if sender == owner:
        return True, ""
    return False, f"That sound is private — only @{owner} can play it with #."


def play(sound: dict) -> str:
    """Play a sound, preferring a local file that exists on this machine
    and falling back to the file_url (the index may have been generated on
    a different host whose absolute paths mean nothing here). Returns ''
    on success, or a human-readable error."""
    local_path = sound.get("local_path") or ""
    file_url = sound.get("file_url") or ""
    if local_path and os.path.exists(local_path):
        target = local_path
    elif file_url:
        target = file_url
    elif local_path:
        return f"the file ({local_path}) does not exist on this machine and the index has no file_url to fall back to."
    else:
        return "The sound has no playable file on this machine."
    cmd = shlex.split(PLAYER_CMD) + [target]
    try:
        proc = subprocess.run(cmd, check=False, timeout=60,
                              stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except FileNotFoundError:
        return f"Player command not found: {PLAYER_CMD.split()[0]}"
    except subprocess.TimeoutExpired:
        return "Playback timed out."
    if proc.returncode != 0:
        return f"the player exited with code {proc.returncode}."
    return ""


def handle_message(sender: str, text: str) -> str | None:
    """Process one chat message; returns the reply text, or None to stay quiet."""
    if not text:
        return None
    if text.startswith("!") and not text.startswith("!!"):
        name = text[1:].strip()
        sound = find_sound(name)
        if sound is None:
            return f"No sound named '{name}'."
        allowed, reason = can_play(sound, sender)
        if not allowed:
            return reason
        err = play(sound)
        if err:
            return f"Could not play '{sound['name']}': {err}"
        return f"Playing '{sound['name']}'!"
    if text.startswith("#"):
        name = text[1:].strip()
        sound = find_sound(name)
        if sound is None:
            return f"No sound named '{name}'."
        if sound.get("public"):
            return f"'{sound['name']}' is public — use !{sound['name']}."
        allowed, reason = can_play(sound, sender)
        if not allowed:
            return reason
        err = play(sound)
        if err:
            return f"Could not play '{sound['name']}': {err}"
        return f"Playing '{sound['name']}'!"
    return None


# ---------------------------------------------------------------------------
# Minimal IRC client
# ---------------------------------------------------------------------------
_MSG_RE = re.compile(r"^:([^!@]+)!\w+@[\w.-]+ PRIVMSG #?\w+ :(.*)$")


def parse_line(raw: str) -> tuple[str, str] | None:
    """Return (sender, message) for a PRIVMSG, else None."""
    m = _MSG_RE.match(raw)
    if m:
        return m.group(1), m.group(2)
    return None


def _send(sock: socket.socket, msg: str) -> None:
    sock.sendall((msg + "\r\n").encode("utf-8"))


def _connect() -> socket.socket:
    sock = socket.create_connection((IRC_HOST, IRC_PORT), timeout=30)
    _send(sock, f"PASS {TOKEN}")
    _send(sock, f"NICK {CHANNEL.lstrip('#')}")
    _send(sock, "CAP REQ :twitch.tv/tags twitch.tv/commands")
    _send(sock, f"JOIN #{CHANNEL.lstrip('#')}")
    return sock


def run() -> None:
    if not TOKEN or not CHANNEL:
        raise SystemExit("Set TWITCH_IRC_TOKEN and TWITCH_CHANNEL before running the bot.")
    if not TOKEN.startswith("oauth:"):
        raise SystemExit("TWITCH_IRC_TOKEN must be an OAuth token starting with 'oauth:'.")
    print(f"[bot] Connecting to {IRC_HOST}:{IRC_PORT} as {CHANNEL} …")
    while True:
        try:
            sock = _connect()
            with sock:
                for line in sock:
                    line = line.decode("utf-8", errors="replace").strip()
                    if not line:
                        continue
                    if line.startswith("PING"):
                        _send(sock, "PONG " + line[5:])
                        continue
                    parsed = parse_line(line)
                    if parsed is None:
                        continue
                    sender, text = parsed
                    reply = handle_message(sender, text)
                    if reply:
                        _send(sock, f"PRIVMSG #{CHANNEL.lstrip('#')} :{reply}")
        except (OSError, socket.timeout) as exc:
            print(f"[bot] Connection lost: {exc}. Reconnecting in 5s…")
            time.sleep(5)
