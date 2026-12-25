import asyncio
import datetime
import io
import os
import re
import tempfile
import time
from collections import Counter
from dataclasses import dataclass, field
from typing import Awaitable, Callable, Optional
from urllib.parse import urlparse

import aiohttp
import discord

IMAGE_EXTENSIONS = frozenset({
    ".png",
    ".jpg",
    ".jpeg",
    ".gif",
    ".webp",
    ".bmp",
    ".avif",
    ".heic",
    ".heif",
})

VIDEO_EXTENSIONS = frozenset({
    ".mp4",
    ".mov",
    ".webm",
    ".mkv",
    ".avi",
    ".m4v",
    ".gifv",
})

MEDIA_EXTENSIONS = IMAGE_EXTENSIONS | VIDEO_EXTENSIONS

DIRECT_MEDIA_URL_RE = re.compile(
    r"https?://[^\s<>]+\.(?:png|jpe?g|gif|webp|bmp|avif|mp4|mov|webm|gifv)(?:\?[^\s<>]*)?(?=$|[\s<>)\]])",
    re.IGNORECASE,
)

CHANNEL_MENTION_RE = re.compile(r"^<#(\d+)>$")
SUMMARY_TITLE_RE = re.compile(r"^📊\s+\d{4}\s+Media Recap$")

# Discord epoch (2015-01-01T00:00:00Z): any valid snowflake is > 0 and decodable via snowflake_time
MIN_DISCORD_YEAR = 2015
MAX_DISCORD_YEAR = 2100
MIN_SNOWFLAKE_ID = 10**15

MEDALS = ("🥇", "🥈", "🥉")
RANK_COLORS = (0xF1C40F, 0xBDC3C7, 0xCD7F32)
OVERVIEW_COLOR = 0x5865F2

SUMMARY_FOOTER_TEXT = (
    "Original message + Membedder reply reactions merged & deduplicated • Bot reactions excluded"
)

_MAX_THUMB_DOWNLOAD_BYTES = 8 * 1024 * 1024


@dataclass(frozen=True)
class EmojiInfo:
    key: str
    discord: str
    plain: str


@dataclass
class MediaPostSummary:
    channel_id: int
    channel_name: str
    original_message_id: int
    bot_message_ids: list[int]
    author_id: int
    author_name: str
    created_at: datetime.datetime
    jump_url: str
    bot_jump_url: Optional[str]
    preview: str
    reaction_count: int
    unique_reactor_count: int
    orig_raw_reactions: int = 0
    bot_raw_reactions: int = 0
    emoji_breakdown: list[tuple[EmojiInfo, int]] = field(default_factory=list)
    author_avatar_url: Optional[str] = None
    thumbnail_url: Optional[str] = None
    video_url: Optional[str] = None

    @property
    def is_paired(self) -> bool:
        return bool(self.bot_message_ids)

    def to_dict(self) -> dict:
        return {
            "channel_id": self.channel_id,
            "channel_name": self.channel_name,
            "original_message_id": self.original_message_id,
            "bot_message_ids": list(self.bot_message_ids),
            "author_id": self.author_id,
            "author_name": self.author_name,
            "author_avatar_url": self.author_avatar_url,
            "created_at": self.created_at.isoformat(),
            "jump_url": self.jump_url,
            "bot_jump_url": self.bot_jump_url,
            "preview": self.preview,
            "thumbnail_url": self.thumbnail_url,
            "video_url": self.video_url,
            "reaction_count": self.reaction_count,
            "unique_reactor_count": self.unique_reactor_count,
            "orig_raw_reactions": self.orig_raw_reactions,
            "bot_raw_reactions": self.bot_raw_reactions,
            "emoji_breakdown": [
                {"emoji": info.plain, "discord": info.discord, "count": count}
                for info, count in self.emoji_breakdown
            ],
        }


@dataclass
class EmojiSummary:
    emoji: EmojiInfo
    count: int

    def to_dict(self) -> dict:
        return {
            "key": self.emoji.key,
            "emoji": self.emoji.plain,
            "discord": self.emoji.discord,
            "count": self.count,
        }


@dataclass
class UserSummary:
    user_id: int
    display_name: str
    reaction_count: int
    posts_reacted: int
    avatar_url: Optional[str] = None

    def to_dict(self) -> dict:
        return {
            "user_id": self.user_id,
            "display_name": self.display_name,
            "avatar_url": self.avatar_url,
            "reaction_count": self.reaction_count,
            "posts_reacted": self.posts_reacted,
        }


@dataclass
class ChannelSummary:
    channel_id: int
    channel_name: str
    media_posts: int
    reactions: int
    activity_score: int

    def to_dict(self) -> dict:
        return {
            "channel_id": self.channel_id,
            "channel_name": self.channel_name,
            "media_posts": self.media_posts,
            "reactions": self.reactions,
            "activity_score": self.activity_score,
        }


@dataclass
class YearlySummary:
    year: int
    scope_label: str
    channels_scanned: int
    messages_scanned: int
    media_posts_count: int
    paired_posts_count: int
    total_reactions: int
    deduplicated_overlaps: int
    top_n: int
    top_media: list[MediaPostSummary]
    top_emojis: list[EmojiSummary]
    top_users: list[UserSummary]
    top_channels: list[ChannelSummary] = field(default_factory=list)

    def to_dict(self) -> dict:
        return {
            "year": self.year,
            "scope_label": self.scope_label,
            "channels_scanned": self.channels_scanned,
            "messages_scanned": self.messages_scanned,
            "media_posts_count": self.media_posts_count,
            "paired_posts_count": self.paired_posts_count,
            "total_reactions": self.total_reactions,
            "deduplicated_overlaps": self.deduplicated_overlaps,
            "top_n": self.top_n,
            "top_media": [m.to_dict() for m in self.top_media],
            "top_emojis": [e.to_dict() for e in self.top_emojis],
            "top_users": [u.to_dict() for u in self.top_users],
            "top_channels": [c.to_dict() for c in self.top_channels],
        }


