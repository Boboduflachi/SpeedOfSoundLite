"""SpeedOfSound Discord bot — DM-first viewer commands.

Thin, stateless client: it forwards submissions to the SpeedOfSound site's
bot API (POST /api/bot/submit, GET /api/bot/status) and keeps nothing locally,
so it can run on any host (the same VPS as the site, a free bot host, etc.).

Configuration (environment variables — never commit real values):
  DISCORD_BOT_TOKEN           required: token from the Discord developer portal
  SPEEDOFSOUND_API_URL        base URL of the site, e.g. https://sounds.example.com
                              (default http://127.0.0.1:8080 for same-host setups)
  SPEEDOFSOUND_API_TOKEN      must match `discord_api_token` in admin Settings
  DISCORD_ADMIN_API_TOKEN     optional: enables /approve and /reject in the bot;
                              must match `discord_admin_api_token` in Settings
  DISCORD_ADMIN_USER_IDS      optional: comma-separated Discord user IDs allowed
                              to use admin commands (site re-checks its own list)
  DISCORD_MAX_UPLOAD_MB       optional: local attachment cap (default 5)

Run:  pip install -r bot/requirements-discord.txt && python bot/discord_bot.py
One bot token = one running instance. Do not start two copies at once.
"""
from __future__ import annotations

import json
import os
import sys
from typing import Literal, Optional

import aiohttp
import discord
from discord import app_commands

API_URL = os.environ.get("SPEEDOFSOUND_API_URL", "http://127.0.0.1:8080").rstrip("/")
API_TOKEN = os.environ.get("SPEEDOFSOUND_API_TOKEN", "")
ADMIN_TOKEN = os.environ.get("DISCORD_ADMIN_API_TOKEN", "")
ADMIN_USER_IDS = {
    x.strip() for x in os.environ.get("DISCORD_ADMIN_USER_IDS", "").split(",") if x.strip()
}


def _max_bytes() -> int:
    try:
        return int(float(os.environ.get("DISCORD_MAX_UPLOAD_MB", "5")) * 1024 * 1024)
    except ValueError:
        return 5 * 1024 * 1024


intents = discord.Intents.none()
intents.guilds = True
intents.dm_messages = True

client = discord.Client(intents=intents)
tree = app_commands.CommandTree(client)

Visibility = Literal["public", "private"]


async def _api(method: str, path: str, token: str, **kwargs):
    """Call the site API. Returns (status_code, parsed_json_dict)."""
    timeout = aiohttp.ClientTimeout(total=180)
    headers = {"X-SpeedOfSound-API-Token": token}
    async with aiohttp.ClientSession(timeout=timeout) as session:
        async with session.request(method, f"{API_URL}{path}", headers=headers, **kwargs) as resp:
            text = await resp.text()
            try:
                payload = json.loads(text) if text else {}
            except json.JSONDecodeError:
                payload = {"error": text[:300] or f"Site returned HTTP {resp.status}"}
            return resp.status, payload


def _error_text(payload: dict, fallback: str) -> str:
    return str(payload.get("error") or fallback)


def _format_submission(s: dict) -> str:
    name = s.get("name") or "?"
    status = s.get("status") or "?"
    lines = [f"**{name}** — {status}"]
    if status == "approved" and s.get("trigger"):
        lines.append(f"Trigger: `{s['trigger']}`")
    if status == "rejected" and s.get("review_note"):
        lines.append(f"Reason: {s['review_note']}")
    if s.get("error"):
        lines.append(f"Problem: {s['error']}")
    return "\n".join(lines)


@tree.command(name="submit", description="Submit a sound for the stream (reviewed before it goes live)")
@app_commands.describe(
    sound_name="Suggested name — the admin assigns the final trigger word",
    twitch_username="Your Twitch username",
    file="Audio file (max 5 MB, up to 10 seconds is plenty)",
    visibility="public = anyone can trigger with !name · private = only you with #name",
    description="Describe the sound, and/or type out what is being said",
    citb="Tick if this is a 'clip-it' style moment the streamer toggles (only if enabled on the site)",
)
async def submit_command(
    interaction: discord.Interaction,
    sound_name: str,
    twitch_username: str,
    file: discord.Attachment,
    visibility: Visibility = "public",
    description: str = "",
    citb: bool = False,
):
    await interaction.response.defer(ephemeral=True, thinking=True)
    if file.size > _max_bytes():
        await interaction.followup.send(
            f"That file is {file.size / 1024 / 1024:.1f} MB — the limit here is "
            f"{_max_bytes() / 1024 / 1024:.0f} MB. A 10-second clip fits easily; please compress it."
        )
        return
    data = await file.read()
    form = aiohttp.FormData()
    form.add_field("name", sound_name)
    form.add_field("twitch_username", twitch_username)
    form.add_field("description", description or "")
    form.add_field("visibility", visibility)
    form.add_field("discord_id", str(interaction.user.id))
    if citb:
        form.add_field("citb", "true")
    form.add_field(
        "file", data,
        filename=file.filename or "sound.mp3",
        content_type=file.content_type or "application/octet-stream",
    )
    try:
        status, payload = await _api("POST", "/api/bot/submit", API_TOKEN, data=form)
    except (aiohttp.ClientError, TimeoutError) as exc:
        await interaction.followup.send(
            "I couldn't reach the submission service just now — please try again later, "
            "or use the website."
        )
        print(f"[bot] submit API call failed: {exc}", file=sys.stderr)
        return
    if status >= 400:
        await interaction.followup.send(_error_text(payload, "Submission failed."))
        return
    if payload.get("status") == "error":
        await interaction.followup.send(
            f"`{payload.get('name')}` didn't pass processing:\n{payload.get('error') or 'unknown error'}"
        )
        return
    if payload.get("status") == "processing":
        await interaction.followup.send(
            "Received ✓ — it's being processed right now.\n"
            f"Suggested name: **{payload.get('name')}** (the admin assigns the final trigger word on approval).\n"
            "Use `/status` any time to check on it — it moves to the review queue as soon as processing finishes."
        )
        return
    await interaction.followup.send(
        "Received ✓ — it's in the review queue.\n"
        f"Suggested name: **{payload.get('name')}** (the admin assigns the final trigger word on approval).\n"
        "Use `/status` any time to check on it."
    )


