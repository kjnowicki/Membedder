import os
import re
import shutil
import asyncio
import subprocess
from urllib.parse import urlparse
import discord
from discord.ext import commands, tasks
from dotenv import load_dotenv

# Import platform handlers
from sites.instagram import handle_instagram
from sites.x import handle_x
from sites.reddit import handle_reddit
from sites.facebook import handle_facebook
from carousel import (
    ExpandCarouselButton,
    build_single_slide_payload,
    create_expand_view,
)
from config import (
    is_registered_admin,
    get_tracking_hours,
    get_tracking_seconds,
    set_tracking_hours,
    reset_tracking_hours,
    parse_duration_to_hours,
    format_tracking_duration,
)
from tracker import EmbedTracker
from summary import (
    build_status_view,
    collect_yearly_summary,
    discover_channel_threads,
    parse_summary_args,
    prepare_summary_payload,
)

load_dotenv(override=False)

tracker = EmbedTracker()
ExpandCarouselButton.bind_tracker(tracker)


class MembedderBot(commands.Bot):
    async def setup_hook(self):
        self.add_dynamic_items(ExpandCarouselButton)
        if not cleanup_expired_embeds.is_running():
            cleanup_expired_embeds.start()


intents = discord.Intents.default()
intents.message_content = True
bot = MembedderBot(command_prefix="!", intents=intents)

URL_REGEX = r'(https?://(?:www\.|m\.)?(?:instagram\.com|x\.com|twitter\.com|reddit\.com|old\.reddit\.com|v\.redd\.it|facebook\.com|fb\.watch)/[^\s<>]+)'

_INSTAGRAM_HOSTS = frozenset({
    "instagram.com",
    "www.instagram.com",
    "m.instagram.com",
})
_X_HOSTS = frozenset({
    "x.com",
    "www.x.com",
    "m.x.com",
    "twitter.com",
    "www.twitter.com",
    "m.twitter.com",
})
_REDDIT_HOSTS = frozenset({
    "reddit.com",
    "www.reddit.com",
    "m.reddit.com",
    "old.reddit.com",
    "www.old.reddit.com",
    "m.old.reddit.com",
    "v.redd.it",
    "www.v.redd.it",
    "m.v.redd.it",
})
_FACEBOOK_HOSTS = frozenset({
    "facebook.com",
    "www.facebook.com",
    "m.facebook.com",
    "fb.watch",
    "www.fb.watch",
    "m.fb.watch",
})


def get_url_platform(url: str):
    """Returns the canonical platform name for a supported media URL, or None."""
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https"):
        return None
    hostname = (parsed.hostname or "").lower()
    if hostname in _INSTAGRAM_HOSTS:
        return "instagram"
    if hostname in _X_HOSTS:
        return "x"
    if hostname in _REDDIT_HOSTS:
        return "reddit"
    if hostname in _FACEBOOK_HOSTS:
        return "facebook"
    return None


def truncate_text(text, max_chars=200, max_lines=3):
    if not text:
        return ""
    lines = text.splitlines()
    if len(lines) > max_lines:
        truncated = "\n".join(lines[:max_lines])
        if not truncated.endswith("[...]"):
            text = truncated + "\n[...]"
        else:
            text = truncated

    if len(text) > max_chars:
        text = text[:max_chars - 6].rstrip()
        text += " [...]"
    return text