@dataclass
class MediaGroup:
    primary: object
    bot_replies: list[object] = field(default_factory=list)

    @property
    def all_messages(self) -> list[object]:
        return [self.primary, *self.bot_replies]


def get_year_bounds(year: int) -> tuple[datetime.datetime, datetime.datetime]:
    """Returns UTC [start, end) datetime bounds for a calendar year."""
    if not (MIN_DISCORD_YEAR <= year <= MAX_DISCORD_YEAR):
        raise ValueError(f"Year must be between {MIN_DISCORD_YEAR} and {MAX_DISCORD_YEAR}.")
    start = datetime.datetime(year, 1, 1, 0, 0, 0, tzinfo=datetime.timezone.utc)
    end = datetime.datetime(year + 1, 1, 1, 0, 0, 0, tzinfo=datetime.timezone.utc)
    return start, end


def parse_summary_args(
    tokens: list[str],
    default_year: Optional[int] = None,
) -> tuple[int, bool, Optional[int]]:
    """
    Parses arguments for `!summary`.
    Accepted combinations (order-independent):
      - `!summary`                  -> (default_year, False, None)
      - `!summary 2025`             -> (2025, False, None)
      - `!summary all`              -> (default_year, True, None)
      - `!summary 2025 all`         -> (2025, True, None)
      - `!summary #channel`         -> (default_year, False, channel_id)
      - `!summary 2025 #channel`    -> (2025, False, channel_id)
    """
    if default_year is None:
        default_year = datetime.datetime.now(datetime.timezone.utc).year

    year = default_year
    year_set = False
    scan_all = False
    channel_id = None

    for raw in tokens:
        token = raw.strip()
        if not token:
            continue
        low = token.lower()

        if low in ("all", "server", "guild"):
            if channel_id is not None:
                raise ValueError("Cannot combine `all` with a specific channel.")
            scan_all = True
            continue

        mention_match = CHANNEL_MENTION_RE.match(token)
        if mention_match:
            if scan_all:
                raise ValueError("Cannot combine `all` with a specific channel.")
            if channel_id is not None:
                raise ValueError("Specify at most one channel.")
            channel_id = int(mention_match.group(1))
            continue

        if token.isdigit():
            num = int(token)
            if MIN_DISCORD_YEAR <= num <= MAX_DISCORD_YEAR:
                if year_set:
                    raise ValueError("Specify at most one year.")
                year = num
                year_set = True
                continue
            if num >= MIN_SNOWFLAKE_ID:
                if scan_all:
                    raise ValueError("Cannot combine `all` with a specific channel.")
                if channel_id is not None:
                    raise ValueError("Specify at most one channel.")
                channel_id = num
                continue
            raise ValueError(
                f"Invalid number `{token}`. Provide a year ({MIN_DISCORD_YEAR}-{MAX_DISCORD_YEAR}) or a channel mention/ID."
            )

        raise ValueError(
            f"Unrecognized argument `{token}`. Expected a year (e.g. `2026`), `all`, or a `#channel` mention."
        )

    return year, scan_all, channel_id


def normalize_emoji(emoji) -> EmojiInfo:
    """Normalizes a Discord reaction emoji (str, Emoji, or PartialEmoji) into an EmojiInfo."""
    if isinstance(emoji, str):
        return EmojiInfo(key=f"unicode:{emoji}", discord=emoji, plain=emoji)

    emoji_id = getattr(emoji, "id", None)
    name = getattr(emoji, "name", None) or str(emoji)
    animated = bool(getattr(emoji, "animated", False))

    if emoji_id:
        prefix = "a" if animated else ""
        discord_fmt = f"<{prefix}:{name}:{emoji_id}>"
        return EmojiInfo(key=f"custom:{emoji_id}", discord=discord_fmt, plain=f":{name}:")

    return EmojiInfo(key=f"unicode:{name}", discord=name, plain=name)


def is_summary_message(message) -> bool:
    """
    Returns True if a message is a Membedder yearly summary recap itself so that
    attached thumbnails on old recap messages are never counted as shared media.
    """
    for emb in getattr(message, "embeds", None) or ():
        title = getattr(emb, "title", None) or ""
        if SUMMARY_TITLE_RE.match(title):
            return True
        footer = getattr(emb, "footer", None)
        footer_text = getattr(footer, "text", None) or ""
        if "Original message + Membedder reply reactions merged" in footer_text:
            return True
    return False


def _is_image_attachment(att) -> bool:
    ctype = (getattr(att, "content_type", None) or "").lower()
    if ctype.startswith("image/"):
        return True
    filename = (getattr(att, "filename", None) or "").lower()
    _, ext = os.path.splitext(filename)
    return ext in IMAGE_EXTENSIONS


def _is_video_attachment(att) -> bool:
    ctype = (getattr(att, "content_type", None) or "").lower()
    if ctype.startswith("video/"):
        return True
    filename = (getattr(att, "filename", None) or "").lower()
    _, ext = os.path.splitext(filename)
    return ext in VIDEO_EXTENSIONS


def _has_media_attachment(message) -> bool:
    for att in getattr(message, "attachments", None) or ():
        if _is_image_attachment(att) or _is_video_attachment(att):
            return True
    return False


