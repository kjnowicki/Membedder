import datetime
import json
import unittest
from types import SimpleNamespace

import discord

from summary import (
    _download_image_bytes,
    _is_discord_cdn_url,
    build_summary_embeds,
    collect_yearly_summary,
    format_summary_text,
    is_direct_media_message,
    is_membedder_media_message,
    is_summary_message,
    normalize_emoji,
    parse_summary_args,
)
from scripts.yearly_summary import build_arg_parser


class FakeUser:
    def __init__(self, user_id, name, display_name=None, bot=False, avatar_url=None):
        self.id = user_id
        self.name = name
        self.global_name = name
        self.display_name = display_name or name
        self.bot = bot
        url = avatar_url or f"https://cdn.discordapp.com/avatars/{user_id}/avatar.png"
        self.display_avatar = SimpleNamespace(url=url)


class FakeReaction:
    def __init__(self, emoji, users):
        self.emoji = emoji
        self._users = list(users)

    async def users(self, limit=None):
        items = self._users if limit is None else self._users[:limit]
        for u in items:
            yield u


class FakeAttachment:
    def __init__(self, filename, content_type=None, url=None, proxy_url=None):
        self.filename = filename
        self.content_type = content_type
        self.url = url or f"https://cdn.discordapp.com/attachments/1/2/{filename}"
        self.proxy_url = proxy_url or f"https://media.discordapp.net/attachments/1/2/{filename}"


class FakeMessage:
    def __init__(
        self,
        msg_id,
        author,
        created_at,
        content="",
        attachments=None,
        embeds=None,
        reactions=None,
        reference_id=None,
        channel_id=100,
    ):
        self.id = msg_id
        self.author = author
        self.created_at = created_at
        self.content = content
        self.attachments = list(attachments or [])
        self.embeds = list(embeds or [])
        self.reactions = list(reactions or [])
        self.reference = (
            SimpleNamespace(message_id=reference_id) if reference_id is not None else None
        )
        self.jump_url = f"https://discord.com/channels/1/{channel_id}/{msg_id}"


class FakeChannel:
    def __init__(self, channel_id, name, messages):
        self.id = channel_id
        self.name = name
        self._messages = list(messages)

    async def history(self, limit=None, after=None, before=None, oldest_first=True):
        msgs = []
        for m in self._messages:
            if after is not None and m.created_at <= after:
                continue
            if before is not None and m.created_at >= before:
                continue
            msgs.append(m)
        msgs.sort(key=lambda m: (m.created_at, m.id), reverse=not oldest_first)
        if limit is not None:
            msgs = msgs[:limit]
        for m in msgs:
            yield m