async def compress_video(input_path, output_path, target_size_mb=24):
    target_size_bytes = target_size_mb * 1024 * 1024

    cmd_probe = f'ffprobe -v error -show_entries format=duration -of default=noprint_wrappers=1:nokey=1 "{input_path}"'
    probe_output = subprocess.check_output(cmd_probe, shell=True).decode('utf-8').strip()
    duration = float(probe_output)

    total_bitrate = (target_size_bytes * 8) / duration
    audio_bitrate = 128000  # 128 kbps
    video_bitrate = total_bitrate - audio_bitrate
    if video_bitrate < 100000:
        video_bitrate = 100000

    ffmpeg_pass1 = (
        f'ffmpeg -y -i "{input_path}" -c:v libx264 -b:v {int(video_bitrate)} '
        f'-pass 1 -an -f null NULL'
    )
    ffmpeg_pass2 = (
        f'ffmpeg -y -i "{input_path}" -c:v libx264 -b:v {int(video_bitrate)} '
        f'-pass 2 -c:a aac -b:a {audio_bitrate} "{output_path}"'
    )

    p1 = await asyncio.create_subprocess_shell(ffmpeg_pass1, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    await p1.communicate()
    p2 = await asyncio.create_subprocess_shell(ffmpeg_pass2, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    await p2.communicate()

    for log_file in os.listdir('.'):
        if log_file.startswith('ffmpeg2pass'):
            os.remove(log_file)


async def prepare_media_file(filepath, height_hint=None):
    """
    Validates a downloaded media file against Discord upload size limits.
    Compresses .mp4 videos between 9MB and 100MB, and flags videos >100MB.
    Returns (final_filepath_or_None, exceeded_limit, height).
    """
    if not filepath or not os.path.exists(filepath):
        return None, False, height_hint

    file_size = os.path.getsize(filepath)
    max_discord_size = 9 * 1024 * 1024
    final_filepath = filepath
    height = height_hint

    if filepath.lower().endswith('.mp4') and file_size > max_discord_size:
        if file_size <= 100 * 1024 * 1024:
            compressed_filename = filepath.replace(".mp4", "_compressed.mp4")
            await compress_video(filepath, compressed_filename, target_size_mb=9)
            if os.path.exists(compressed_filename):
                os.remove(filepath)
                final_filepath = compressed_filename
        else:
            if not height:
                try:
                    cmd_probe = f'ffprobe -v error -select_streams v:0 -show_entries stream=height -of default=noprint_wrappers=1:nokey=1 "{filepath}"'
                    probe_output = subprocess.check_output(cmd_probe, shell=True).decode('utf-8').strip()
                    if probe_output.isdigit():
                        height = int(probe_output)
                except Exception as e:
                    print(f"Error probing height for large file {filepath}: {e}")
            return None, True, height

    return final_filepath, False, height


async def resolve_channel(channel_id):
    channel = bot.get_channel(channel_id)
    if channel is None:
        try:
            channel = await bot.fetch_channel(channel_id)
        except Exception:
            return None
    return channel


async def expire_tracked_embeds():
    """
    Processes all tracked embeds whose tracking window has ended:
    removes the expand button (if unexpanded) and cleans up predownloaded images.
    """
    expired_entries = tracker.pop_expired()
    for entry in expired_entries:
        orig_id = entry.get('original_message_id')
        ExpandCarouselButton._locks.pop(orig_id, None)

        if entry.get('carousel'):
            channel = await resolve_channel(entry['channel_id'])
            if channel is not None:
                for bot_msg_id in entry.get('bot_message_ids', []):
                    try:
                        await channel.get_partial_message(bot_msg_id).edit(view=None)
                    except (discord.NotFound, discord.Forbidden, discord.HTTPException):
                        pass
            EmbedTracker.cleanup_carousel_dir(entry)


async def handle_deleted_message_ids(channel_id, message_ids):
    """
    When a tracked original message is deleted, deletes the bot's embedding
    message(s) and cleans up any predownloaded carousel images.
    """
    channel = None
    for msg_id in message_ids:
        entry = tracker.pop_by_original_message(msg_id)
        if entry is not None:
            ExpandCarouselButton._locks.pop(msg_id, None)
            if channel is None:
                channel = await resolve_channel(entry.get('channel_id', channel_id))
            if channel is not None:
                for bot_msg_id in entry.get('bot_message_ids', []):
                    try:
                        await channel.get_partial_message(bot_msg_id).delete()
                    except (discord.NotFound, discord.Forbidden, discord.HTTPException):
                        pass
            EmbedTracker.cleanup_carousel_dir(entry)
        else:
            tracker.remove_bot_message_id(msg_id)


@tasks.loop(seconds=30)
async def cleanup_expired_embeds():
    try:
        await expire_tracked_embeds()
    except Exception as e:
        print(f"[TRACKER] Error during expiry sweep: {e}")


@cleanup_expired_embeds.before_loop
async def before_cleanup_expired_embeds():
    await bot.wait_until_ready()


@bot.event
async def on_ready():
    print(f'Logged in as {bot.user.name} ({bot.user.id})')
    if not os.path.exists('temp'):
        os.makedirs('temp')

    await expire_tracked_embeds()

    # Remove only orphaned carousel_* temp folders not referenced by active tracked embeds
    active_dirs = tracker.active_carousel_dirs()
    for entry in os.listdir('temp'):
        if entry.startswith('carousel_'):
            full_path = os.path.abspath(os.path.join('temp', entry))
            if full_path not in active_dirs:
                shutil.rmtree(full_path, ignore_errors=True)


@bot.event
async def on_raw_message_delete(payload: discord.RawMessageDeleteEvent):
    await handle_deleted_message_ids(payload.channel_id, [payload.message_id])


@bot.event
async def on_raw_bulk_message_delete(payload: discord.RawBulkMessageDeleteEvent):
    await handle_deleted_message_ids(payload.channel_id, list(payload.message_ids))


@bot.event
async def on_message(message):
    if message.author == bot.user:
        return
    match = re.search(URL_REGEX, message.content)
    if match:
        url = match.group(0)
        platform = get_url_platform(url)

        async with message.channel.typing():
            try:
                res = None
                if platform == "instagram":
                    res = await handle_instagram(url, 'temp')
                elif platform == "x":
                    res = await handle_x(url, 'temp')
                elif platform == "reddit":
                    res = await handle_reddit(url, 'temp')
                elif platform == "facebook":
                    res = await handle_facebook(url, 'temp')

                if res:
                    if res.get('error'):
                        print(f"Error handling URL {url}: {res['error']}")

                    # Multi-slide post (e.g. Instagram carousel):
                    # Predownload all slides, post only the starting slide (img_index) with an
                    # author-only button to expand into Option 3 (native Discord gallery).
                    raw_slides = res.get('slides')
                    if raw_slides and len(raw_slides) > 1:
                        raw_start_index = res.get('start_index', 0)
                        processed_slides = []
                        adjusted_start_index = 0
                        for idx, slide in enumerate(raw_slides):
                            final_path, slide_exceeded, slide_height = await prepare_media_file(
                                slide.get('path'),
                                height_hint=slide.get('height'),
                            )
                            entry = None
                            if slide_exceeded:
                                if slide.get('path') and os.path.exists(slide['path']):
                                    try:
                                        os.remove(slide['path'])
                                    except Exception:
                                        pass
                                entry = {
                                    'path': None,
                                    'is_video': True,
                                    'exceeded_limit': True,
                                    'thumbnail': slide.get('thumbnail'),
                                    'height': slide_height,
                                }
                            elif final_path:
                                entry = {
                                    'path': final_path,
                                    'is_video': bool(slide.get('is_video')),
                                    'exceeded_limit': False,
                                    'thumbnail': slide.get('thumbnail'),
                                    'height': slide_height,
                                }
                            if entry is not None:
                                if idx == raw_start_index:
                                    adjusted_start_index = len(processed_slides)
                                elif idx < raw_start_index:
                                    adjusted_start_index = len(processed_slides)
                                processed_slides.append(entry)

                        carousel_dir = res.get('carousel_dir')
                        if processed_slides:
                            raw_desc = res.get('description') or res.get('title') or ""
                            cleaned_desc = truncate_text(raw_desc)
                            uploader = res.get('uploader')
                            uploader_id = res.get('uploader_id')
                            author_name = uploader or uploader_id or "Instagram User"
                            if uploader and uploader_id and uploader.lower() != uploader_id.lower():
                                author_name = f"{uploader} (@{uploader_id})"
                            post_url = res.get('webpage_url') or url

                            embed, initial_files = build_single_slide_payload(
                                slides=processed_slides,
                                start_index=adjusted_start_index,
                                author_name=author_name,
                                post_url=post_url,
                                description=cleaned_desc,
                                color=0xE1306C,
                            )
                            view = (
                                create_expand_view(message.id, len(processed_slides))
                                if len(processed_slides) > 1
                                else None
                            )
                            try:
                                if view is not None:
                                    sent_msg = await message.reply(
                                        embed=embed,
                                        files=initial_files,
                                        view=view,
                                        mention_author=False,
                                    )
                                else:
                                    sent_msg = await message.reply(
                                        embed=embed,
                                        files=initial_files,
                                        mention_author=False,
                                    )
                            except Exception:
                                if carousel_dir and os.path.exists(carousel_dir):
                                    shutil.rmtree(carousel_dir, ignore_errors=True)
                                raise
                            finally:
                                for f in initial_files:
                                    try:
                                        f.close()
                                    except Exception:
                                        pass

                            carousel_meta = None
                            if view is not None:
                                carousel_meta = {
                                    'carousel_dir': carousel_dir,
                                    'slides': processed_slides,
                                    'start_index': adjusted_start_index,
                                    'author_name': author_name,
                                    'post_url': post_url,
                                    'description': cleaned_desc,
                                    'color': 0xE1306C,
                                }
                            elif carousel_dir and os.path.exists(carousel_dir):
                                shutil.rmtree(carousel_dir, ignore_errors=True)

                            tracker.register(
                                original_message_id=message.id,
                                channel_id=message.channel.id,
                                guild_id=message.guild.id if message.guild else None,
                                author_id=message.author.id,
                                bot_message_ids=[sent_msg.id],
                                ttl_seconds=get_tracking_seconds(),
                                carousel=carousel_meta,
                            )

                            await message.edit(suppress=True)
                        else:
                            if carousel_dir and os.path.exists(carousel_dir):
                                shutil.rmtree(carousel_dir, ignore_errors=True)
                            print(f"No valid carousel slides found for URL: {url}")
                    else:
                        exceeded_limit = False
                        files_to_upload = []
                        for filepath in res.get('files', []):
                            final_filepath, file_exceeded, probed_height = await prepare_media_file(
                                filepath,
                                height_hint=res.get('height'),
                            )
                            if file_exceeded:
                                exceeded_limit = True
                                if probed_height and not res.get('height'):
                                    res['height'] = probed_height
                                continue
                            if final_filepath:
                                files_to_upload.append(final_filepath)

                        if files_to_upload or exceeded_limit:
                            discord_files = [discord.File(f) for f in files_to_upload]
                            sent_msg = None

                            # Custom layout for X/Twitter posts
                            if platform == "x":
                                raw_desc = res.get('description') or res.get('title') or ""
                                # Remove trailing t.co short links if they are at the end
                                cleaned_desc = re.sub(r'\s*https://t\.co/\w+\s*$', '', raw_desc)
                                cleaned_desc = truncate_text(cleaned_desc)

                                embed = discord.Embed(
                                    description=cleaned_desc,
                                    color=0x1DA1F2  # X / Twitter blue color
                                )

                                uploader = res.get('uploader')
                                uploader_id = res.get('uploader_id')
                                author_name = uploader or uploader_id or "X User"
                                if uploader and uploader_id and uploader.lower() != uploader_id.lower():
                                    author_name = f"{uploader} (@{uploader_id})"

                                post_url = res.get('webpage_url') or url
                                embed.set_author(name=author_name, url=post_url)

                                if exceeded_limit:
                                    thumbnail_url = res.get('thumbnail')
                                    if thumbnail_url:
                                        embed.set_image(url=thumbnail_url)
                                    height = res.get('height')
                                    footer_text = "Video exceeded 100MB, view it at original link"
                                    if height:
                                        footer_text += f" ({height}px)"
                                    embed.set_footer(text=footer_text)

                                sent_msg = await message.reply(embed=embed, files=discord_files, mention_author=False)
                            elif platform == "reddit":
                                raw_desc = res.get('title') or ""
                                cleaned_desc = truncate_text(raw_desc)

                                embed = discord.Embed(
                                    description=cleaned_desc,
                                    color=0xFF4500  # Reddit Orangered color
                                )

                                subreddit = res.get('subreddit') or "r/reddit"
                                post_url = res.get('webpage_url') or url
                                embed.set_author(name=subreddit, url=post_url)

                                if exceeded_limit:
                                    thumbnail_url = res.get('thumbnail')
                                    if thumbnail_url:
                                        embed.set_image(url=thumbnail_url)
                                    height = res.get('height')
                                    footer_text = "Video exceeded 100MB, view it at original link"
                                    if height:
                                        footer_text += f" ({height}px)"
                                    embed.set_footer(text=footer_text)

                                sent_msg = await message.reply(embed=embed, files=discord_files, mention_author=False)
                            elif platform == "instagram":
                                raw_desc = res.get('description') or res.get('title') or ""
                                cleaned_desc = truncate_text(raw_desc)

                                embed = discord.Embed(
                                    description=cleaned_desc,
                                    color=0xE1306C  # Instagram Cherry Pink color
                                )

                                uploader = res.get('uploader')
                                uploader_id = res.get('uploader_id')
                                author_name = uploader or uploader_id or "Instagram User"
                                if uploader and uploader_id and uploader.lower() != uploader_id.lower():
                                    author_name = f"{uploader} (@{uploader_id})"

                                post_url = res.get('webpage_url') or url
                                embed.set_author(name=author_name, url=post_url)

                                if exceeded_limit:
                                    thumbnail_url = res.get('thumbnail')
                                    if thumbnail_url:
                                        embed.set_image(url=thumbnail_url)
                                    height = res.get('height')
                                    footer_text = "Video exceeded 100MB, view it at original link"
                                    if height:
                                        footer_text += f" ({height}px)"
                                    embed.set_footer(text=footer_text)
                                elif len(files_to_upload) == 1 and files_to_upload[0].lower().endswith(('.jpg', '.jpeg', '.png', '.webp', '.gif')):
                                    img_name = os.path.basename(files_to_upload[0])
                                    embed.set_image(url=f"attachment://{img_name}")

                                sent_msg = await message.reply(embed=embed, files=discord_files, mention_author=False)
                            elif platform == "facebook":
                                raw_desc = res.get('description') or res.get('title') or ""
                                cleaned_desc = truncate_text(raw_desc)

                                embed = discord.Embed(
                                    description=cleaned_desc,
                                    color=0x1877F2  # Facebook Blue color
                                )

                                uploader = res.get('uploader')
                                uploader_id = res.get('uploader_id')
                                author_name = uploader or uploader_id or "Facebook User"
                                if uploader and uploader_id and uploader.lower() != uploader_id.lower():
                                    author_name = f"{uploader} (@{uploader_id})"

                                post_url = res.get('webpage_url') or url
                                embed.set_author(name=author_name, url=post_url)

                                if exceeded_limit:
                                    thumbnail_url = res.get('thumbnail')
                                    if thumbnail_url:
                                        embed.set_image(url=thumbnail_url)
                                    height = res.get('height')
                                    footer_text = "Video exceeded 100MB, view it at original link"
                                    if height:
                                        footer_text += f" ({height}px)"
                                    embed.set_footer(text=footer_text)

                                sent_msg = await message.reply(embed=embed, files=discord_files, mention_author=False)
                            else:
                                if exceeded_limit:
                                    embed = discord.Embed(
                                        title=res.get('title') or "Video",
                                        url=res.get('webpage_url') or url
                                    )
                                    thumbnail_url = res.get('thumbnail')
                                    if thumbnail_url:
                                        embed.set_image(url=thumbnail_url)
                                    height = res.get('height')
                                    footer_text = "Video exceeded 100MB, view it at original link"
                                    if height:
                                        footer_text += f" ({height}px)"
                                    embed.set_footer(text=footer_text)
                                    sent_msg = await message.reply(embed=embed, mention_author=False)
                                else:
                                    content = res.get('title')
                                    sent_msg = await message.reply(content=content, files=discord_files, mention_author=False)

                            if sent_msg is not None:
                                tracker.register(
                                    original_message_id=message.id,
                                    channel_id=message.channel.id,
                                    guild_id=message.guild.id if message.guild else None,
                                    author_id=message.author.id,
                                    bot_message_ids=[sent_msg.id],
                                    ttl_seconds=get_tracking_seconds(),
                                )

                            await message.edit(suppress=True)
                            for f in res.get('files', []):
                                if os.path.exists(f):
                                    try:
                                        os.remove(f)
                                    except Exception:
                                        pass
                            for f in files_to_upload:
                                if os.path.exists(f):
                                    try:
                                        os.remove(f)
                                    except Exception:
                                        pass
                        else:
                            print(f"No files were extracted/found for URL: {url}")

            except Exception as e:
                print(f"General error: {e}")
            await message.clear_reactions()
    await bot.process_commands(message)


def registered_admin_only():
    async def predicate(ctx):
        return is_registered_admin(ctx.author.id)
    return commands.check(predicate)


@bot.group(name="tracking", invoke_without_command=True)
@registered_admin_only()
async def tracking_cmd(ctx):
    """Shows current embed tracking configuration and stats (registered admins only)."""
    hours = get_tracking_hours()
    total, expandable = tracker.stats()
    await ctx.reply(
        f"Embed tracking window: **{format_tracking_duration(hours)}**\n"
        f"Currently tracked embeds: **{total}** (expandable carousels: **{expandable}**)\n"
        "Commands: `!tracking set <duration>` (e.g. `24`, `12h`, `30m`, `2d`) | `!tracking reset`",
        mention_author=False,
    )


@tracking_cmd.command(name="status")
@registered_admin_only()
async def tracking_status(ctx):
    """Alias for !tracking."""
    await tracking_cmd.callback(ctx)


@tracking_cmd.command(name="set")
@registered_admin_only()
async def tracking_set(ctx, duration: str):
    """Sets the embed tracking duration (registered admins only)."""
    try:
        hours = parse_duration_to_hours(duration)
    except ValueError:
        await ctx.reply(
            "Invalid duration. Provide hours as a number or with a unit (`s`, `m`, `h`, `d`), e.g. `!tracking set 24`, `!tracking set 12h`, `!tracking set 30m`.",
            mention_author=False,
        )
        return

    set_tracking_hours(hours)
    tracker.update_all_expirations(hours * 3600.0)
    await expire_tracked_embeds()
    await ctx.reply(
        f"Embed tracking window updated to **{format_tracking_duration(hours)}**.",
        mention_author=False,
    )


@tracking_cmd.command(name="reset")
@registered_admin_only()
async def tracking_reset(ctx):
    """Resets the embed tracking duration back to 24 hours (registered admins only)."""
    hours = reset_tracking_hours()
    tracker.update_all_expirations(hours * 3600.0)
    await expire_tracked_embeds()
    await ctx.reply(
        f"Embed tracking window reset to default (**{format_tracking_duration(hours)}**).",
        mention_author=False,
    )


@tracking_cmd.error
@tracking_status.error
@tracking_set.error
@tracking_reset.error
async def tracking_cmd_error(ctx, error):
    if isinstance(error, commands.CheckFailure):
        await ctx.reply(
            "Only registered bot admins (configured via `ADMIN_USER_IDS` in `.env`) can use this command.",
            mention_author=False,
        )
    elif isinstance(error, commands.MissingRequiredArgument):
        await ctx.reply(
            "Please specify a duration, e.g. `!tracking set 24`, `!tracking set 12h`, or `!tracking set 30m`.",
            mention_author=False,
        )
    else:
        print(f"[TRACKING CMD] Error: {error}")


_summary_locks = {}


@bot.command(name="summary")
@registered_admin_only()
async def summary_cmd(ctx, *args: str):
    """
    Summarizes a calendar year of shared media reactions (Top 3s) for this channel,
    a mentioned channel, or all readable channels in the server (registered admins only).
    """
    if len(args) == 1 and args[0].lower() in ("help", "-h", "--help"):
        await ctx.reply(
            "**Media Summary Usage** (registered admins only):\n"
            "• `!summary` — current year, current channel (threads count toward Top 3 Threads & user stats)\n"
            "• `!summary -r` — also include thread posts in Top 3 Most Reacted Media\n"
            "• `!summary 2025` — specific year, current channel\n"
            "• `!summary all` or `!summary 2025 all -r` — all readable channels & threads in this server\n"
            "• `!summary #channel` or `!summary 2025 #channel -r` — a specific channel, thread, or forum",
            mention_author=False,
        )
        return

    try:
        year, scan_all, explicit_channel_id, include_thread_posts = parse_summary_args(list(args))
    except ValueError as e:
        await ctx.reply(
            f"{e}\nExamples: `!summary`, `!summary -r`, `!summary 2025`, `!summary all`, `!summary 2025 #memes -r`.",
            mention_author=False,
        )
        return

    channels = []
    thread_parents = []
    if scan_all:
        if ctx.guild is None:
            await ctx.reply(
                "`!summary all` can only be used inside a server.",
                mention_author=False,
            )
            return
        me = ctx.guild.me
        for ch in ctx.guild.text_channels:
            if me is not None:
                perms = ch.permissions_for(me)
                if not (perms.view_channel and perms.read_message_history):
                    continue
            channels.append(ch)
            thread_parents.append(ch)
        for forum in getattr(ctx.guild, "forums", None) or ():
            if me is not None:
                perms = forum.permissions_for(me)
                if not (perms.view_channel and perms.read_message_history):
                    continue
            thread_parents.append(forum)
        if not channels and not thread_parents:
            await ctx.reply(
                "I don't have permission to read message history in any channels in this server.",
                mention_author=False,
            )
            return
        scope_label = f"All readable channels in {ctx.guild.name} ({len(channels)} channels)"
    elif explicit_channel_id is not None:
        target = None
        if ctx.guild is not None:
            target = ctx.guild.get_channel_or_thread(explicit_channel_id)
        if target is None:
            fetched = await resolve_channel(explicit_channel_id)
            fetched_guild = getattr(fetched, "guild", None) if fetched is not None else None
            if fetched is not None and (
                ctx.guild is None
                or (fetched_guild is not None and fetched_guild.id == ctx.guild.id)
            ):
                target = fetched
        can_read_history = target is not None and hasattr(target, "history")
        can_read_threads = target is not None and hasattr(target, "archived_threads")
        if target is None or (not can_read_history and not can_read_threads):
            await ctx.reply(
                "Could not find that text channel, thread, or forum in this server.",
                mention_author=False,
            )
            return
        if ctx.guild is not None and ctx.guild.me is not None:
            perms = target.permissions_for(ctx.guild.me)
            if not (perms.view_channel and perms.read_message_history):
                await ctx.reply(
                    f"I don't have permission to read message history in <#{target.id}>.",
                    mention_author=False,
                )
                return
        if can_read_history:
            channels = [target]
        if can_read_threads:
            thread_parents = [target]
        scope_label = f"#{getattr(target, 'name', target.id)}"
    else:
        if ctx.guild is not None and ctx.guild.me is not None:
            perms = ctx.channel.permissions_for(ctx.guild.me)
            if not perms.read_message_history:
                await ctx.reply(
                    "I don't have permission to read message history in this channel.",
                    mention_author=False,
                )
                return
        channels = [ctx.channel]
        if hasattr(ctx.channel, "archived_threads"):
            thread_parents = [ctx.channel]
        scope_label = f"#{getattr(ctx.channel, 'name', ctx.channel.id)}"

    lock_key = ctx.guild.id if ctx.guild is not None else ctx.channel.id
    lock = _summary_locks.setdefault(lock_key, asyncio.Lock())
    if lock.locked():
        await ctx.reply(
            "A media summary scan is already running for this server. Please wait for it to finish.",
            mention_author=False,
        )
        return

    async with lock:
        status_msg = await ctx.reply(
            view=build_status_view(f"⏳ Starting **{year}** media summary for **{scope_label}**…"),
            mention_author=False,
            allowed_mentions=discord.AllowedMentions.none(),
        )

        async def update_progress(text: str):
            try:
                await status_msg.edit(
                    view=build_status_view(f"⏳ **{year} Media Summary** — {text}"),
                    allowed_mentions=discord.AllowedMentions.none(),
                )
            except (discord.NotFound, discord.Forbidden, discord.HTTPException):
                pass

        try:
            discovered_threads = []
            if thread_parents:
                await update_progress("Discovering threads…")
                discovered_threads = await discover_channel_threads(
                    thread_parents,
                    year=year,
                    guild=ctx.guild,
                )

            result = await collect_yearly_summary(
                channels=channels,
                threads=discovered_threads,
                include_thread_posts=include_thread_posts,
                year=year,
                bot_user_id=bot.user.id if bot.user else None,
                scope_label=scope_label,
                top_n=3,
                tracker=tracker,
                progress_callback=update_progress,
            )
            await update_progress("Preparing media thumbnails…")
            payloads = await prepare_summary_payload(result)
            try:
                first_view, first_files = payloads[0]
                try:
                    await status_msg.edit(
                        view=first_view,
                        attachments=first_files,
                        allowed_mentions=discord.AllowedMentions.none(),
                    )
                except (discord.NotFound, discord.Forbidden, discord.HTTPException):
                    for f in first_files:
                        try:
                            f.reset()
                        except Exception:
                            pass
                    await ctx.reply(
                        view=first_view,
                        files=first_files,
                        mention_author=False,
                        allowed_mentions=discord.AllowedMentions.none(),
                    )
                for extra_view, extra_files in payloads[1:]:
                    await ctx.channel.send(
                        view=extra_view,
                        files=extra_files,
                        allowed_mentions=discord.AllowedMentions.none(),
                    )
            finally:
                for _, chunk_files in payloads:
                    for f in chunk_files:
                        try:
                            f.close()
                        except Exception:
                            pass
        except Exception as e:
            print(f"[SUMMARY CMD] Error: {e}")
            try:
                await status_msg.edit(
                    view=build_status_view(f"❌ Failed to generate media summary: `{e}`"),
                    allowed_mentions=discord.AllowedMentions.none(),
                )
            except Exception:
                pass


@summary_cmd.error
async def summary_cmd_error(ctx, error):
    if isinstance(error, commands.CheckFailure):
        await ctx.reply(
            "Only registered bot admins (configured via `ADMIN_USER_IDS` in `.env`) can use this command.",
            mention_author=False,
        )
    else:
        print(f"[SUMMARY CMD] Error: {error}")


if __name__ == "__main__":
    TOKEN = str(os.environ.get('DISCORD_BOT_TOKEN'))
    bot.run(TOKEN)
