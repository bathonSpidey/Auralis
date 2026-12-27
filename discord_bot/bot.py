"""The Auralis Discord bot: slash commands and a daily song, for one person.

It runs inside the web process (one resident Python process on the Pi) and
shares its job queue, so a Discord request waits its turn behind a web one.
Commands are slash-only and the bot asks for no privileged intents, so it
cannot read ordinary messages. Everything is limited to one user in one server.
"""

import asyncio
import contextlib
import logging
import os
import time
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta
from datetime import time as clock_time
from typing import Literal, Optional, Tuple

import discord
from discord import app_commands

from agent.auralis import QUEUE_ONLY
from discord_bot import format as say
from web.jobs import DONE, FAILED, QueueFull

logger = logging.getLogger(__name__)

SOURCE = "discord"
DIGEST_SOURCE = "digest"
WEEKLY_SOURCE = "weekly"
WEEKDAYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")
# After a failed start (no network yet, or a clock not yet synced after a
# reboot: the Pi has no clock battery), wait this long, doubling to the cap.
RETRY_FIRST_SECONDS = 15
RETRY_MAX_SECONDS = 600
POLL_SECONDS = 3
# A slash command can edit its reply for 15 minutes; stop a little before.
MAX_WAIT_SECONDS = 14 * 60


@dataclass
class Settings:
    token: str
    guild_id: int
    user_id: int
    channel_id: Optional[int] = None
    digest_time: Optional[clock_time] = None
    weekly: Optional[Tuple[int, clock_time]] = None  # (weekday, time)

    @classmethod
    def from_env(cls) -> Optional["Settings"]:
        """None unless the bot is fully configured: it fails closed, never
        starting without knowing whose commands to obey."""
        token, guild, user = (
            os.getenv("DISCORD_BOT_TOKEN"),
            os.getenv("DISCORD_GUILD_ID"),
            os.getenv("DISCORD_USER_ID"),
        )
        if not (token and guild and user):
            return None
        channel = os.getenv("DISCORD_CHANNEL_ID")
        return cls(
            token=token,
            guild_id=int(guild),
            user_id=int(user),
            channel_id=int(channel) if channel else None,
            digest_time=parse_time(os.getenv("AURALIS_DIGEST_TIME", "08:30")),
            weekly=parse_weekly(os.getenv("AURALIS_WEEKLY_TIME", "sun 10:00")),
        )


def parse_time(text: str) -> Optional[clock_time]:
    """'08:30' -> 08:30; empty or 'off' turns the daily song off."""
    text = (text or "").strip().lower()
    if text in ("", "off", "no", "false"):
        return None
    hour, minute = text.split(":")
    return clock_time(int(hour), int(minute))


def parse_weekly(text: str) -> Optional[Tuple[int, clock_time]]:
    """'sun 10:00' -> (6, 10:00); empty or 'off' turns the weekly playlist off."""
    text = (text or "").strip().lower()
    if text in ("", "off", "no", "false"):
        return None
    day, at = text.split()
    return WEEKDAYS.index(day[:3]), parse_time(at)


def seconds_until_weekly(
    weekday: int, at: clock_time, now: Optional[datetime] = None
) -> float:
    """Seconds to the next `weekday` (Monday = 0) at `at`, local clock."""
    now = now or datetime.now()
    target = datetime.combine(now.date(), at) + timedelta(
        days=(weekday - now.weekday()) % 7
    )
    if target <= now:
        target += timedelta(days=7)
    return (target - now).total_seconds()


def seconds_until(at: clock_time, now: Optional[datetime] = None) -> float:
    """Seconds to the next occurrence of `at` on the machine's local clock."""
    now = now or datetime.now()
    target = datetime.combine(now.date(), at)
    if target <= now:
        target += timedelta(days=1)
    return (target - now).total_seconds()


class RateButton(
    discord.ui.DynamicItem[discord.ui.Button],
    template=r"auralis:rate:(?P<id>\d+):(?P<rating>like|dislike)",
):
    """A like/dislike under a suggestion. The id is in the button itself, so
    it keeps working after a restart."""

    def __init__(self, suggestion_id: int, rating: str):
        like = rating == "like"
        super().__init__(
            discord.ui.Button(
                label="Like" if like else "Less like this",
                emoji="👍" if like else "👎",
                style=discord.ButtonStyle.success
                if like
                else discord.ButtonStyle.secondary,
                custom_id=f"auralis:rate:{suggestion_id}:{rating}",
            )
        )
        self.suggestion_id, self.rating = suggestion_id, rating

    @classmethod
    async def from_custom_id(cls, interaction, item, match):
        return cls(int(match["id"]), match["rating"])

    async def callback(self, interaction: discord.Interaction):
        bot = interaction.client
        if not bot.allowed(interaction):
            await bot.refuse(interaction)
            return
        uris = bot.store.track_uris(self.suggestion_id)
        for uri in uris[:1]:  # a song has exactly one track
            bot.store.rate_track(self.suggestion_id, uri, self.rating)
        said = (
            "Liked. I'll lean toward songs like this."
            if self.rating == "like"
            else "Noted. I'll steer away from songs like this, not forever."
        )
        await interaction.response.send_message(said, ephemeral=True)


