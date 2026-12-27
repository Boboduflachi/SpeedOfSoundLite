"""Tests for the optional Twitch bot module."""
from __future__ import annotations

import json


def _write_index(tmp_path, sounds):
    path = tmp_path / "sounds.json"
    path.write_text(json.dumps({"generated_at": "now", "count": len(sounds), "sounds": sounds}))
    return str(path)


def test_parse_privmsg():
    from bot.twitch_bot import parse_line

    line = ":someuser!someuser@someuser.tmi.twitch.tv PRIVMSG #mychannel :!airhorn"
    sender, text = parse_line(line)
    assert sender == "someuser"
    assert text == "!airhorn"
    assert parse_line("PING :tmi.twitch.tv") is None
    assert parse_line(":tmi.twitch.tv 001 mychannel :Welcome") is None


def test_command_logic(tmp_path, monkeypatch):
    import bot.twitch_bot as bot

    sounds = [
        {"name": "airhorn", "owner": "fan", "public": True, "file_url": "/files/airhorn.mp3", "local_path": "/tmp/airhorn.mp3"},
        {"name": "secret", "owner": "fan", "public": False, "file_url": "/files/secret.mp3", "local_path": "/tmp/secret.mp3"},
    ]
    monkeypatch.setattr(bot, "INDEX_PATH", _write_index(tmp_path, sounds))
    monkeypatch.setattr(bot, "PLAYER_CMD", "echo")  # don't actually play audio

    # public: anyone can play
    assert bot.handle_message("random", "!airhorn").startswith("Playing")
    # private: only the owner
    assert bot.handle_message("fan", "#secret").startswith("Playing")
    reply = bot.handle_message("stranger", "#secret")
    assert "private" in reply and "fan" in reply
    # private via ! is refused, public via # is redirected
    assert "private" in bot.handle_message("stranger", "!secret")
    assert "public" in bot.handle_message("fan", "#airhorn")
    # unknown sound
    assert "No sound" in bot.handle_message("fan", "!nope")
    # unrelated messages are ignored
    assert bot.handle_message("fan", "hello chat") is None