def _has_media_embed(message) -> bool:
    for emb in getattr(message, "embeds", None) or ():
        emb_type = (getattr(emb, "type", None) or "").lower()
        if emb_type in ("image", "video", "gifv"):
            return True
        if emb_type == "rich":
            image = getattr(emb, "image", None)
            if image and getattr(image, "url", None):
                return True
            video = getattr(emb, "video", None)
            if video and getattr(video, "url", None):
                return True
    return False


def is_direct_media_message(message) -> bool:
    """Returns True if a single Discord message directly contains image/video/gif media."""
    if is_summary_message(message):
        return False
    if _has_media_attachment(message):
        return True
    if _has_media_embed(message):
        return True
    content = getattr(message, "content", None) or ""
    if content and DIRECT_MEDIA_URL_RE.search(content):
        return True
    return False


def is_membedder_media_message(message) -> bool:
    """
    Returns True if a message sent by Membedder is an embedded media reply
    (and NOT a bot command response like !tracking or !summary).
    """
    if is_summary_message(message):
        return False
    if is_direct_media_message(message):
        return True
    for emb in getattr(message, "embeds", None) or ():
        footer = getattr(emb, "footer", None)
        footer_text = (getattr(footer, "text", None) or "").lower()
        if "exceeded 100mb" in footer_text:
            return True
    return False


def _is_http_url(url: Optional[str]) -> bool:
    return isinstance(url, str) and (url.startswith("http://") or url.startswith("https://"))


def extract_media_urls(group: MediaGroup) -> tuple[Optional[str], Optional[str]]:
    """
    Extracts `(thumbnail_url, video_url)` for a MediaGroup, checking Membedder's
    embedded replies first and falling back to the original message.
    """
    messages = [*group.bot_replies, group.primary]
    thumbnail_url: Optional[str] = None
    video_url: Optional[str] = None

    for msg in messages:
        if thumbnail_url is None:
            for att in getattr(msg, "attachments", None) or ():
                if _is_image_attachment(att):
                    candidate = getattr(att, "url", None) or getattr(att, "proxy_url", None)
                    if _is_http_url(candidate):
                        thumbnail_url = candidate
                        break

        if video_url is None:
            for att in getattr(msg, "attachments", None) or ():
                if _is_video_attachment(att):
                    candidate = getattr(att, "url", None) or getattr(att, "proxy_url", None)
                    if _is_http_url(candidate):
                        video_url = candidate
                        break

        for emb in getattr(msg, "embeds", None) or ():
            if thumbnail_url is None:
                image = getattr(emb, "image", None)
                img_url = getattr(image, "proxy_url", None) or getattr(image, "url", None) if image else None
                if _is_http_url(img_url):
                    thumbnail_url = img_url
                else:
                    thumb = getattr(emb, "thumbnail", None)
                    thumb_url = getattr(thumb, "proxy_url", None) or getattr(thumb, "url", None) if thumb else None
                    if _is_http_url(thumb_url):
                        thumbnail_url = thumb_url

            if video_url is None:
                vid = getattr(emb, "video", None)
                vid_url = getattr(vid, "url", None) if vid else None
                if _is_http_url(vid_url):
                    video_url = vid_url

        if thumbnail_url is None or video_url is None:
            content = getattr(msg, "content", None) or ""
            for match in DIRECT_MEDIA_URL_RE.finditer(content):
                url = match.group(0)
                path_ext = os.path.splitext(urlparse(url).path.lower())[1]
                if thumbnail_url is None and path_ext in IMAGE_EXTENSIONS:
                    thumbnail_url = url
                elif video_url is None and path_ext in VIDEO_EXTENSIONS:
                    video_url = url

    return thumbnail_url, video_url


def _get_referenced_message_id(message) -> Optional[int]:
    ref = getattr(message, "reference", None)
    if ref is None:
        return None
    return getattr(ref, "message_id", None)


def _snowflake_is_before(message_id: int, cutoff: datetime.datetime) -> bool:
    if not isinstance(message_id, int) or message_id < MIN_SNOWFLAKE_ID:
        return False
    try:
        return discord.utils.snowflake_time(message_id) < cutoff
    except Exception:
        return False


def build_media_groups(
    messages: list,
    bot_user_id: Optional[int],
    start: datetime.datetime,
    end: datetime.datetime,
    tracked_bot_to_orig: Optional[dict[int, int]] = None,
) -> tuple[list[MediaGroup], int]:
    """
    Groups messages in a channel into MediaGroup entries for `[start, end)`.
    - Pairs Membedder media replies with their referenced original user message so
      reactions on both count towards one logical media post.
    - Handles edge cases across year boundaries (e.g., Dec 31 23:59:59 post with
      Membedder reply at Jan 1 00:00:02).
    - Returns `(media_groups, in_year_message_count)`.
    """
    tracked_map = tracked_bot_to_orig or {}
    in_year_messages = [
        m for m in messages if start <= m.created_at < end
    ]
    in_year_by_id = {m.id: m for m in in_year_messages}

    paired_replies: dict[int, list] = {}
    consumed_bot_ids: set[int] = set()
    standalone_bot_media: list = []

    if bot_user_id is not None:
        for msg in messages:
            author = getattr(msg, "author", None)
            if author is None or getattr(author, "id", None) != bot_user_id:
                continue
            if not is_membedder_media_message(msg):
                continue

            ref_id = _get_referenced_message_id(msg)
            if ref_id is None:
                ref_id = tracked_map.get(msg.id)

            if ref_id is not None and ref_id in in_year_by_id:
                paired_replies.setdefault(ref_id, []).append(msg)
                consumed_bot_ids.add(msg.id)
            elif ref_id is not None:
                # If the referenced original message was created before `start`
                # (previous year), skip this reply so it doesn't leak into `year`.
                if _snowflake_is_before(ref_id, start):
                    consumed_bot_ids.add(msg.id)
                    continue
                if start <= msg.created_at < end:
                    standalone_bot_media.append(msg)
                    consumed_bot_ids.add(msg.id)
            else:
                if start <= msg.created_at < end:
                    standalone_bot_media.append(msg)
                    consumed_bot_ids.add(msg.id)

    groups: list[MediaGroup] = []
    for msg in in_year_messages:
        if msg.id in consumed_bot_ids:
            continue
        if msg.id in paired_replies:
            groups.append(MediaGroup(primary=msg, bot_replies=paired_replies[msg.id]))
        elif is_direct_media_message(msg):
            groups.append(MediaGroup(primary=msg, bot_replies=[]))

    for bot_msg in standalone_bot_media:
        groups.append(MediaGroup(primary=bot_msg, bot_replies=[]))

    groups.sort(key=lambda g: (g.primary.created_at, g.primary.id))
    return groups, len(in_year_messages)