@tree.command(name="status", description="Check the status of your submission(s)")
@app_commands.describe(name="Optional: only show sounds matching this name")
async def status_command(interaction: discord.Interaction, name: str = ""):
    await interaction.response.defer(ephemeral=True, thinking=True)
    params = {"discord_id": str(interaction.user.id)}
    if name:
        params["name"] = name
    try:
        status, payload = await _api("GET", "/api/bot/status", API_TOKEN, params=params)
    except (aiohttp.ClientError, TimeoutError):
        await interaction.followup.send("I couldn't reach the submission service just now — please try again later.")
        return
    if status >= 400:
        await interaction.followup.send(_error_text(payload, "Status check failed."))
        return
    rows = payload.get("submissions") or []
    if not rows:
        await interaction.followup.send("You have no submissions yet — use `/submit` to send one in.")
        return
    await interaction.followup.send("\n\n".join(_format_submission(s) for s in rows))


@tree.command(name="help", description="What this bot does")
async def help_command(interaction: discord.Interaction):
    await interaction.response.send_message(
        "I'm the SpeedOfSound assistant. In DMs like this one I can:\n"
        "• `/submit` — send a sound for review (you suggest the name; the admin assigns the final trigger word)\n"
        "• `/status` — check your submissions: processing, pending, approved (with its `!`/`#` trigger), or rejected with the reason\n\n"
        "Submissions only open during announced windows, a few times a year — when closed, I'll tell you. "
        "Status checks work any time. Approved doesn't mean live instantly: the admin still places "
        "approved sounds into the stream setup manually.",
        ephemeral=True,
    )


async def _admin_review(interaction: discord.Interaction, action: str, payload: dict):
    if str(interaction.user.id) not in ADMIN_USER_IDS:
        await interaction.response.send_message("You're not on the approved admin list for this bot.", ephemeral=True)
        return
    if not ADMIN_TOKEN:
        await interaction.response.send_message(
            "Admin commands aren't configured on this bot (no admin token set). "
            "Everything admin is already in the web dashboard.",
            ephemeral=True,
        )
        return
    await interaction.response.defer(ephemeral=True, thinking=True)
    payload["action"] = action
    payload["discord_admin_id"] = str(interaction.user.id)
    try:
        status, resp = await _api("POST", "/api/bot/admin/review", ADMIN_TOKEN, json=payload)
    except (aiohttp.ClientError, TimeoutError):
        await interaction.followup.send("Couldn't reach the site to record that review.")
        return
    if status >= 400:
        await interaction.followup.send(_error_text(resp, "Review failed."))
        return
    await interaction.followup.send(f"Done:\n{_format_submission(resp)}")


@tree.command(name="approve", description="[Admins] Approve a pending submission by ID")
@app_commands.describe(
    submission_id="Submission ID (shown on the web dashboard)",
    trigger_word="Optional final trigger word (without ! or #)",
    visibility="Optional: public (!) or private (#, submitter only)",
    gain_db="Optional loudness fine-tune in dB (-12 to +12)",
)
async def approve_command(
    interaction: discord.Interaction,
    submission_id: int,
    trigger_word: str = "",
    visibility: Optional[Visibility] = None,
    gain_db: float = 0.0,
):
    await _admin_review(interaction, "approve", {
        "submission_id": submission_id,
        "command": trigger_word or None,
        "visibility": visibility,
        "gain_db": gain_db,
    })


@tree.command(name="reject", description="[Admins] Reject a pending submission with a reason")
@app_commands.describe(
    submission_id="Submission ID (shown on the web dashboard)",
    reason="Shown to the submitter (in /status and as a popup on the website)",
)
async def reject_command(interaction: discord.Interaction, submission_id: int, reason: str):
    await _admin_review(interaction, "reject", {
        "submission_id": submission_id,
        "note": reason,
    })


@client.event
async def on_ready():
    print(f"[bot] Logged in as {client.user} — API at {API_URL}")
    try:
        await tree.sync()
    except Exception as exc:  # noqa: BLE001
        print(f"[bot] Command sync failed (will retry next restart): {exc}", file=sys.stderr)


def main():
    token = os.environ.get("DISCORD_BOT_TOKEN", "")
    if not token:
        print(
            "DISCORD_BOT_TOKEN is not set. Create the bot at "
            "https://discord.com/developers/applications and set the token "
            "in the environment (never commit it).",
            file=sys.stderr,
        )
        sys.exit(2)
    if not API_TOKEN:
        print(
            "Warning: SPEEDOFSOUND_API_TOKEN is empty — submissions will be rejected "
            "until it matches discord_api_token in the site's admin Settings.",
            file=sys.stderr,
        )
    client.run(token)


if __name__ == "__main__":
    main()
