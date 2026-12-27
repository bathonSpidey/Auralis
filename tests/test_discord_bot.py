import asyncio
from datetime import datetime
from datetime import time as clock_time
from types import SimpleNamespace

import pytest

from discord_bot import bot as bot_module
from discord_bot import format as say
from discord_bot.bot import (
    AuralisBot,
    Settings,
    parse_time,
    parse_weekly,
    seconds_until,
    seconds_until_weekly,
    serve,
)
from web.jobs import JobQueue

OWNER, GUILD, CHANNEL = 111, 222, 333

SONG = {
    "id": 7,
    "track": {
        "uri": "spotify:track:abc",
        "title": "Slow Burn",
        "artist": "Someone",
        "album": "Night Album",
        "year": "2021",
    },
    "reason": "Warm and unhurried.",
    "playback": "none",
    "dry_run": False,
}
PLAYLIST = {
    "id": 8,
    "name": "Slow Sunday Pour",
    "reason": "Gentle morning.",
    "research": "",
    "playlist_url": "https://open.spotify.com/playlist/xyz",
    "tracks": [
        {"uri": f"spotify:track:{n}", "title": f"Song {n}", "artist": f"Band {n}"}
        for n in range(1, 10)
    ],
    "playback": "playing",
    "dry_run": False,
}


class FakeInteraction:
    def __init__(self, user=OWNER, guild=GUILD, bot=None):
        self.user = SimpleNamespace(id=user)
        self.guild_id = guild
        self.client = bot
        self.sent, self.edits, self.deferred = [], [], False
        self.response = SimpleNamespace(
            defer=self._defer, send_message=self._send_message
        )

    async def _defer(self, **kwargs):
        self.deferred = True

    async def _send_message(self, content=None, **kwargs):
        self.sent.append({"content": content, **kwargs})

    async def edit_original_response(self, **kwargs):
        self.edits.append(kwargs)


class FakeStore:
    def __init__(self, history=()):
        self._history = list(history)
        self.rated = []

    def history(self, limit=50, offset=0):
        return self._history[:limit]

    def track_uris(self, suggestion_id):
        return ["spotify:track:abc"]

    def rate_track(self, suggestion_id, uri, rating):
        self.rated.append((suggestion_id, uri, rating))


def make_bot(runner, store=None, auralis=None, dj=None, **settings):
    queue = JobQueue(runner, autostart=False)
    config = Settings(token="t", guild_id=GUILD, user_id=OWNER, **settings)
    return AuralisBot(config, queue, store or FakeStore(), auralis, dj), queue


def drive(bot, queue, coro):
    """Run a command while a stand-in worker finishes the queued job."""

    async def main():
        task = asyncio.create_task(coro)
        for _ in range(50):
            await asyncio.sleep(0)
            if queue.run_pending():
                break
        await task

    asyncio.run(main())


@pytest.fixture(autouse=True)
def fast_polling(monkeypatch):
    monkeypatch.setattr(bot_module, "POLL_SECONDS", 0)


class TestSettings:
    def test_needs_token_guild_and_user(self, monkeypatch):
        for name in ("DISCORD_BOT_TOKEN", "DISCORD_GUILD_ID", "DISCORD_USER_ID"):
            monkeypatch.delenv(name, raising=False)
        assert Settings.from_env() is None
        monkeypatch.setenv("DISCORD_BOT_TOKEN", "t")
        monkeypatch.setenv("DISCORD_GUILD_ID", "1")
        assert Settings.from_env() is None  # still no user id: fail closed

    def test_reads_everything_when_configured(self, monkeypatch):
        monkeypatch.setenv("DISCORD_BOT_TOKEN", "t")
        monkeypatch.setenv("DISCORD_GUILD_ID", "1")
        monkeypatch.setenv("DISCORD_USER_ID", "2")
        monkeypatch.setenv("DISCORD_CHANNEL_ID", "3")
        monkeypatch.setenv("AURALIS_DIGEST_TIME", "07:45")
        s = Settings.from_env()
        assert (s.guild_id, s.user_id, s.channel_id) == (1, 2, 3)
        assert s.digest_time == clock_time(7, 45)

    def test_the_daily_song_can_be_turned_off(self):
        assert parse_time("off") is None and parse_time("") is None