def _collapse_whitespace(text: str) -> str:
    return re.sub(r"\s+", " ", (text or "")).strip()


def _truncate_inline(text: str, max_len: int = 80) -> str:
    cleaned = _collapse_whitespace(text)
    if len(cleaned) <= max_len:
        return cleaned
    return cleaned[: max_len - 1].rstrip() + "…"


def extract_media_preview(group: MediaGroup) -> str:
    """Produces a short human-readable label/snippet for a media group."""
    for bot_msg in group.bot_replies:
        for emb in getattr(bot_msg, "embeds", None) or ():
            desc = _collapse_whitespace(getattr(emb, "description", None) or "")
            if desc:
                return _truncate_inline(desc)
            title = _collapse_whitespace(getattr(emb, "title", None) or "")
            if title:
                return _truncate_inline(title)
            author = getattr(emb, "author", None)
            author_name = _collapse_whitespace(getattr(author, "name", None) or "")
            if author_name:
                return _truncate_inline(author_name)

    primary = group.primary
    content = _collapse_whitespace(getattr(primary, "content", None) or "")
    if content:
        return _truncate_inline(content)

    for emb in getattr(primary, "embeds", None) or ():
        title = _collapse_whitespace(getattr(emb, "title", None) or "")
        if title:
            return _truncate_inline(title)
        desc = _collapse_whitespace(getattr(emb, "description", None) or "")
        if desc:
            return _truncate_inline(desc)

    attachments = getattr(primary, "attachments", None) or []
    if len(attachments) == 1:
        fname = getattr(attachments[0], "filename", None) or "media"
        return _truncate_inline(fname)
    if len(attachments) > 1:
        return f"{len(attachments)} attachments"

    return "(media)"


def _get_user_display_name(user) -> str:
    return (
        getattr(user, "display_name", None)
        or getattr(user, "global_name", None)
        or getattr(user, "name", None)
        or f"User {getattr(user, 'id', '?')}"
    )


def _get_user_avatar_url(user) -> Optional[str]:
    display_avatar = getattr(user, "display_avatar", None)
    if display_avatar is not None:
        url = getattr(display_avatar, "url", None)
        if _is_http_url(url):
            return str(url)
    avatar = getattr(user, "avatar", None)
    if avatar is not None:
        url = getattr(avatar, "url", None)
        if _is_http_url(url):
            return str(url)
    direct = getattr(user, "avatar_url", None)
    if _is_http_url(direct):
        return str(direct)
    return None


def _build_tracker_reverse_map(tracker) -> dict[int, int]:
    """Builds `{bot_message_id: original_message_id}` from an EmbedTracker instance."""
    if tracker is None:
        return {}
    entries = getattr(tracker, "_entries", None)
    if not isinstance(entries, dict):
        return {}
    reverse: dict[int, int] = {}
    for entry in entries.values():
        orig_id = entry.get("original_message_id")
        if orig_id is None:
            continue
        for bot_mid in entry.get("bot_message_ids", ()):
            reverse[int(bot_mid)] = int(orig_id)
    return reverse


async def _fetch_message_reactions(message) -> list[tuple[int, str, Optional[str], EmojiInfo]]:
    """
    Fetches non-bot `(user_id, user_display_name, avatar_url, EmojiInfo)` tuples
    for all reactions on a message.
    """
    results: list[tuple[int, str, Optional[str], EmojiInfo]] = []
    reactions = getattr(message, "reactions", None) or ()
    for reaction in reactions:
        emoji_info = normalize_emoji(reaction.emoji)
        try:
            async for user in reaction.users(limit=None):
                if getattr(user, "bot", False):
                    continue
                results.append(
                    (
                        int(user.id),
                        _get_user_display_name(user),
                        _get_user_avatar_url(user),
                        emoji_info,
                    )
                )
        except (discord.NotFound, discord.Forbidden, discord.HTTPException):
            continue
    return results