class TestSummaryHelpers(unittest.TestCase):
    def test_parse_summary_args(self):
        self.assertEqual(parse_summary_args([], default_year=2026), (2026, False, None))
        self.assertEqual(parse_summary_args(["2025"], default_year=2026), (2025, False, None))
        self.assertEqual(parse_summary_args(["all"], default_year=2026), (2026, True, None))
        self.assertEqual(parse_summary_args(["server"], default_year=2026), (2026, True, None))
        self.assertEqual(parse_summary_args(["2025", "all"], default_year=2026), (2025, True, None))
        self.assertEqual(parse_summary_args(["all", "2024"], default_year=2026), (2024, True, None))
        self.assertEqual(
            parse_summary_args(["<#123456789012345678>"], default_year=2026),
            (2026, False, 123456789012345678),
        )
        self.assertEqual(
            parse_summary_args(["123456789012345678", "2025"], default_year=2026),
            (2025, False, 123456789012345678),
        )

        for bad in [
            ["all", "<#123456789012345678>"],
            ["2024", "2025"],
            ["1999"],
            ["banana"],
            ["<#111111111111111111>", "<#222222222222222222>"],
        ]:
            with self.assertRaises(ValueError):
                parse_summary_args(bad, default_year=2026)

    def test_normalize_emoji(self):
        uni = normalize_emoji("😂")
        self.assertEqual(uni.key, "unicode:😂")
        self.assertEqual(uni.discord, "😂")
        self.assertEqual(uni.plain, "😂")

        custom = normalize_emoji(SimpleNamespace(id=987654, name="kekw", animated=False))
        self.assertEqual(custom.key, "custom:987654")
        self.assertEqual(custom.discord, "<:kekw:987654>")
        self.assertEqual(custom.plain, ":kekw:")

        anim = normalize_emoji(SimpleNamespace(id=112233, name="party", animated=True))
        self.assertEqual(anim.key, "custom:112233")
        self.assertEqual(anim.discord, "<a:party:112233>")
        self.assertEqual(anim.plain, ":party:")

    def test_media_detection(self):
        user = FakeUser(10, "Alice")
        now = datetime.datetime(2026, 6, 1, tzinfo=datetime.timezone.utc)

        self.assertTrue(
            is_direct_media_message(
                FakeMessage(1, user, now, attachments=[FakeAttachment("pic.png", "image/png")])
            )
        )
        self.assertTrue(
            is_direct_media_message(
                FakeMessage(2, user, now, attachments=[FakeAttachment("clip.MP4", None)])
            )
        )
        self.assertFalse(
            is_direct_media_message(
                FakeMessage(3, user, now, attachments=[FakeAttachment("notes.txt", "text/plain")])
            )
        )
        self.assertTrue(
            is_direct_media_message(
                FakeMessage(4, user, now, content="check https://example.com/funny.gif?size=2")
            )
        )
        self.assertFalse(
            is_direct_media_message(
                FakeMessage(5, user, now, content="just chatting https://example.com/article")
            )
        )

        # Discord rich embed with image -> media; text-only rich embed -> NOT media
        rich_img = discord.Embed(description="photo").set_image(url="attachment://a.jpg")
        rich_text = discord.Embed(title="Summary", description="no media here")
        self.assertTrue(is_direct_media_message(FakeMessage(6, user, now, embeds=[rich_img])))
        self.assertFalse(is_direct_media_message(FakeMessage(7, user, now, embeds=[rich_text])))

        # Tenor gifv / YouTube video embeds -> media; article link embed -> NOT media
        gifv_emb = SimpleNamespace(type="gifv", image=None, video=None, footer=None)
        article_emb = SimpleNamespace(type="article", image=None, video=None, footer=None)
        self.assertTrue(is_direct_media_message(FakeMessage(8, user, now, embeds=[gifv_emb])))
        self.assertFalse(is_direct_media_message(FakeMessage(9, user, now, embeds=[article_emb])))

        # Membedder exceeded-100MB embed without thumbnail
        exceeded = discord.Embed(description="big video").set_footer(
            text="Video exceeded 100MB, view it at original link"
        )
        self.assertTrue(is_membedder_media_message(FakeMessage(10, user, now, embeds=[exceeded])))
        self.assertFalse(
            is_membedder_media_message(FakeMessage(11, user, now, content="Embed tracking window: 24 hours"))
        )

    def test_cli_arg_parser(self):
        parser = build_arg_parser()
        args = parser.parse_args(["--channel-id", "123", "--year", "2025", "--top", "5", "--post"])
        self.assertEqual(args.channel_ids, [123])
        self.assertEqual(args.year, 2025)
        self.assertEqual(args.top, 5)
        self.assertTrue(args.post)

    def test_is_discord_cdn_url(self):
        self.assertTrue(_is_discord_cdn_url("https://cdn.discordapp.com/attachments/1/2/a.jpg"))
        self.assertTrue(_is_discord_cdn_url("https://media.discordapp.net/attachments/1/2/a.png"))
        self.assertFalse(_is_discord_cdn_url("https://evil-discordapp.com/a.jpg"))
        self.assertFalse(_is_discord_cdn_url("https://cdn.discordapp.com.evil.com/a.jpg"))
        self.assertFalse(_is_discord_cdn_url("ftp://cdn.discordapp.com/a.jpg"))