class TestDigestTiming:
    def test_later_today(self):
        now = datetime(2026, 10, 19, 7, 0)
        assert seconds_until(clock_time(8, 30), now) == 90 * 60

    def test_already_passed_means_tomorrow(self):
        now = datetime(2026, 10, 19, 9, 0)
        assert seconds_until(clock_time(8, 30), now) == 23.5 * 3600


class TestAccess:
    def test_only_the_owner_in_the_server(self):
        bot, _ = make_bot(lambda job, progress: {})
        assert bot.allowed(FakeInteraction())
        assert not bot.allowed(FakeInteraction(user=999))
        assert not bot.allowed(FakeInteraction(guild=999))

    def test_a_stranger_cannot_start_a_run(self):
        bot, queue = make_bot(lambda job, progress: {})
        stranger = FakeInteraction(user=999)
        asyncio.run(bot.handle_song(stranger, False))
        assert queue.recent() == []
        assert "only answers its owner" in stranger.sent[0]["content"]

    def test_a_stranger_cannot_read_the_history(self):
        bot, _ = make_bot(lambda job, progress: {})
        stranger = FakeInteraction(user=999)
        asyncio.run(bot.handle_history(stranger, 5))
        assert "embed" not in stranger.sent[0]


class TestCommands:
    def test_song_runs_through_the_shared_queue_and_shows_the_result(self):
        seen = []

        def runner(job, progress):
            seen.append(job)
            progress("pick")
            return {"kind": "song", "outcome": SONG}

        bot, queue = make_bot(runner)
        interaction = FakeInteraction(bot=bot)
        drive(bot, queue, bot.handle_song(interaction, web=False))
        job = seen[0]
        assert (job.kind, job.source, job.depth) == ("song", "discord", "quick")
        assert job.device_id is None and job.preview is False
        final = interaction.edits[-1]
        assert final["embed"].title == "Slow Burn · Someone"
        assert final["view"] is not None  # like / dislike buttons

    def test_web_flag_deepens_the_song_search(self):
        seen = []

        def runner(job, progress):
            seen.append(job)
            return {"kind": "song", "outcome": SONG}

        bot, queue = make_bot(runner)
        drive(bot, queue, bot.handle_song(FakeInteraction(bot=bot), True))
        assert seen[0].depth == "auto" and seen[0].device_id is None

    def test_playlist_is_created_for_real_with_the_prompt_and_depth(self):
        seen = []

        def runner(job, progress):
            seen.append(job)
            return {"kind": "playlist", "outcome": PLAYLIST}

        bot, queue = make_bot(runner)
        interaction = FakeInteraction(bot=bot)
        drive(bot, queue, bot.handle_playlist(interaction, "rainy focus", "deep"))
        assert (seen[0].prompt, seen[0].depth) == ("rainy focus", "deep")
        assert seen[0].preview is False
        embed = interaction.edits[-1]["embed"]
        assert embed.title == "Slow Sunday Pour"
        assert "9. Song 9 · Band 9" in embed.fields[0].value

    def test_a_failed_run_says_why(self):
        def runner(job, progress):
            raise RuntimeError("Spotify said no")

        bot, queue = make_bot(runner)
        interaction = FakeInteraction(bot=bot)
        drive(bot, queue, bot.handle_song(interaction, False))
        assert interaction.edits[-1]["embed"].description == "Spotify said no"

    def test_progress_is_shown_while_working(self):
        def runner(job, progress):
            progress("scout")
            return {"kind": "song", "outcome": SONG}

        bot, queue = make_bot(runner)
        interaction = FakeInteraction(bot=bot)
        drive(bot, queue, bot.handle_song(interaction, False))
        assert interaction.deferred
        assert "Finding your song" in interaction.edits[0]["content"]

    def test_a_full_queue_is_reported_not_raised(self):
        bot, queue = make_bot(lambda job, progress: {})
        for _ in range(queue.max_queued):
            queue.submit("song")
        interaction = FakeInteraction(bot=bot)
        asyncio.run(bot.handle_song(interaction, False))
        assert "queue is full" in interaction.edits[-1]["embed"].description

    def test_history_lists_recent_suggestions(self):
        store = FakeStore(
            [
                {
                    "kind": "song",
                    "reason": "Because.",
                    "tracks": [{"title": "A", "artist": "B", "rating": "like"}],
                },
                {"kind": "playlist", "name": "Mix", "tracks": [{}, {}]},
            ]
        )
        bot, _ = make_bot(lambda job, progress: {}, store=store)
        interaction = FakeInteraction(bot=bot)
        asyncio.run(bot.handle_history(interaction, 5))
        fields = interaction.sent[0]["embed"].fields
        assert fields[0].name == "A · B" and fields[0].value.startswith("👍")
        assert fields[1].name == "Mix" and "2 songs" in fields[1].value