class QueueButton(
    discord.ui.DynamicItem[discord.ui.Button],
    template=r"auralis:queue:(?P<id>\d+)",
):
    """Queue a song that could not be queued when it was made (Spotify was
    closed). Like the rating buttons, it survives restarts."""

    def __init__(self, suggestion_id: int):
        super().__init__(
            discord.ui.Button(
                label="Queue it",
                emoji="➕",
                style=discord.ButtonStyle.primary,
                custom_id=f"auralis:queue:{suggestion_id}",
            )
        )
        self.suggestion_id = suggestion_id

    @classmethod
    async def from_custom_id(cls, interaction, item, match):
        return cls(int(match["id"]))

    async def callback(self, interaction: discord.Interaction):
        bot = interaction.client
        if not bot.allowed(interaction):
            await bot.refuse(interaction)
            return
        uris = bot.store.track_uris(self.suggestion_id)
        outcome = (
            await asyncio.to_thread(bot.auralis.enqueue, uris[0])
            if uris and bot.auralis
            else "none"
        )
        await interaction.response.send_message(
            say.QUEUE_REPLY[outcome], ephemeral=True
        )


class MoreButton(discord.ui.DynamicItem[discord.ui.Button], template=r"auralis:more"):
    """Another song, picked the same way as `/song`."""

    def __init__(self):
        super().__init__(
            discord.ui.Button(
                label="Another one",
                emoji="🎲",
                style=discord.ButtonStyle.secondary,
                custom_id="auralis:more",
            )
        )

    @classmethod
    async def from_custom_id(cls, interaction, item, match):
        return cls()

    async def callback(self, interaction: discord.Interaction):
        await interaction.client.handle_song(interaction, False)


def song_view(suggestion_id: int, queued: bool) -> discord.ui.View:
    view = discord.ui.View(timeout=None)
    view.add_item(RateButton(suggestion_id, "like"))
    view.add_item(RateButton(suggestion_id, "dislike"))
    if not queued:
        view.add_item(QueueButton(suggestion_id))
    view.add_item(MoreButton())
    return view