async def collect_yearly_summary(
    channels: list,
    year: int,
    bot_user_id: Optional[int],
    scope_label: str,
    top_n: int = 3,
    tracker=None,
    progress_callback: Optional[Callable[[str], Awaitable[None]]] = None,
) -> YearlySummary:
    """
    Scans the given Discord text channels for calendar year `year`, pairs original
    messages with Membedder replies, deduplicates `(user, emoji)` reactions across
    each pair, and computes the Top N media posts, reaction emojis, reactors, and
    most active channels (posts + reactions).
    """
    start, end = get_year_bounds(year)
    fetch_after = start - datetime.timedelta(seconds=1)
    fetch_before = end + datetime.timedelta(minutes=5)
    tracked_reverse = _build_tracker_reverse_map(tracker)

    last_progress = 0.0

    async def report(status_text: str, force: bool = False):
        nonlocal last_progress
        if progress_callback is None:
            return
        now = time.monotonic()
        if force or (now - last_progress) >= 4.0:
            last_progress = now
            try:
                await progress_callback(status_text)
            except Exception:
                pass

    all_channel_groups: list[tuple[object, list[MediaGroup]]] = []
    channels_scanned = 0
    messages_scanned = 0
    channel_media_counts: Counter[int] = Counter()
    channel_reaction_counts: Counter[int] = Counter()
    channel_names: dict[int, str] = {}

    total_channels = len(channels)
    for idx, channel in enumerate(channels, start=1):
        ch_id = int(getattr(channel, "id", 0))
        ch_name = getattr(channel, "name", str(ch_id))
        channel_names[ch_id] = ch_name
        await report(
            f"Scanning messages in **#{ch_name}** ({idx}/{total_channels})…",
            force=(idx == 1),
        )
        channel_msgs = []
        try:
            async for msg in channel.history(
                limit=None,
                after=fetch_after,
                before=fetch_before,
                oldest_first=True,
            ):
                channel_msgs.append(msg)
                if len(channel_msgs) % 1000 == 0:
                    await report(
                        f"Scanning messages in **#{ch_name}** ({idx}/{total_channels}) — "
                        f"{messages_scanned + len(channel_msgs):,} messages read…"
                    )
        except (discord.Forbidden, discord.HTTPException):
            continue

        channels_scanned += 1
        groups, in_year_count = build_media_groups(
            channel_msgs,
            bot_user_id=bot_user_id,
            start=start,
            end=end,
            tracked_bot_to_orig=tracked_reverse,
        )
        messages_scanned += in_year_count
        channel_media_counts[ch_id] += len(groups)
        if groups:
            all_channel_groups.append((channel, groups))

    total_media_posts = sum(len(groups) for _, groups in all_channel_groups)
    paired_posts_count = sum(
        1 for _, groups in all_channel_groups for g in groups if g.bot_replies
    )

    reacted_groups: list[tuple[object, MediaGroup]] = [
        (ch, g)
        for ch, groups in all_channel_groups
        for g in groups
        if any(getattr(m, "reactions", None) for m in g.all_messages)
    ]

    await report(
        f"Found **{total_media_posts:,}** media posts (**{len(reacted_groups):,}** with reactions). "
        f"Fetching reaction details…",
        force=True,
    )

    emoji_counts: Counter[str] = Counter()
    emoji_registry: dict[str, EmojiInfo] = {}
    user_reaction_counts: Counter[int] = Counter()
    user_posts_counts: Counter[int] = Counter()
    user_names: dict[int, str] = {}
    user_avatars: dict[int, Optional[str]] = {}

    post_summaries: list[MediaPostSummary] = []
    total_reactions = 0
    deduplicated_overlaps = 0

    total_to_fetch = len(reacted_groups)
    for idx, (channel, group) in enumerate(reacted_groups, start=1):
        if idx % 25 == 0 or idx == total_to_fetch:
            await report(
                f"Fetching reactions: **{idx:,} / {total_to_fetch:,}** reacted media posts…"
            )

        orig_reactions = await _fetch_message_reactions(group.primary)
        bot_reactions: list[tuple[int, str, Optional[str], EmojiInfo]] = []
        for bot_msg in group.bot_replies:
            bot_reactions.extend(await _fetch_message_reactions(bot_msg))

        # Deduplicate (user_id, emoji_key) across original message + Membedder reply(s)
        seen_pairs: dict[tuple[int, str], EmojiInfo] = {}
        raw_total = len(orig_reactions) + len(bot_reactions)

        for uid, uname, uavatar, einfo in (*orig_reactions, *bot_reactions):
            user_names[uid] = uname
            if uavatar:
                user_avatars[uid] = uavatar
            emoji_registry[einfo.key] = einfo
            pair_key = (uid, einfo.key)
            if pair_key not in seen_pairs:
                seen_pairs[pair_key] = einfo

        if not seen_pairs:
            continue

        deduped_count = len(seen_pairs)
        deduplicated_overlaps += max(0, raw_total - deduped_count)
        total_reactions += deduped_count

        ch_id = int(getattr(channel, "id", 0))
        channel_reaction_counts[ch_id] += deduped_count

        post_emoji_counter: Counter[str] = Counter()
        post_reactors: set[int] = set()

        for (uid, ekey), einfo in seen_pairs.items():
            emoji_counts[ekey] += 1
            post_emoji_counter[ekey] += 1
            user_reaction_counts[uid] += 1
            post_reactors.add(uid)

        for uid in post_reactors:
            user_posts_counts[uid] += 1

        breakdown = [
            (emoji_registry[ekey], cnt)
            for ekey, cnt in sorted(
                post_emoji_counter.items(),
                key=lambda item: (-item[1], emoji_registry[item[0]].plain),
            )[:5]
        ]

        primary = group.primary
        ch_name = getattr(channel, "name", str(ch_id))
        thumb_url, video_url = extract_media_urls(group)
        post_summaries.append(
            MediaPostSummary(
                channel_id=ch_id,
                channel_name=ch_name,
                original_message_id=int(primary.id),
                bot_message_ids=[int(b.id) for b in group.bot_replies],
                author_id=int(primary.author.id),
                author_name=_get_user_display_name(primary.author),
                author_avatar_url=_get_user_avatar_url(primary.author),
                created_at=primary.created_at,
                jump_url=getattr(primary, "jump_url", ""),
                bot_jump_url=getattr(group.bot_replies[0], "jump_url", None)
                if group.bot_replies
                else None,
                preview=extract_media_preview(group),
                thumbnail_url=thumb_url,
                video_url=video_url,
                reaction_count=deduped_count,
                unique_reactor_count=len(post_reactors),
                orig_raw_reactions=len(orig_reactions),
                bot_raw_reactions=len(bot_reactions),
                emoji_breakdown=breakdown,
            )
        )

    top_media = sorted(
        post_summaries,
        key=lambda p: (-p.reaction_count, -p.unique_reactor_count, p.created_at, p.original_message_id),
    )[:top_n]

    top_emojis = [
        EmojiSummary(emoji=emoji_registry[ekey], count=cnt)
        for ekey, cnt in sorted(
            emoji_counts.items(),
            key=lambda item: (-item[1], emoji_registry[item[0]].plain),
        )[:top_n]
    ]

    top_users = [
        UserSummary(
            user_id=uid,
            display_name=user_names.get(uid, f"User {uid}"),
            avatar_url=user_avatars.get(uid),
            reaction_count=cnt,
            posts_reacted=user_posts_counts[uid],
        )
        for uid, cnt in sorted(
            user_reaction_counts.items(),
            key=lambda item: (-item[1], -user_posts_counts[item[0]], item[0]),
        )[:top_n]
    ]

    # Enrich Top N media authors and Top N reactors with server-specific nicknames & avatars
    # (reaction.users() returns global User objects rather than guild Member objects).
    guild = next(
        (getattr(ch, "guild", None) for ch in channels if getattr(ch, "guild", None) is not None),
        None,
    )
    if guild is not None:
        member_cache: dict[int, object] = {}

        async def resolve_member(uid: int):
            if uid in member_cache:
                return member_cache[uid]
            member = None
            get_member = getattr(guild, "get_member", None)
            if callable(get_member):
                member = get_member(uid)
            if member is None:
                fetch_member = getattr(guild, "fetch_member", None)
                if callable(fetch_member):
                    try:
                        member = await fetch_member(uid)
                    except (discord.NotFound, discord.Forbidden, discord.HTTPException):
                        member = None
                    except Exception:
                        member = None
            member_cache[uid] = member
            return member

        for post in top_media:
            member = await resolve_member(post.author_id)
            if member is not None:
                post.author_name = _get_user_display_name(member)
                avatar = _get_user_avatar_url(member)
                if avatar:
                    post.author_avatar_url = avatar

        for user in top_users:
            member = await resolve_member(user.user_id)
            if member is not None:
                user.display_name = _get_user_display_name(member)
                avatar = _get_user_avatar_url(member)
                if avatar:
                    user.avatar_url = avatar

    all_active_channel_ids = set(channel_media_counts.keys()) | set(channel_reaction_counts.keys())
    channel_summaries = []
    for cid in all_active_channel_ids:
        posts = channel_media_counts[cid]
        reacts = channel_reaction_counts[cid]
        score = posts + reacts
        if score <= 0:
            continue
        channel_summaries.append(
            ChannelSummary(
                channel_id=cid,
                channel_name=channel_names.get(cid, str(cid)),
                media_posts=posts,
                reactions=reacts,
                activity_score=score,
            )
        )

    top_channels = sorted(
        channel_summaries,
        key=lambda c: (-c.activity_score, -c.media_posts, -c.reactions, c.channel_id),
    )[:top_n]

    return YearlySummary(
        year=year,
        scope_label=scope_label,
        channels_scanned=channels_scanned,
        messages_scanned=messages_scanned,
        media_posts_count=total_media_posts,
        paired_posts_count=paired_posts_count,
        total_reactions=total_reactions,
        deduplicated_overlaps=deduplicated_overlaps,
        top_n=top_n,
        top_media=top_media,
        top_emojis=top_emojis,
        top_users=top_users,
        top_channels=top_channels,
    )