class TestRating:
    def test_a_button_press_rates_the_song_for_the_owner_only(self):
        bot, _ = make_bot(lambda job, progress: {})
        button = bot_module.RateButton(7, "dislike")
        owner = FakeInteraction(bot=bot)
        asyncio.run(button.callback(owner))
        assert bot.store.rated == [(7, "spotify:track:abc", "dislike")]
        assert "not forever" in owner.sent[0]["content"]

        stranger = FakeInteraction(user=999, bot=bot)
        asyncio.run(button.callback(stranger))
        assert len(bot.store.rated) == 1

    def test_the_button_id_survives_a_restart(self):
        button = bot_module.RateButton(42, "like")
        assert button.item.custom_id == "auralis:rate:42:like"
        match = bot_module.RateButton.__discord_ui_compiled_template__.fullmatch(
            "auralis:rate:42:like"
        )
        assert match["id"] == "42" and match["rating"] == "like"


class TestFormat:
    def test_spotify_uri_becomes_a_link(self):
        assert (
            say.track_url("spotify:track:abc") == "https://open.spotify.com/track/abc"
        )
        assert say.track_url("nonsense") is None

    def test_a_long_track_list_stays_inside_the_field_limit(self):
        tracks = [
            {"uri": "u", "title": f"A long song title number {n}", "artist": "X" * 30}
            for n in range(60)
        ]
        text = say._numbered(tracks)
        assert len(text) <= 1024 and "more" in text.splitlines()[-1]

    def test_playback_is_told_in_the_footer(self):
        assert say.song_embed(SONG).footer.text == "Not playing; find it in Spotify"


class TestPolish:
    def test_a_song_carries_a_bare_spotify_link_for_the_card(self):
        bot, queue = make_bot(lambda job, progress: {"kind": "song", "outcome": SONG})
        interaction = FakeInteraction(bot=bot)
        drive(bot, queue, bot.handle_song(interaction, False))
        assert interaction.edits[-1]["content"] == "https://open.spotify.com/track/abc"

    def test_a_playlist_carries_its_link_and_a_failure_clears_the_text(self):
        result = bot_module.AuralisBot._result
        done = {"status": "done", "result": {"outcome": PLAYLIST}}
        assert result("playlist", done)["content"] == PLAYLIST["playlist_url"]
        failed = {"status": "failed", "error": "no"}
        assert result("song", failed)["content"] is None

    def test_a_song_not_yet_queued_offers_to_queue_it(self):
        def labels(playback):
            view = bot_module.song_view(7, playback)
            return [child.item.label for child in view.children]

        assert labels(False) == ["Like", "Less like this", "Queue it", "Another one"]
        assert labels(True) == ["Like", "Less like this", "Another one"]

    def test_queue_button_queues_for_the_owner_only(self):
        queued = []

        class Auralis:
            def enqueue(self, uri):
                queued.append(uri)
                return "queued"

        bot, _ = make_bot(lambda job, progress: {}, auralis=Auralis())
        button = bot_module.QueueButton(7)
        owner = FakeInteraction(bot=bot)
        asyncio.run(button.callback(owner))
        assert queued == ["spotify:track:abc"]
        assert owner.sent[0]["content"] == "Added to your queue."
        asyncio.run(button.callback(FakeInteraction(user=999, bot=bot)))
        assert queued == ["spotify:track:abc"]

    def test_queue_button_explains_when_spotify_is_closed(self):
        class Auralis:
            def enqueue(self, uri):
                return "none"

        bot, _ = make_bot(lambda job, progress: {}, auralis=Auralis())
        owner = FakeInteraction(bot=bot)
        asyncio.run(bot_module.QueueButton(7).callback(owner))
        assert "isn't open" in owner.sent[0]["content"]

    def test_another_one_starts_a_new_song(self):
        seen = []

        def runner(job, progress):
            seen.append(job)
            return {"kind": "song", "outcome": SONG}

        bot, queue = make_bot(runner)
        interaction = FakeInteraction(bot=bot)
        drive(bot, queue, bot_module.MoreButton().callback(interaction))
        assert seen[0].kind == "song" and seen[0].source == "discord"

    def test_button_ids_survive_a_restart(self):
        template = bot_module.QueueButton.__discord_ui_compiled_template__
        assert template.fullmatch("auralis:queue:42")["id"] == "42"
        assert bot_module.MoreButton.__discord_ui_compiled_template__.fullmatch(
            "auralis:more"
        )