class AuralisBot(discord.Client):
    def __init__(self, settings: Settings, queue, store, auralis=None, dj=None):
        super().__init__(intents=discord.Intents.default())
        self.settings = settings
        self.queue = queue
        self.store = store
        self.auralis = auralis  # to queue a song from a button
        self.dj = dj  # set after construction: the DJ announces through this bot
        self.tree = app_commands.CommandTree(self)
        self._digest: Optional[asyncio.Task] = None
        self._weekly: Optional[asyncio.Task] = None
        self._register()

    # ── lifecycle ───────────────────────────────────────────────────────
    async def setup_hook(self):
        self.add_dynamic_items(RateButton, QueueButton, MoreButton)
        guild = discord.Object(id=self.settings.guild_id)
        self.tree.copy_global_to(guild=guild)
        await self.tree.sync(guild=guild)
        if self.settings.digest_time and self.settings.channel_id:
            self._digest = asyncio.create_task(self._digest_loop())
        if self.settings.weekly and self.settings.channel_id:
            self._weekly = asyncio.create_task(self._weekly_loop())

    async def close(self):
        for task in (self._digest, self._weekly):
            if task:
                task.cancel()
        await super().close()

    async def on_ready(self):
        logger.info("Discord bot ready as %s", self.user)

    # ── access ──────────────────────────────────────────────────────────
    def allowed(self, interaction: discord.Interaction) -> bool:
        return (
            interaction.user.id == self.settings.user_id
            and interaction.guild_id == self.settings.guild_id
        )

    async def refuse(self, interaction: discord.Interaction):
        logger.warning("Refused Discord interaction from user %s", interaction.user.id)
        await interaction.response.send_message(
            "Auralis only answers its owner.", ephemeral=True
        )

    # ── commands ────────────────────────────────────────────────────────
    def _register(self):
        @self.tree.command(name="song", description="One new song for right now")
        @app_commands.describe(web="Look on the web too (slower)")
        async def song(interaction: discord.Interaction, web: bool = False):
            await self.handle_song(interaction, web)

        @self.tree.command(name="playlist", description="Build a playlist")
        @app_commands.describe(
            prompt="The mood, activity or moment",
            depth="How much to research",
        )
        async def playlist(
            interaction: discord.Interaction,
            prompt: app_commands.Range[str, 3, 600],
            depth: Literal["quick", "auto", "deep"] = "auto",
        ):
            await self.handle_playlist(interaction, prompt, depth)

        @self.tree.command(name="dj", description="Queue a fresh song while I listen")
        @app_commands.describe(
            action="Turn it on or off, or see how it is doing",
            minutes="How often to add a song while music is playing",
        )
        async def dj(
            interaction: discord.Interaction,
            action: Literal["on", "off", "status"] = "status",
            minutes: Optional[app_commands.Range[int, 10, 180]] = None,
        ):
            await self.handle_dj(interaction, action, minutes)

        @self.tree.command(
            name="weekly", description="Refresh Discover Weekly by Auralis now"
        )
        async def weekly(interaction: discord.Interaction):
            await self._run(interaction, "Refreshing your weekly playlist", "weekly")

        @self.tree.command(name="history", description="What Auralis made recently")
        async def history(
            interaction: discord.Interaction,
            count: app_commands.Range[int, 1, 10] = 5,
        ):
            await self.handle_history(interaction, count)

    async def handle_song(self, interaction, web: bool):
        await self._run(
            interaction,
            "Finding your song",
            "song",
            depth="auto" if web else "quick",
        )

    async def handle_playlist(self, interaction, prompt: str, depth: str):
        await self._run(
            interaction,
            f"Building a playlist for “{prompt[:120]}”",
            "playlist",
            prompt=prompt,
            depth=depth,
        )

    async def handle_dj(self, interaction, action: str, minutes: Optional[int]):
        if not self.allowed(interaction):
            return await self.refuse(interaction)
        if self.dj is None:
            return await interaction.response.send_message(
                "DJ mode isn't available here.", ephemeral=True
            )
        enabled = {"on": True, "off": False}.get(action)
        try:
            status = self.dj.configure(enabled=enabled, minutes=minutes)
        except ValueError as e:
            return await interaction.response.send_message(str(e), ephemeral=True)
        await interaction.response.send_message(embed=say.dj_embed(status))

    async def handle_history(self, interaction, count: int):
        if not self.allowed(interaction):
            return await self.refuse(interaction)
        items = self.store.history(limit=count)
        await interaction.response.send_message(embed=say.history_embed(items))

    async def _run(self, interaction, what: str, kind: str, **fields):
        if not self.allowed(interaction):
            return await self.refuse(interaction)
        await interaction.response.defer(thinking=True)
        try:
            job = self.queue.submit(kind, source=SOURCE, **fields)
        except QueueFull as e:
            await interaction.edit_original_response(embed=say.failure_embed(str(e)))
            return

        async def show(snapshot):
            await interaction.edit_original_response(
                content=say.working(snapshot, what)
            )

        snapshot = await self._wait(job.id, show)
        await interaction.edit_original_response(**self._result(kind, snapshot))

    # ── results ─────────────────────────────────────────────────────────
    @staticmethod
    def _result(kind: str, snapshot: dict) -> dict:
        """Keyword arguments for sending or editing the finished message.

        `content` is a bare Spotify link under the embed: Discord turns it into
        a Spotify card with a short preview, which an embed's own link does not."""
        if snapshot["status"] != DONE:
            message = snapshot.get("error") or "The run took too long; try again."
            return {"content": None, "embed": say.failure_embed(message), "view": None}
        outcome = snapshot["result"]["outcome"]
        if kind == "song":
            view = (
                song_view(outcome["id"], outcome["playback"] != "none")
                if outcome.get("id")
                else None
            )
            return {
                "content": say.track_url(outcome["track"]["uri"]),
                "embed": say.song_embed(outcome),
                "view": view,
            }
        return {
            "content": outcome.get("playlist_url"),
            "embed": say.playlist_embed(outcome),
            "view": None,
        }

    async def _wait(self, job_id: str, on_change) -> dict:
        """Poll the job until it ends, reporting each change of stage."""
        deadline = time.monotonic() + MAX_WAIT_SECONDS
        shown = None
        while time.monotonic() < deadline:
            snapshot = self.queue.snapshot(job_id)
            if snapshot is None:  # dropped from the queue
                return {"status": FAILED, "error": "The run was cancelled."}
            if snapshot["status"] in (DONE, FAILED):
                return snapshot
            current = snapshot["stage"] or snapshot["status"]
            if current != shown:
                shown = current
                await on_change(snapshot)
            await asyncio.sleep(POLL_SECONDS)
        return {"status": FAILED, "error": None}

    # ── the daily song ──────────────────────────────────────────────────
    async def _digest_loop(self):
        while True:
            await asyncio.sleep(seconds_until(self.settings.digest_time))
            try:
                await self.post_digest()
            except Exception:  # one bad day must not stop the loop
                logger.exception("Daily song failed")

    # ── the weekly playlist ─────────────────────────────────────────────
    async def _weekly_loop(self):
        weekday, at = self.settings.weekly
        while True:
            await asyncio.sleep(seconds_until_weekly(weekday, at))
            try:
                await self.post_weekly()
            except Exception:  # one bad week must not stop the loop
                logger.exception("Weekly playlist failed")

    async def post_weekly(self):
        channel = await self._channel()
        try:
            job = self.queue.submit("weekly", source=WEEKLY_SOURCE, depth="deep")
        except QueueFull as e:
            await channel.send(embed=say.failure_embed(f"Weekly playlist: {e}"))
            return

        async def ignore(snapshot):
            return None

        snapshot = await self._wait(job.id, ignore)
        result = self._result("playlist", snapshot)
        if snapshot["status"] == DONE:
            result["content"] = "\n".join(
                part
                for part in ("**Your weekly playlist is fresh**", result["content"])
                if part
            )
        await channel.send(**_without_none(result))

    async def post_digest(self):
        channel = await self._channel()
        try:
            job = self.queue.submit(
                "song", source=DIGEST_SOURCE, depth="quick", device_id=QUEUE_ONLY
            )
        except QueueFull as e:
            await channel.send(embed=say.failure_embed(f"Today's song: {e}"))
            return

        async def ignore(snapshot):
            return None

        snapshot = await self._wait(job.id, ignore)
        await self.announce(snapshot, "Today's song")

    async def announce(self, snapshot: dict, heading: str):
        """Post a finished song to the channel, under a bold heading."""
        channel = await self._channel()
        result = self._result("song", snapshot)
        if snapshot["status"] == DONE:
            result["content"] = "\n".join(
                part for part in (f"**{heading}**", result["content"]) if part
            )
        await channel.send(**_without_none(result))

    async def announce_dj(self, snapshot: dict):
        """The DJ queued a song (or tried to): tell the channel."""
        queued = (
            snapshot["status"] == DONE
            and snapshot["result"]["outcome"]["playback"] == "queued"
        )
        await self.announce(
            snapshot, "Added to your queue" if queued else "DJ pick (not queued)"
        )

    async def _channel(self):
        await self.wait_until_ready()
        channel_id = self.settings.channel_id
        return self.get_channel(channel_id) or await self.fetch_channel(channel_id)