def _rank_prefix(index: int) -> str:
    if 0 <= index < len(MEDALS):
        return MEDALS[index]
    return f"#{index + 1}"


def _rank_color(index: int) -> int:
    if 0 <= index < len(RANK_COLORS):
        return RANK_COLORS[index]
    return OVERVIEW_COLOR


_DISCORD_CDN_HOSTS = frozenset({
    "cdn.discordapp.com",
    "media.discordapp.net",
    "images-ext-1.discordapp.net",
    "images-ext-2.discordapp.net",
})


def _is_discord_cdn_url(url: str) -> bool:
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https"):
        return False
    host = (parsed.hostname or "").lower()
    return host in _DISCORD_CDN_HOSTS


async def _download_image_bytes(url: str, session: aiohttp.ClientSession) -> Optional[tuple[bytes, str]]:
    """Downloads an image URL completely into memory (up to _MAX_THUMB_DOWNLOAD_BYTES) and returns (bytes, ext)."""
    try:
        async with session.get(url, timeout=aiohttp.ClientTimeout(total=15)) as resp:
            if resp.status != 200:
                return None
            content_length = resp.headers.get("Content-Length")
            if content_length and content_length.isdigit() and int(content_length) > _MAX_THUMB_DOWNLOAD_BYTES:
                return None

            ctype = (resp.headers.get("Content-Type") or "").lower()
            buf = bytearray()
            async for chunk in resp.content.iter_chunked(65536):
                buf.extend(chunk)
                if len(buf) > _MAX_THUMB_DOWNLOAD_BYTES:
                    return None
            if not buf:
                return None

            ext = os.path.splitext(urlparse(url).path.lower())[1]
            if ext not in IMAGE_EXTENSIONS:
                if "png" in ctype:
                    ext = ".png"
                elif "gif" in ctype:
                    ext = ".gif"
                elif "webp" in ctype:
                    ext = ".webp"
                else:
                    ext = ".jpg"
            return bytes(buf), ext
    except Exception:
        return None