class FakeDj:
    def __init__(self):
        self.calls = []

    def configure(self, enabled=None, minutes=None):
        self.calls.append((enabled, minutes))
        if minutes == 1:
            raise ValueError("Choose between 10 and 180 minutes")
        return {
            "enabled": bool(enabled),
            "minutes": minutes or 30,
            "listening": True,
            "next_at": 2_000_000_000,
            "added_today": 2,
            "max_per_day": 12,
            "last": {
                "title": "A",
                "artist": "B",
                "at": 1_999_999_000,
                "playback": "queued",
            },
        }


class TestDjCommand:
    def test_turn_on_with_an_interval(self):
        dj = FakeDj()
        bot, _ = make_bot(lambda job, progress: {}, dj=dj)
        interaction = FakeInteraction(bot=bot)
        asyncio.run(bot.handle_dj(interaction, "on", 45))
        assert dj.calls == [(True, 45)]
        embed = interaction.sent[0]["embed"]
        assert embed.title == "DJ mode · On" and "45 minutes" in embed.description

    def test_status_changes_nothing(self):
        dj = FakeDj()
        bot, _ = make_bot(lambda job, progress: {}, dj=dj)
        asyncio.run(bot.handle_dj(FakeInteraction(bot=bot), "status", None))
        assert dj.calls == [(None, None)]

    def test_a_bad_interval_is_explained_privately(self):
        bot, _ = make_bot(lambda job, progress: {}, dj=FakeDj())
        interaction = FakeInteraction(bot=bot)
        asyncio.run(bot.handle_dj(interaction, "on", 1))
        assert interaction.sent[0]["ephemeral"] is True

    def test_only_the_owner_and_only_when_there_is_a_dj(self):
        dj = FakeDj()
        bot, _ = make_bot(lambda job, progress: {}, dj=dj)
        asyncio.run(bot.handle_dj(FakeInteraction(user=999, bot=bot), "on", None))
        assert dj.calls == []
        bare, _ = make_bot(lambda job, progress: {})
        interaction = FakeInteraction(bot=bare)
        asyncio.run(bare.handle_dj(interaction, "on", None))
        assert "isn't available" in interaction.sent[0]["content"]


class TestAnnouncements:
    def make(self, playback):
        sent = []

        class Channel:
            async def send(self, **kwargs):
                sent.append(kwargs)

        bot, _ = make_bot(lambda job, progress: {}, channel_id=CHANNEL)

        async def channel():
            return Channel()

        bot._channel = channel
        outcome = {**SONG, "playback": playback}
        snapshot = {"status": "done", "result": {"outcome": outcome}}
        return bot, sent, snapshot

    def test_a_queued_dj_song_is_announced_with_the_link(self):
        bot, sent, snapshot = self.make("queued")
        asyncio.run(bot.announce_dj(snapshot))
        content = sent[0]["content"]
        assert content.startswith("**Added to your queue**")
        assert content.endswith("https://open.spotify.com/track/abc")
        assert sent[0]["view"] is not None

    def test_a_song_that_could_not_be_queued_says_so(self):
        bot, sent, snapshot = self.make("none")
        asyncio.run(bot.announce_dj(snapshot))
        assert sent[0]["content"].startswith("**DJ pick (not queued)**")