def _without_none(kwargs: dict) -> dict:
    return {k: v for k, v in kwargs.items() if v is not None}


async def serve(bot: AuralisBot, sleep=asyncio.sleep) -> None:
    """Run the bot until it is closed; it never takes the web page down.

    A bad token stops it for good. Anything else (no network yet, or after a
    reboot a clock so far behind that Discord's certificate looks not yet
    valid) is retried with a growing wait, so the bot comes back by itself."""
    delay = RETRY_FIRST_SECONDS
    while True:
        try:
            await bot.start(bot.settings.token)
            return  # closed on purpose
        except discord.LoginFailure:
            logger.error("Discord login failed: check DISCORD_BOT_TOKEN")
            return
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("The Discord bot stopped; retrying in %ss", delay)
        with contextlib.suppress(Exception):
            await bot.close()
        bot.clear()  # discord.py: a closed client may start again after this
        await sleep(delay)
        delay = min(delay * 2, RETRY_MAX_SECONDS)


def lifespan_for(bot: Optional[AuralisBot] = None, dj=None):
    """A FastAPI lifespan that runs the bot and the DJ beside the web server."""

    @asynccontextmanager
    async def lifespan(app):
        tasks = []
        if bot:
            tasks.append(asyncio.create_task(serve(bot)))
        if dj:
            tasks.append(asyncio.create_task(dj.run()))
        try:
            yield
        finally:
            if bot:
                await bot.close()
            for task in tasks:
                task.cancel()
            for task in tasks:
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await task

    return lifespan