async def _extract_video_frame_bytes(video_url: str) -> Optional[bytes]:
    """
    Uses ffmpeg to grab a single small JPEG thumbnail frame from a video URL.
    Returns JPEG bytes or None if extraction fails.
    """
    fd, out_path = tempfile.mkstemp(prefix="membedder_thumb_", suffix=".jpg")
    os.close(fd)
    try:
        for seek_time in ("00:00:00.5", "00:00:00"):
            try:
                proc = await asyncio.create_subprocess_exec(
                    "ffmpeg",
                    "-y",
                    "-hide_banner",
                    "-loglevel",
                    "error",
                    "-ss",
                    seek_time,
                    "-i",
                    video_url,
                    "-frames:v",
                    "1",
                    "-vf",
                    "scale='min(320,iw)':-2",
                    "-q:v",
                    "4",
                    out_path,
                    stdout=asyncio.subprocess.DEVNULL,
                    stderr=asyncio.subprocess.DEVNULL,
                )
                await asyncio.wait_for(proc.communicate(), timeout=15.0)
            except (FileNotFoundError, asyncio.TimeoutError, Exception):
                try:
                    proc.kill()  # type: ignore[name-defined]
                except Exception:
                    pass
                continue

            if os.path.exists(out_path) and os.path.getsize(out_path) > 0:
                with open(out_path, "rb") as f:
                    return f.read()
        return None
    finally:
        if os.path.exists(out_path):
            try:
                os.remove(out_path)
            except Exception:
                pass


def build_summary_embeds(
    summary: YearlySummary,
    thumbnail_overrides: Optional[dict[int, str]] = None,
) -> list[discord.Embed]:
    """
    Builds a multi-embed Discord recap layout (up to 7 embeds for Top 3, well within
    Discord's 10-embed-per-message limit):
      - Embed 1: Overview + Top N Emojis + Top N Most Active Channels (posts + reactions)
      - Embeds 2..(1+N): One compact card per Top N Most Reacted Media with small thumbnail & author avatar
      - Next N embeds: One compact card per Top N Most Active Reactors with user avatar alongside username
    """
    overrides = thumbnail_overrides or {}
    embeds: list[discord.Embed] = []

    # 1. Overview + Top Emojis + Top Channels
    overview = discord.Embed(
        title=f"📊 {summary.year} Media Recap",
        description=(
            f"**Scope:** {summary.scope_label}\n"
            f"**Media posts:** {summary.media_posts_count:,} "
            f"({summary.paired_posts_count:,} via Membedder)\n"
            f"**Total reactions:** {summary.total_reactions:,}"
            + (
                f" ({summary.deduplicated_overlaps:,} duplicate orig+bot merged)"
                if summary.deduplicated_overlaps > 0
                else ""
            )
        ),
        color=OVERVIEW_COLOR,
    )

    if summary.top_emojis:
        emoji_lines = [
            f"{_rank_prefix(idx)} {item.emoji.discord} — **{item.count:,}** use{'s' if item.count != 1 else ''}"
            for idx, item in enumerate(summary.top_emojis)
        ]
        emoji_val = "\n".join(emoji_lines)
    else:
        emoji_val = "No reactions found."

    overview.add_field(
        name=f"🎭 Top {summary.top_n} Most Used Reaction Emojis",
        value=emoji_val[:1024],
        inline=False,
    )

    if summary.top_channels:
        channel_lines = [
            f"{_rank_prefix(idx)} <#{ch.channel_id}> — **{ch.activity_score:,}** "
            f"(**{ch.media_posts:,}** post{'s' if ch.media_posts != 1 else ''} + "
            f"**{ch.reactions:,}** reaction{'s' if ch.reactions != 1 else ''})"
            for idx, ch in enumerate(summary.top_channels)
        ]
        channel_val = "\n".join(channel_lines)
    else:
        channel_val = "No active channels found."

    overview.add_field(
        name=f"📣 Top {summary.top_n} Most Active Channels (posts + reactions)",
        value=channel_val[:1024],
        inline=False,
    )

    if not summary.top_media:
        overview.add_field(
            name=f"🏆 Top {summary.top_n} Most Reacted Media",
            value="No reacted media posts found in this period.",
            inline=False,
        )

    if not summary.top_users:
        overview.add_field(
            name=f"⚡ Top {summary.top_n} Most Active Reactors",
            value="No reactors found.",
            inline=False,
        )

    embeds.append(overview)

    # 2. Top N Most Reacted Media (individual compact cards with small thumbnail + author avatar)
    for idx, post in enumerate(summary.top_media):
        medal = _rank_prefix(idx)
        date_str = post.created_at.strftime("%Y-%m-%d")
        emoji_str = " ".join(
            f"{einfo.discord}×{cnt}" for einfo, cnt in post.emoji_breakdown[:5]
        )
        links = f"[Jump to post]({post.jump_url})"
        if post.bot_jump_url:
            links += f" · [Membedder reply]({post.bot_jump_url})"
        snippet = _truncate_inline(post.preview, max_len=110)
        snippet = snippet.replace("[", "\\[").replace("]", "\\]")

        desc_lines = [
            f"**{post.reaction_count:,}** reaction{'s' if post.reaction_count != 1 else ''} "
            f"({post.unique_reactor_count:,} user{'s' if post.unique_reactor_count != 1 else ''}) "
            f"· <#{post.channel_id}> · `{date_str}`",
            links + (f" · {emoji_str}" if emoji_str else ""),
        ]
        if snippet and snippet != "(media)":
            desc_lines.append(f"*{snippet}*")

        media_embed = discord.Embed(
            description="\n".join(desc_lines),
            color=_rank_color(idx),
        )
        media_embed.set_author(
            name=f"{medal} #{idx + 1} Most Reacted Media — {post.author_name}",
            url=post.jump_url or None,
            icon_url=post.author_avatar_url or None,
        )

        thumb_url = overrides.get(post.original_message_id, post.thumbnail_url)
        if thumb_url:
            media_embed.set_thumbnail(url=thumb_url)

        embeds.append(media_embed)

    # 3. Top N Most Active Reactors (individual compact cards with user avatar alongside username)
    for idx, user in enumerate(summary.top_users):
        medal = _rank_prefix(idx)
        user_embed = discord.Embed(
            description=(
                f"<@{user.user_id}> — **{user.reaction_count:,}** "
                f"reaction{'s' if user.reaction_count != 1 else ''} "
                f"across **{user.posts_reacted:,}** post{'s' if user.posts_reacted != 1 else ''}"
            ),
            color=_rank_color(idx),
        )
        user_embed.set_author(
            name=f"{medal} #{idx + 1} Most Active Reactor — {user.display_name}",
            icon_url=user.avatar_url or None,
        )
        embeds.append(user_embed)

    embeds[-1].set_footer(text=SUMMARY_FOOTER_TEXT)
    return embeds


