#!/usr/bin/env python3
"""
Standalone CLI script to generate a yearly Discord media reaction summary.

Uses the DISCORD_BOT_TOKEN from .env (or environment) to scan one or more channels
(or an entire server), merging & deduplicating reactions across original messages
and Membedder replies, then outputs Top 3s of:
  1. Most reacted to image/media
  2. Most used reaction emoji
  3. Users that reacted the most

Examples:
  python scripts/yearly_summary.py --channel-id 123456789012345678
  python scripts/yearly_summary.py --channel-id 123456789012345678 --year 2026 --post
  python scripts/yearly_summary.py --guild-id 987654321098765432 --all-channels --year 2026
  python scripts/yearly_summary.py --channel-id 123456789012345678 --json summary_2026.json
"""

import argparse
import asyncio
import datetime
import json
import os
import sys

# Ensure repository root is importable when running `python scripts/yearly_summary.py`
REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)

import discord
from dotenv import load_dotenv

from summary import (
    collect_yearly_summary,
    format_summary_text,
    get_year_bounds,
    prepare_summary_payload,
)
from tracker import EmbedTracker


def _configure_stdio():
    """Ensures UTF-8 output on Windows consoles so Unicode emojis don't crash print()."""
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if callable(reconfigure):
            try:
                reconfigure(encoding="utf-8", errors="replace")
            except Exception:
                pass


def build_arg_parser() -> argparse.ArgumentParser:
    default_year = datetime.datetime.now(datetime.timezone.utc).year
    parser = argparse.ArgumentParser(
        description="Summarize a calendar year of shared Discord media reactions (Top 3s)."
    )
    parser.add_argument(
        "--year",
        type=int,
        default=default_year,
        help=f"Calendar year (UTC) to summarize (default: {default_year}).",
    )
    parser.add_argument(
        "--channel-id",
        type=int,
        action="append",
        dest="channel_ids",
        default=[],
        help="Discord channel ID to scan. Can be passed multiple times.",
    )
    parser.add_argument(
        "--guild-id",
        type=int,
        default=None,
        help="Discord server (guild) ID. Used with --all-channels (or alone to scan all readable text channels).",
    )
    parser.add_argument(
        "--all-channels",
        action="store_true",
        help="Scan all readable text channels in --guild-id (or across all guilds if --guild-id is omitted).",
    )
    parser.add_argument(
        "--top",
        type=int,
        default=3,
        help="Number of top entries per category (default: 3).",
    )
    parser.add_argument(
        "--bot-id",
        type=int,
        default=None,
        help="Override Membedder bot user ID for pairing (defaults to the logged-in bot user).",
    )
    parser.add_argument(
        "--post",
        action="store_true",
        help="Also post the formatted Discord embed to --post-channel-id (or the first scanned --channel-id).",
    )
    parser.add_argument(
        "--post-channel-id",
        type=int,
        default=None,
        help="Target Discord channel ID for --post.",
    )
    parser.add_argument(
        "--json",
        dest="json_path",
        default=None,
        help="Optional path to write the full summary as JSON.",
    )
    parser.add_argument(
        "--quiet",
        action="store_true",
        help="Suppress progress logs on stderr.",
    )
    return parser


async def _resolve_target_channels(client: discord.Client, args) -> tuple[list, str]:
    channels = []

    if args.channel_ids:
        seen = set()
        for cid in args.channel_ids:
            if cid in seen:
                continue
            seen.add(cid)
            ch = client.get_channel(cid)
            if ch is None:
                ch = await client.fetch_channel(cid)
            channels.append(ch)
        if len(channels) == 1:
            ch = channels[0]
            scope = f"#{getattr(ch, 'name', ch.id)}"
        else:
            scope = f"{len(channels)} channels (" + ", ".join(
                f"#{getattr(c, 'name', c.id)}" for c in channels[:5]
            ) + (", …)" if len(channels) > 5 else ")")
        return channels, scope

    # Server-wide scan
    guilds = []
    if args.guild_id is not None:
        guild = client.get_guild(args.guild_id)
        if guild is None:
            guild = await client.fetch_guild(args.guild_id)
        guilds.append(guild)
    elif args.all_channels:
        guilds = list(client.guilds)

    if not guilds:
        raise ValueError(
            "No target specified. Provide --channel-id <ID>, --guild-id <ID>, or --all-channels."
        )

    for guild in guilds:
        me = guild.me
        text_channels = list(getattr(guild, "text_channels", None) or [])
        if not text_channels:
            fetched = await guild.fetch_channels()
            text_channels = [c for c in fetched if isinstance(c, discord.TextChannel)]
        for ch in text_channels:
            if me is not None:
                perms = ch.permissions_for(me)
                if not (perms.view_channel and perms.read_message_history):
                    continue
            channels.append(ch)

    if len(guilds) == 1:
        scope = f"All readable channels in {guilds[0].name} ({len(channels)} channels)"
    else:
        scope = f"All readable channels across {len(guilds)} servers ({len(channels)} channels)"
    return channels, scope