class TestDigestNeverStartsMusic:
    def test_the_daily_song_is_queue_only(self):
        seen = []

        def runner(job, progress):
            seen.append(job)
            return {"kind": "song", "outcome": SONG}

        bot, queue = make_bot(runner, channel_id=CHANNEL)
        sent = []

        class Channel:
            async def send(self, **kwargs):
                sent.append(kwargs)

        async def channel():
            return Channel()

        bot._channel = channel
        drive(bot, queue, bot.post_digest())
        assert seen[0].source == "digest" and seen[0].device_id == "queue-only"
        assert sent and sent[0]["content"].startswith("**Today's song**")


class TestWeeklyTiming:
    def test_parses_day_and_time(self):
        assert parse_weekly("sun 10:00") == (6, clock_time(10, 0))
        assert parse_weekly("Monday 07:30") == (0, clock_time(7, 30))
        assert parse_weekly("off") is None and parse_weekly("") is None

    def test_next_sunday_morning(self):
        saturday = datetime(2026, 12, 26, 12, 0)
        assert seconds_until_weekly(6, clock_time(10, 0), saturday) == 22 * 3600

    def test_after_ten_on_sunday_means_next_week(self):
        sunday = datetime(2026, 12, 27, 11, 0)
        wait = seconds_until_weekly(6, clock_time(10, 0), sunday)
        assert wait == 7 * 24 * 3600 - 3600

    def test_on_by_default_on_sunday_at_ten(self, monkeypatch):
        monkeypatch.setenv("DISCORD_BOT_TOKEN", "t")
        monkeypatch.setenv("DISCORD_GUILD_ID", "1")
        monkeypatch.setenv("DISCORD_USER_ID", "2")
        monkeypatch.delenv("AURALIS_WEEKLY_TIME", raising=False)
        assert Settings.from_env().weekly == (6, clock_time(10, 0))


class TestWeeklyPost:
    def test_runs_a_weekly_job_and_posts_the_playlist(self):
        seen = []

        def runner(job, progress):
            seen.append(job)
            return {"kind": "weekly", "outcome": PLAYLIST}

        bot, queue = make_bot(runner, channel_id=CHANNEL)
        sent = []

        class Channel:
            async def send(self, **kwargs):
                sent.append(kwargs)

        async def channel():
            return Channel()

        bot._channel = channel
        drive(bot, queue, bot.post_weekly())
        assert seen[0].kind == "weekly" and seen[0].source == "weekly"
        assert sent[0]["content"].startswith("**Your weekly playlist is fresh**")
        assert sent[0]["embed"].title == PLAYLIST["name"]


class FlakyBot:
    """Fails to connect `failures` times, then runs until closed."""

    def __init__(self, failures, error=OSError("certificate is not yet valid")):
        self.settings = SimpleNamespace(token="t")
        self.failures, self.error = failures, error
        self.starts = self.closes = self.clears = 0

    async def start(self, token):
        self.starts += 1
        if self.starts <= self.failures:
            raise self.error

    async def close(self):
        self.closes += 1

    def clear(self):
        self.clears += 1


class TestServeRecovers:
    def test_retries_a_failed_start_with_a_growing_wait(self):
        bot, waits = FlakyBot(failures=3), []

        async def sleep(seconds):
            waits.append(seconds)

        asyncio.run(serve(bot, sleep=sleep))
        assert bot.starts == 4 and bot.clears == 3
        assert waits == [15, 30, 60]

    def test_a_bad_token_is_not_retried(self):
        bot = FlakyBot(failures=5, error=bot_module.discord.LoginFailure("bad"))

        async def sleep(seconds):
            raise AssertionError("should not wait")

        asyncio.run(serve(bot, sleep=sleep))
        assert bot.starts == 1