class TestCollectYearlySummary(unittest.IsolatedAsyncioTestCase):
    async def test_pairing_deduplication_thumbnails_avatars_and_channels(self):
        bot_user = FakeUser(9000, "Membedder", bot=True)
        other_bot = FakeUser(9001, "OtherBot", bot=True)
        alice = FakeUser(1001, "alice", "Alice")
        bob = FakeUser(1002, "bob", "Bob")
        carol = FakeUser(1003, "carol", "Carol")
        dave = FakeUser(1004, "dave", "Dave")

        custom_kekw_old = SimpleNamespace(id=55555, name="kekw", animated=False)
        custom_kekw_renamed = SimpleNamespace(id=55555, name="kekw_v2", animated=False)

        dt = lambda m, d, h=12, mi=0, s=0: datetime.datetime(
            2026, m, d, h, mi, s, tzinfo=datetime.timezone.utc
        )

        # Post 1 (ch1 #memes): Alice shares Instagram URL, Membedder replies with image.
        # Deduplicated reactions = 5 (overlaps merged = 1), bot reaction excluded.
        p1_orig = FakeMessage(
            msg_id=discord.utils.time_snowflake(dt(3, 10)),
            author=alice,
            created_at=dt(3, 10),
            content="https://www.instagram.com/p/ABC123/",
            reactions=[FakeReaction("😂", [bob, carol, other_bot])],
            channel_id=500,
        )
        p1_bot = FakeMessage(
            msg_id=discord.utils.time_snowflake(dt(3, 10, 12, 0, 5)),
            author=bot_user,
            created_at=dt(3, 10, 12, 0, 5),
            attachments=[FakeAttachment("insta.jpg", "image/jpeg")],
            embeds=[discord.Embed(description="Hilarious cat reel")],
            reactions=[
                FakeReaction("😂", [bob, dave]),
                FakeReaction("🔥", [bob]),
                FakeReaction(custom_kekw_old, [carol]),
            ],
            reference_id=p1_orig.id,
            channel_id=500,
        )

        # Post 2 (ch1 #memes): Bob posts direct image attachment with 3 reactions
        p2 = FakeMessage(
            msg_id=discord.utils.time_snowflake(dt(5, 1)),
            author=bob,
            created_at=dt(5, 1),
            attachments=[FakeAttachment("meme.png", "image/png")],
            reactions=[
                FakeReaction(custom_kekw_renamed, [alice]),
                FakeReaction("😂", [carol]),
                FakeReaction("🔥", [dave]),
            ],
            channel_id=500,
        )

        # Post 3 (ch1 #memes): Year-boundary video post (Dec 31 23:59:58 -> Jan 1 00:00:02)
        # 2 reactions, video_url set, no thumbnail_url
        p3_orig = FakeMessage(
            msg_id=discord.utils.time_snowflake(dt(12, 31, 23, 59, 58)),
            author=carol,
            created_at=dt(12, 31, 23, 59, 58),
            content="https://x.com/user/status/999",
            channel_id=500,
        )
        p3_bot = FakeMessage(
            msg_id=discord.utils.time_snowflake(
                datetime.datetime(2027, 1, 1, 0, 0, 2, tzinfo=datetime.timezone.utc)
            ),
            author=bot_user,
            created_at=datetime.datetime(2027, 1, 1, 0, 0, 2, tzinfo=datetime.timezone.utc),
            attachments=[FakeAttachment("tweet.mp4", "video/mp4")],
            embeds=[discord.Embed(description="New Year clip")],
            reactions=[FakeReaction("😂", [alice, bob])],
            reference_id=p3_orig.id,
            channel_id=500,
        )

        # Post 4 (ch2 #pets): Standalone image with 1 reaction (activity = 1 post + 1 reaction = 2)
        p4 = FakeMessage(
            msg_id=discord.utils.time_snowflake(dt(8, 15)),
            author=dave,
            created_at=dt(8, 15),
            attachments=[FakeAttachment("dog.webp", "image/webp")],
            reactions=[FakeReaction("💀", [bob])],
            channel_id=501,
        )

        # Post 5 & 6 (ch3 #art): 2 media posts, 0 reactions (activity = 2 posts + 0 reactions = 2;
        # beats #pets on tie-breaker because media_posts=2 > 1!)
        p5 = FakeMessage(
            msg_id=discord.utils.time_snowflake(dt(9, 1)),
            author=alice,
            created_at=dt(9, 1),
            attachments=[FakeAttachment("sketch1.png", "image/png")],
            channel_id=502,
        )
        p6 = FakeMessage(
            msg_id=discord.utils.time_snowflake(dt(9, 2)),
            author=alice,
            created_at=dt(9, 2),
            attachments=[FakeAttachment("sketch2.png", "image/png")],
            channel_id=502,
        )

        # Non-media plain text message with lots of reactions -> MUST BE IGNORED
        plain_chat = FakeMessage(
            msg_id=discord.utils.time_snowflake(dt(4, 1)),
            author=alice,
            created_at=dt(4, 1),
            content="Happy April Fools everyone!",
            reactions=[
                FakeReaction("💀", [alice, bob, carol, dave]),
                FakeReaction("❤️", [alice, bob, carol, dave]),
            ],
            channel_id=500,
        )

        # Membedder command reply (!tracking) -> MUST BE IGNORED
        cmd_invoke = FakeMessage(
            msg_id=discord.utils.time_snowflake(dt(6, 1)),
            author=alice,
            created_at=dt(6, 1),
            content="!tracking",
            channel_id=500,
        )
        cmd_reply = FakeMessage(
            msg_id=discord.utils.time_snowflake(dt(6, 1, 12, 0, 1)),
            author=bot_user,
            created_at=dt(6, 1, 12, 0, 1),
            content="Embed tracking window: 24 hours",
            reactions=[FakeReaction("👍", [alice, bob, carol, dave])],
            reference_id=cmd_invoke.id,
            channel_id=500,
        )

        # Previous year's post (2025-12-31 23:59:59) with Membedder reply at 2026-01-01 00:00:02
        prev_year_dt = datetime.datetime(2025, 12, 31, 23, 59, 59, tzinfo=datetime.timezone.utc)
        prev_orig_id = discord.utils.time_snowflake(prev_year_dt)
        prev_year_bot_reply = FakeMessage(
            msg_id=discord.utils.time_snowflake(dt(1, 1, 0, 0, 2)),
            author=bot_user,
            created_at=dt(1, 1, 0, 0, 2),
            attachments=[FakeAttachment("old.jpg", "image/jpeg")],
            reactions=[FakeReaction("💀", [alice, bob, carol, dave])],
            reference_id=prev_orig_id,
            channel_id=500,
        )

        ch1 = FakeChannel(
            500,
            "memes",
            [prev_year_bot_reply, p1_orig, p1_bot, plain_chat, p2, cmd_invoke, cmd_reply, p3_orig, p3_bot],
        )
        ch2 = FakeChannel(501, "pets", [p4])
        ch3 = FakeChannel(502, "art", [p5, p6])
        ch4_quiet = FakeChannel(503, "quiet", [])

        summary = await collect_yearly_summary(
            channels=[ch1, ch2, ch3, ch4_quiet],
            year=2026,
            bot_user_id=bot_user.id,
            scope_label="All readable channels in TestGuild (4 channels)",
            top_n=3,
        )

        self.assertEqual(summary.year, 2026)
        self.assertEqual(summary.channels_scanned, 4)
        self.assertEqual(summary.media_posts_count, 6)
        self.assertEqual(summary.paired_posts_count, 2)
        self.assertEqual(summary.total_reactions, 11)
        self.assertEqual(summary.deduplicated_overlaps, 1)

        # 1. Top 3 Media + thumbnails + author avatars
        self.assertEqual([m.original_message_id for m in summary.top_media], [p1_orig.id, p2.id, p3_orig.id])
        self.assertEqual(summary.top_media[0].reaction_count, 5)
        self.assertEqual(summary.top_media[0].thumbnail_url, "https://cdn.discordapp.com/attachments/1/2/insta.jpg")
        self.assertEqual(summary.top_media[0].author_avatar_url, alice.display_avatar.url)
        self.assertEqual(summary.top_media[1].thumbnail_url, "https://cdn.discordapp.com/attachments/1/2/meme.png")
        self.assertIsNone(summary.top_media[2].thumbnail_url)
        self.assertEqual(summary.top_media[2].video_url, "https://cdn.discordapp.com/attachments/1/2/tweet.mp4")

        # 2. Top 3 Emojis
        self.assertEqual(summary.top_emojis[0].emoji.key, "unicode:😂")
        self.assertEqual(summary.top_emojis[0].count, 6)

        # 3. Top 3 Users + avatars
        self.assertEqual([u.user_id for u in summary.top_users], [bob.id, carol.id, alice.id])
        self.assertEqual(summary.top_users[0].avatar_url, bob.display_avatar.url)
        self.assertEqual(summary.top_users[1].avatar_url, carol.display_avatar.url)
        self.assertEqual(summary.top_users[2].avatar_url, alice.display_avatar.url)

        # 4. Top 3 Most Active Channels (posts + reactions)
        # #memes: 3 posts + 10 reactions = 13
        # #art:   2 posts + 0 reactions = 2
        # #pets:  1 post  + 1 reaction  = 2 (#art wins tie-breaker via more posts)
        # #quiet: 0 -> excluded
        self.assertEqual([c.channel_id for c in summary.top_channels], [500, 502, 501])
        self.assertEqual([c.activity_score for c in summary.top_channels], [13, 2, 2])
        self.assertEqual(summary.top_channels[0].media_posts, 3)
        self.assertEqual(summary.top_channels[0].reactions, 10)

        # Multi-embed layout: 1 overview + 3 media cards + 3 user cards = 7 embeds (<= 10)
        embeds = build_summary_embeds(
            summary,
            thumbnail_overrides={p3_orig.id: "attachment://thumb_3.jpg"},
        )
        self.assertEqual(len(embeds), 7)
        # Overview has emojis & channels fields
        self.assertEqual(len(embeds[0].fields), 2)
        self.assertIn("Most Active Channels", embeds[0].fields[1].name)

        # Media cards (embeds 1..3) have thumbnails and author avatars
        self.assertEqual(embeds[1].thumbnail.url, "https://cdn.discordapp.com/attachments/1/2/insta.jpg")
        self.assertEqual(embeds[1].author.icon_url, alice.display_avatar.url)
        self.assertEqual(embeds[2].thumbnail.url, "https://cdn.discordapp.com/attachments/1/2/meme.png")
        self.assertEqual(embeds[3].thumbnail.url, "attachment://thumb_3.jpg")

        # Reactor cards (embeds 4..6) have user avatars alongside usernames
        self.assertEqual(embeds[4].author.icon_url, bob.display_avatar.url)
        self.assertIn("Bob", embeds[4].author.name)
        self.assertEqual(embeds[5].author.icon_url, carol.display_avatar.url)
        self.assertEqual(embeds[6].author.icon_url, alice.display_avatar.url)

        # Recap message with attached thumb_1.jpg MUST be excluded from future media scans!
        recap_msg = FakeMessage(
            msg_id=discord.utils.time_snowflake(dt(12, 25)),
            author=bot_user,
            created_at=dt(12, 25),
            attachments=[FakeAttachment("thumb_1.jpg", "image/jpeg")],
            embeds=embeds,
        )
        self.assertTrue(is_summary_message(recap_msg))
        self.assertFalse(is_direct_media_message(recap_msg))
        self.assertFalse(is_membedder_media_message(recap_msg))

        # Plain text & JSON include top_channels, avatars, thumbnails
        text = format_summary_text(summary)
        self.assertIn("Top 3 Most Active Channels", text)
        self.assertIn("#memes: 13 total (3 posts + 10 reactions)", text)
        data = json.loads(json.dumps(summary.to_dict()))
        self.assertEqual(len(data["top_channels"]), 3)
        self.assertEqual(data["top_users"][0]["avatar_url"], bob.display_avatar.url)
        self.assertEqual(data["top_media"][0]["thumbnail_url"], "https://cdn.discordapp.com/attachments/1/2/insta.jpg")

    async def test_download_image_bytes_reads_all_chunks(self):
        class FakeContent:
            def __init__(self, chunks):
                self._chunks = chunks

            async def iter_chunked(self, size):
                for c in self._chunks:
                    yield c

        class FakeResp:
            def __init__(self, chunks, status=200, headers=None):
                self.status = status
                self.headers = headers or {"Content-Type": "image/jpeg"}
                self.content = FakeContent(chunks)

            async def __aenter__(self):
                return self

            async def __aexit__(self, exc_type, exc, tb):
                return False

        class FakeSession:
            def __init__(self, resp):
                self._resp = resp

            def get(self, url, timeout=None):
                return self._resp

        session = FakeSession(FakeResp([b"part1-", b"part2-", b"part3"]))
        res = await _download_image_bytes("https://cdn.discordapp.com/attachments/1/2/photo.jpg?ex=1", session)
        self.assertEqual(res, (b"part1-part2-part3", ".jpg"))

        big_session = FakeSession(
            FakeResp([b"x"], headers={"Content-Type": "image/png", "Content-Length": str(20 * 1024 * 1024)})
        )
        self.assertIsNone(await _download_image_bytes("https://cdn.discordapp.com/attachments/1/2/big.png", big_session))

    async def test_guild_member_enrichment_uses_server_nickname_and_avatar(self):
        global_alice = FakeUser(1001, "rkkrzy", "rkkrzy", avatar_url="https://cdn.discordapp.com/avatars/1001/global.png")
        server_alice = FakeUser(1001, "rkkrzy", "k", avatar_url="https://cdn.discordapp.com/guilds/1/users/1001/avatars/server.png")

        class FakeGuild:
            def get_member(self, uid):
                return None

            async def fetch_member(self, uid):
                return server_alice if uid == 1001 else None

        dt = datetime.datetime(2026, 6, 1, tzinfo=datetime.timezone.utc)
        msg = FakeMessage(
            msg_id=discord.utils.time_snowflake(dt),
            author=global_alice,
            created_at=dt,
            attachments=[FakeAttachment("pic.jpg", "image/jpeg")],
            reactions=[FakeReaction("😂", [global_alice])],
            channel_id=777,
        )
        ch = FakeChannel(777, "testing", [msg])
        ch.guild = FakeGuild()

        summary = await collect_yearly_summary(
            channels=[ch],
            year=2026,
            bot_user_id=9000,
            scope_label="#testing",
            top_n=3,
        )
        self.assertEqual(summary.top_media[0].author_name, "k")
        self.assertEqual(summary.top_media[0].author_avatar_url, server_alice.display_avatar.url)
        self.assertEqual(summary.top_users[0].display_name, "k")
        self.assertEqual(summary.top_users[0].avatar_url, server_alice.display_avatar.url)

    async def test_empty_channel_summary(self):
        ch = FakeChannel(999, "empty", [])
        summary = await collect_yearly_summary(
            channels=[ch],
            year=2026,
            bot_user_id=9000,
            scope_label="#empty",
            top_n=3,
        )
        self.assertEqual(summary.media_posts_count, 0)
        self.assertEqual(summary.total_reactions, 0)
        self.assertEqual(summary.top_media, [])
        self.assertEqual(summary.top_emojis, [])
        self.assertEqual(summary.top_users, [])
        self.assertEqual(summary.top_channels, [])
        embeds = build_summary_embeds(summary)
        self.assertEqual(len(embeds), 1)
        self.assertEqual(len(embeds[0].fields), 4)
        text = format_summary_text(summary)
        self.assertIn("Top 3 Most Active Channels", text)


if __name__ == "__main__":
    unittest.main()