async def run_cli(args) -> int:
    # Validate inputs before connecting to Discord
    get_year_bounds(args.year)
    if args.top < 1:
        raise ValueError("--top must be at least 1.")
    if not args.channel_ids and args.guild_id is None and not args.all_channels:
        raise ValueError(
            "Specify --channel-id <ID>, --guild-id <ID>, or --all-channels."
        )
    if args.post and args.post_channel_id is None and not args.channel_ids:
        raise ValueError(
            "When using --post without --channel-id, you must specify --post-channel-id <ID>."
        )

    load_dotenv(override=False)
    token = os.environ.get("DISCORD_BOT_TOKEN", "").strip()
    if not token:
        print(
            "ERROR: DISCORD_BOT_TOKEN is not set in environment or .env.",
            file=sys.stderr,
        )
        return 1

    intents = discord.Intents.default()
    intents.message_content = True
    client = discord.Client(intents=intents)

    result_box = {"rc": 0, "error": None}

    @client.event
    async def on_ready():
        try:
            bot_id = args.bot_id if args.bot_id is not None else client.user.id
            if not args.quiet:
                print(
                    f"[SUMMARY] Logged in as {client.user} (ID: {client.user.id})",
                    file=sys.stderr,
                )

            channels, scope_label = await _resolve_target_channels(client, args)
            if not channels:
                print("[SUMMARY] No readable channels found to scan.", file=sys.stderr)
                result_box["rc"] = 1
                return

            async def progress(msg: str):
                if not args.quiet:
                    clean = msg.replace("**", "")
                    print(f"[SUMMARY] {clean}", file=sys.stderr)

            tracker = EmbedTracker()
            summary = await collect_yearly_summary(
                channels=channels,
                year=args.year,
                bot_user_id=bot_id,
                scope_label=scope_label,
                top_n=args.top,
                tracker=tracker,
                progress_callback=progress,
            )

            print(format_summary_text(summary))

            if args.json_path:
                out_dir = os.path.dirname(os.path.abspath(args.json_path))
                if out_dir:
                    os.makedirs(out_dir, exist_ok=True)
                with open(args.json_path, "w", encoding="utf-8") as f:
                    json.dump(summary.to_dict(), f, indent=2, ensure_ascii=False)
                if not args.quiet:
                    print(f"[SUMMARY] Wrote JSON report to {args.json_path}", file=sys.stderr)

            if args.post:
                post_cid = args.post_channel_id or args.channel_ids[0]
                target_ch = client.get_channel(post_cid)
                if target_ch is None:
                    target_ch = await client.fetch_channel(post_cid)
                embeds, thumb_files = await prepare_summary_payload(summary)
                try:
                    # Discord allows up to 10 embeds per message; Top 3 uses at most 7
                    for i in range(0, len(embeds), 10):
                        chunk = embeds[i : i + 10]
                        chunk_files = thumb_files if i == 0 else []
                        await target_ch.send(
                            embeds=chunk,
                            files=chunk_files,
                            allowed_mentions=discord.AllowedMentions.none(),
                        )
                finally:
                    for f in thumb_files:
                        try:
                            f.close()
                        except Exception:
                            pass
                if not args.quiet:
                    print(
                        f"[SUMMARY] Posted embed summary to #{getattr(target_ch, 'name', post_cid)}",
                        file=sys.stderr,
                    )
        except Exception as exc:
            result_box["error"] = exc
            result_box["rc"] = 1
        finally:
            await client.close()

    await client.start(token)

    if result_box["error"] is not None:
        print(f"ERROR: {result_box['error']}", file=sys.stderr)
    return result_box["rc"]


def main():
    _configure_stdio()
    parser = build_arg_parser()
    args = parser.parse_args()
    try:
        rc = asyncio.run(run_cli(args))
    except ValueError as e:
        print(f"ERROR: {e}", file=sys.stderr)
        sys.exit(2)
    except KeyboardInterrupt:
        print("\nInterrupted.", file=sys.stderr)
        sys.exit(130)
    sys.exit(rc)


if __name__ == "__main__":
    main()