def build_summary_embed(summary: YearlySummary) -> discord.Embed:
    """Backward-compatible helper returning the primary overview embed."""
    return build_summary_embeds(summary)[0]


async def prepare_summary_payload(
    summary: YearlySummary,
) -> tuple[list[discord.Embed], list[discord.File]]:
    """
    Prepares `(embeds, files)` for sending to Discord:
    - Downloads Discord-CDN thumbnails for Top N media posts as permanent `attachment://`
      files so they never expire after 24 hours.
    - Extracts a small JPEG frame via ffmpeg for video-only Top N media posts.
    """
    thumbnail_overrides: dict[int, str] = {}
    files: list[discord.File] = []

    if summary.top_media:
        async with aiohttp.ClientSession() as session:
            for idx, post in enumerate(summary.top_media, start=1):
                if post.thumbnail_url:
                    if _is_discord_cdn_url(post.thumbnail_url):
                        downloaded = await _download_image_bytes(post.thumbnail_url, session)
                        if downloaded is not None:
                            data, ext = downloaded
                            fname = f"thumb_{idx}{ext}"
                            files.append(discord.File(io.BytesIO(data), filename=fname))
                            thumbnail_overrides[post.original_message_id] = f"attachment://{fname}"
                            continue
                    thumbnail_overrides[post.original_message_id] = post.thumbnail_url
                elif post.video_url:
                    frame_bytes = await _extract_video_frame_bytes(post.video_url)
                    if frame_bytes:
                        fname = f"thumb_{idx}.jpg"
                        files.append(discord.File(io.BytesIO(frame_bytes), filename=fname))
                        thumbnail_overrides[post.original_message_id] = f"attachment://{fname}"

    embeds = build_summary_embeds(summary, thumbnail_overrides=thumbnail_overrides)
    return embeds, files


def format_summary_text(summary: YearlySummary) -> str:
    """Formats a YearlySummary as clean plain text for CLI output."""
    lines = [
        f"=== {summary.year} Discord Media Summary ===",
        f"Scope: {summary.scope_label}",
        f"Channels scanned: {summary.channels_scanned} | Messages scanned: {summary.messages_scanned:,}",
        f"Media posts: {summary.media_posts_count:,} ({summary.paired_posts_count:,} paired with Membedder)",
        f"Total reactions (deduplicated): {summary.total_reactions:,} "
        f"(overlaps merged: {summary.deduplicated_overlaps:,})",
        "",
        f"1. Top {summary.top_n} Most Reacted Media:",
    ]

    if summary.top_media:
        for idx, post in enumerate(summary.top_media, start=1):
            date_str = post.created_at.strftime("%Y-%m-%d")
            emoji_str = ", ".join(f"{e.plain} x{c}" for e, c in post.emoji_breakdown[:5])
            pair_note = (
                f" [orig: {post.orig_raw_reactions}, bot: {post.bot_raw_reactions}]"
                if post.is_paired
                else ""
            )
            lines.append(
                f"  #{idx} — {post.reaction_count} reactions ({post.unique_reactor_count} users){pair_note} "
                f"| by {post.author_name} in #{post.channel_name} on {date_str}"
            )
            if post.preview:
                lines.append(f"       Preview: {post.preview}")
            if emoji_str:
                lines.append(f"       Emojis:  {emoji_str}")
            lines.append(f"       Link:    {post.jump_url}")
    else:
        lines.append("  (none)")

    lines.append("")
    lines.append(f"2. Top {summary.top_n} Most Used Reaction Emojis:")
    if summary.top_emojis:
        for idx, item in enumerate(summary.top_emojis, start=1):
            lines.append(f"  #{idx} — {item.emoji.plain} ({item.count:,} uses)")
    else:
        lines.append("  (none)")

    lines.append("")
    lines.append(f"3. Top {summary.top_n} Users Who Reacted the Most:")
    if summary.top_users:
        for idx, user in enumerate(summary.top_users, start=1):
            lines.append(
                f"  #{idx} — {user.display_name} (ID: {user.user_id}): "
                f"{user.reaction_count:,} reactions across {user.posts_reacted:,} posts"
            )
    else:
        lines.append("  (none)")

    lines.append("")
    lines.append(f"4. Top {summary.top_n} Most Active Channels (posts + reactions):")
    if summary.top_channels:
        for idx, ch in enumerate(summary.top_channels, start=1):
            lines.append(
                f"  #{idx} — #{ch.channel_name}: {ch.activity_score:,} total "
                f"({ch.media_posts:,} posts + {ch.reactions:,} reactions)"
            )
    else:
        lines.append("  (none)")

    return "\n".join(lines)
