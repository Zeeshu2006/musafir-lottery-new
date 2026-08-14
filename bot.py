import asyncio
import csv
import os
import random
import re
import shutil
import sqlite3
import tempfile
import time
import zipfile
from collections import defaultdict, deque
from datetime import datetime, timedelta, timezone

import discord
from discord.ext import commands, tasks
from dotenv import load_dotenv

from db import Database
from security import (
    get_lock,
    rate_limiter,
    safe_lottery_name,
    safe_reminder_name,
    safe_text,
    valid_lottery_id,
    valid_position,
)
from ticket_maker import (
    CLAIMED_ON_TEXT_BOX_RATIO,
    DEFAULT_TICKET_BLUEPRINT,
    OUTPUT_FILENAME,
    PROFILE_BOX_RATIO,
    TICKET_NO_BOX_RATIO,
    USERNAME_BOX_RATIO,
    _get_blueprint_copy,
    _get_layout_box,
    _font_cached,
    generate_ticket,
)


load_dotenv()

TOKEN = os.getenv("DISCORD_TOKEN")
BOT_MASTER_ID = int(os.getenv("BOT_MASTER_ID", "0"))
DATABASE_PATH = os.getenv("DATABASE_PATH", "lottery.db")
HELP_IMAGE_URL = os.getenv("HELP_IMAGE_URL", "").strip()

allowed_guilds_raw = os.getenv("ALLOWED_GUILD_IDS", "").strip()
ALLOWED_GUILD_IDS = set()

if allowed_guilds_raw:
    ALLOWED_GUILD_IDS = {
        int(x.strip())
        for x in allowed_guilds_raw.split(",")
        if x.strip().isdigit()
    }


db = Database(DATABASE_PATH)

intents = discord.Intents.default()
intents.guilds = True
intents.members = True
intents.messages = True
intents.message_content = True
intents.reactions = True
intents.voice_states = True


async def command_prefix_resolver(bot_instance, message):
    if message.author.bot:
        return commands.when_mentioned_or("!")(bot_instance, message)

    if message.guild is not None:
        try:
            if is_premium_no_prefix_message(message):
                return commands.when_mentioned_or("!", "")(bot_instance, message)
        except Exception:
            pass

    return commands.when_mentioned_or("!")(bot_instance, message)


bot = commands.Bot(
    command_prefix=command_prefix_resolver,
    case_insensitive=True,
    intents=intents,
    help_command=None,
    allowed_mentions=discord.AllowedMentions(
        users=True,
        roles=False,
        everyone=False,
        replied_user=False
    )
)


BRAND_COLOR = 0xD88CFF
SUCCESS_COLOR = 0x57F287
ERROR_COLOR = 0xED4245
WARNING_COLOR = 0xFEE75C
DARK_COLOR = 0x2B2D31

FOOTER_DEV = "Requested by zeeeshu | Developed By - Musafir | ZΞΞSHU"


RATE_LIMIT_WINDOW_SECONDS = 100
RATE_LIMIT_ALLOWED_COMMANDS = 2
RATE_LIMIT_WARNING_ATTEMPT = 3
RATE_LIMIT_EXEMPT_ADMINS = True

USER_COMMAND_RATE_LIMITS = defaultdict(deque)
USER_COMMAND_LOCKS = {}

AVATAR_CACHE = {}
AVATAR_CACHE_TTL_SECONDS = 3600
AVATAR_CACHE_MAX_ITEMS = 5000
TICKET_LAYOUT_CACHE = {}
TICKET_LAYOUT_CACHE_TTL_SECONDS = 10

PREMIUM_MONTH_DAYS = 30
PREMIUM_CLEANUP_INTERVAL_SECONDS = 60
PREMIUM_SYNC_CLEANUP_COOLDOWN_SECONDS = 30
PREMIUM_LAST_SYNC_CLEANUP = 0
IST = timezone(timedelta(hours=5, minutes=30))


# -------------------- Helpers --------------------

def now_iso():
    return datetime.now(IST).replace(tzinfo=None).isoformat()


def nice_time():
    return datetime.now(IST).strftime("%d/%m/%y-%H:%M")


def now_ist():
    return datetime.now(IST).replace(tzinfo=None)


def is_master(user_id: int):
    return user_id == BOT_MASTER_ID


def is_allowed_guild(guild_id: int):
    if not ALLOWED_GUILD_IDS:
        return True

    return guild_id in ALLOWED_GUILD_IDS


def is_admin_or_master(guild_id: int, user_id: int):
    if is_master(user_id):
        return True

    cleanup_expired_premiums_sync()

    # Premium no-prefix is intentionally global, but the accompanying admin
    # permission is granted only in the guild where premium was assigned.
    # Treating every premium user as an admin in every guild would let a user
    # manage lotteries in servers that never granted them access.
    premium_user = get_premium_user_row(user_id)
    if (
        premium_user
        and is_premium_expiry_active(premium_user["expires_at"])
        and int(premium_user["admin_guild_id"] or 0) == int(guild_id)
    ):
        return True

    return db.is_admin(guild_id, user_id)


def make_embed(title, description, color=BRAND_COLOR):
    embed = discord.Embed(
        title=title,
        description=description,
        color=color,
        timestamp=now_ist()
    )

    if bot.user:
        embed.set_author(
            name="Musafir Lottery",
            icon_url=bot.user.display_avatar.url
        )

    embed.set_footer(text=FOOTER_DEV)

    return embed


def parse_channel_id(arg: str):
    if not arg:
        return None

    arg = arg.strip()

    match = re.fullmatch(r"<#(\d+)>", arg)
    if match:
        return int(match.group(1))

    match = re.search(r"discord(?:app)?\.com/channels/\d+/(\d+)", arg)
    if match:
        return int(match.group(1))

    match = re.fullmatch(r"\d+", arg)
    if match:
        return int(arg)

    return None


def get_channel_from_arg(guild: discord.Guild, arg: str):
    channel_id = parse_channel_id(arg)

    if not channel_id:
        return None

    return guild.get_channel(channel_id)


def mention_user(user_id: int):
    return f"<@{user_id}>"


def quote_identifier(name: str):
    return '"' + str(name).replace('"', '""') + '"'


def generate_unique_lottery_id():
    while True:
        lottery_id = random.randint(100000, 999999)

        if not db.lottery_exists(lottery_id):
            return lottery_id


def get_default_blueprint_path():
    return DEFAULT_TICKET_BLUEPRINT


def blueprint_exists(blueprint_name: str):
    if os.path.isabs(blueprint_name):
        return os.path.exists(blueprint_name)
    return os.path.exists(os.path.join(os.path.dirname(os.path.abspath(__file__)), blueprint_name))


def clean_avatar_cache():
    if len(AVATAR_CACHE) < AVATAR_CACHE_MAX_ITEMS:
        return

    now = time.time()
    expired_keys = [
        key
        for key, value in AVATAR_CACHE.items()
        if now - value["time"] > AVATAR_CACHE_TTL_SECONDS
    ]

    for key in expired_keys:
        AVATAR_CACHE.pop(key, None)

    if len(AVATAR_CACHE) >= AVATAR_CACHE_MAX_ITEMS:
        for key in list(AVATAR_CACHE.keys())[:1000]:
            AVATAR_CACHE.pop(key, None)


async def get_avatar_bytes_fast(member: discord.Member):
    asset = member.display_avatar

    try:
        asset = asset.with_size(128)
    except Exception:
        pass

    try:
        asset = asset.with_static_format("png")
    except Exception:
        pass

    cache_key = (member.id, str(asset.url))
    cached = AVATAR_CACHE.get(cache_key)
    now = time.time()

    if cached and now - cached["time"] < AVATAR_CACHE_TTL_SECONDS:
        return cached["bytes"]

    try:
        avatar_bytes = await asset.read()
    except Exception:
        fallback_asset = member.default_avatar

        try:
            fallback_asset = fallback_asset.with_size(128)
        except Exception:
            pass

        avatar_bytes = await fallback_asset.read()

    clean_avatar_cache()
    AVATAR_CACHE[cache_key] = {"time": now, "bytes": avatar_bytes}

    return avatar_bytes


def ensure_ticket_layout_table():
    db.execute("""
    CREATE TABLE IF NOT EXISTS ticket_layouts (
        guild_id INTEGER PRIMARY KEY,

        pfp_x INTEGER,
        pfp_y INTEGER,
        pfp_width INTEGER,
        pfp_height INTEGER,

        uname_x INTEGER,
        uname_y INTEGER,
        uname_width INTEGER,
        uname_height INTEGER,

        tnum_x INTEGER,
        tnum_y INTEGER,
        tnum_width INTEGER,
        tnum_height INTEGER,

        dtime_x INTEGER,
        dtime_y INTEGER,
        dtime_width INTEGER,
        dtime_height INTEGER,

        updated_at TEXT
    )
    """)


def get_ticket_layout(guild_id: int):
    cached = TICKET_LAYOUT_CACHE.get(guild_id)
    now = time.time()

    if cached and now - cached["time"] < TICKET_LAYOUT_CACHE_TTL_SECONDS:
        return cached["layout"]

    ensure_ticket_layout_table()

    row = db.fetchone("""
    SELECT *
    FROM ticket_layouts
    WHERE guild_id = ?
    """, (guild_id,))

    if not row:
        layout = {
            "pfp": (None, None, None, None),
            "uname": (None, None, None, None),
            "tnum": (None, None, None, None),
            "dtime": (None, None, None, None),
        }
        TICKET_LAYOUT_CACHE[guild_id] = {"time": now, "layout": layout}
        return layout

    layout = {
        "pfp": (row["pfp_x"], row["pfp_y"], row["pfp_width"], row["pfp_height"]),
        "uname": (row["uname_x"], row["uname_y"], row["uname_width"], row["uname_height"]),
        "tnum": (row["tnum_x"], row["tnum_y"], row["tnum_width"], row["tnum_height"]),
        "dtime": (row["dtime_x"], row["dtime_y"], row["dtime_width"], row["dtime_height"]),
    }
    TICKET_LAYOUT_CACHE[guild_id] = {"time": now, "layout": layout}
    return layout


def get_ticket_layout_part(guild_id: int, part: str):
    return get_ticket_layout(guild_id).get(part, (None, None, None, None))


def update_ticket_layout(guild_id: int, part: str, x=None, y=None, width=None, height=None):
    ensure_ticket_layout_table()

    if part not in {"pfp", "uname", "tnum", "dtime"}:
        raise ValueError("Invalid layout part.")

    db.execute("""
    INSERT OR IGNORE INTO ticket_layouts (guild_id, updated_at)
    VALUES (?, ?)
    """, (guild_id, now_iso()))

    fields = []
    params = []

    values = {
        f"{part}_x": x,
        f"{part}_y": y,
        f"{part}_width": width,
        f"{part}_height": height,
    }

    for column, value in values.items():
        if value is not None:
            fields.append(f"{column} = ?")
            params.append(int(value))

    fields.append("updated_at = ?")
    params.append(now_iso())
    params.append(guild_id)

    db.execute(
        f"UPDATE ticket_layouts SET {', '.join(fields)} WHERE guild_id = ?",
        tuple(params),
    )

    TICKET_LAYOUT_CACHE.pop(guild_id, None)
    return get_ticket_layout_part(guild_id, part)


def delete_single_lottery_data(guild_id: int, lottery_id: int):
    protected_tables = {
        "bot_admins",
        "admins",
        "admin",
        "guild_admins",
        "assigned_admins",
        "ticket_layouts",
        "ticket_layout",
        "ticket_positions",
        "sqlite_sequence",
    }
    rows = db.fetchall("SELECT name FROM sqlite_master WHERE type='table'")
    tables = [row["name"] for row in rows]
    deleted_rows = 0

    for table in tables:
        if table in protected_tables or table == "lotteries":
            continue

        table_name = quote_identifier(table)
        columns = [row["name"] for row in db.fetchall(f"PRAGMA table_info({table_name})")]

        if "lottery_id" in columns:
            cur = db.execute(f"DELETE FROM {table_name} WHERE lottery_id = ?", (lottery_id,))
            deleted_rows += cur.rowcount if cur.rowcount != -1 else 0

    cur = db.execute(
        "DELETE FROM lotteries WHERE guild_id = ? AND lottery_id = ?",
        (guild_id, lottery_id),
    )
    deleted_rows += cur.rowcount if cur.rowcount != -1 else 0

    return deleted_rows


def delete_all_lottery_data(guild_id: int):
    protected_tables = {
        "bot_admins",
        "admins",
        "admin",
        "guild_admins",
        "assigned_admins",
        "ticket_layouts",
        "ticket_layout",
        "ticket_positions",
        "sqlite_sequence",
    }
    rows = db.fetchall("SELECT name FROM sqlite_master WHERE type='table'")
    tables = [row["name"] for row in rows]

    lottery_rows = db.fetchall(
        "SELECT lottery_id FROM lotteries WHERE guild_id = ?",
        (guild_id,),
    )
    lottery_ids = [row["lottery_id"] for row in lottery_rows]

    deleted_rows = 0

    for table in tables:
        if table in protected_tables or table == "lotteries":
            continue

        table_name = quote_identifier(table)
        columns = [row["name"] for row in db.fetchall(f"PRAGMA table_info({table_name})")]

        if "lottery_id" in columns and lottery_ids:
            placeholders = ",".join("?" for _ in lottery_ids)
            cur = db.execute(
                f"DELETE FROM {table_name} WHERE lottery_id IN ({placeholders})",
                tuple(lottery_ids),
            )
            deleted_rows += cur.rowcount if cur.rowcount != -1 else 0

        elif "guild_id" in columns:
            cur = db.execute(f"DELETE FROM {table_name} WHERE guild_id = ?", (guild_id,))
            deleted_rows += cur.rowcount if cur.rowcount != -1 else 0

    cur = db.execute("DELETE FROM lotteries WHERE guild_id = ?", (guild_id,))
    deleted_rows += cur.rowcount if cur.rowcount != -1 else 0

    return deleted_rows


def parse_ticket_layout_values(raw_values: str):
    """Parse layout commands in the public order: x, y, height, width."""
    if not raw_values:
        raise ValueError("Missing values.")

    parts = [part.strip() for part in raw_values.strip().split(",")]

    if len(parts) != 4:
        raise ValueError("You must give exactly 4 values: x,y,height,width")

    parsed = []

    for value in parts:
        if value.lower() in {"null", "none", "-", ""}:
            parsed.append(None)
            continue

        try:
            parsed.append(int(value))
        except ValueError:
            raise ValueError(f"Invalid value: `{value}`")

    x, y, height, width = parsed

    if width is not None and width <= 0:
        raise ValueError("Width must be greater than 0.")

    if height is not None and height <= 0:
        raise ValueError("Height must be greater than 0.")

    # Database/image boxes use width before height.  Keep that internal detail
    # out of the command syntax so all four public commands stay consistent.
    return x, y, height, width


def format_ticket_layout_values(values):
    x, y, width, height = values

    return (
        f"x=`{x if x is not None else 'default'}`, "
        f"y=`{y if y is not None else 'default'}`, "
        f"height=`{height if height is not None else 'default'}`, "
        f"width=`{width if width is not None else 'default'}`"
    )


TICKET_LAYOUT_PARTS = {
    "pfp": ("Profile Picture", PROFILE_BOX_RATIO),
    "uname": ("Username", USERNAME_BOX_RATIO),
    "tnum": ("Ticket Number", TICKET_NO_BOX_RATIO),
    "dtime": ("Date-Time", CLAIMED_ON_TEXT_BOX_RATIO),
}


def get_effective_ticket_layout_part(guild_id: int, part: str):
    if part not in TICKET_LAYOUT_PARTS:
        raise ValueError("Invalid layout part.")

    title, ratio_box = TICKET_LAYOUT_PARTS[part]
    blueprint = _get_blueprint_copy(DEFAULT_TICKET_BLUEPRINT)
    width, height = blueprint.size
    layout = get_ticket_layout(guild_id)

    return title, _get_layout_box(layout, part, ratio_box, width, height)


def format_resolved_ticket_layout_values(values):
    x, y, width, height = values

    return f"x=`{x}`, y=`{y}`, height=`{height}`, width=`{width}`"


def warm_ticket_assets():
    try:
        blueprint = _get_blueprint_copy(DEFAULT_TICKET_BLUEPRINT)
        height = blueprint.size[1]

        for size in {
            max(24, int(height * 0.055)),
            max(24, int(height * 0.060)),
            max(18, int(height * 0.038)),
            14,
            16,
            12,
        }:
            _font_cached(size, True)
    except Exception as e:
        print(f"Ticket asset warm-up skipped: {e}")



# -------------------- Premium / No-Prefix Module --------------------

def ensure_premium_tables():
    db.execute("""
    CREATE TABLE IF NOT EXISTS premium_users (
        user_id INTEGER PRIMARY KEY,
        expires_at TEXT NOT NULL,
        assigned_by INTEGER NOT NULL,
        assigned_at TEXT NOT NULL,
        admin_guild_id INTEGER,
        had_admin_before INTEGER DEFAULT 0
    )
    """)

    db.execute("""
    CREATE TABLE IF NOT EXISTS premium_guilds (
        guild_id INTEGER PRIMARY KEY,
        expires_at TEXT NOT NULL,
        assigned_by INTEGER NOT NULL,
        assigned_at TEXT NOT NULL
    )
    """)


def parse_premium_duration(raw_duration: str):
    if not raw_duration:
        raise ValueError("Premium time is required. Example: `1h`, `7d`, `2w`, `1m`.")

    raw_duration = raw_duration.strip().lower()
    match = re.fullmatch(r"(\d+)([hdwm])", raw_duration)

    if not match:
        raise ValueError("Invalid time format. Use `h`, `d`, `w`, or `m`. Example: `1m`.")

    amount = int(match.group(1))
    unit = match.group(2)

    if amount <= 0:
        raise ValueError("Premium time must be greater than 0.")

    if unit == "h":
        return timedelta(hours=amount), f"{amount} hour(s)"

    if unit == "d":
        return timedelta(days=amount), f"{amount} day(s)"

    if unit == "w":
        return timedelta(weeks=amount), f"{amount} week(s)"

    if unit == "m":
        return timedelta(days=amount * PREMIUM_MONTH_DAYS), f"{amount} month(s)"

    raise ValueError("Invalid time unit.")


def premium_datetime_from_iso(value):
    try:
        return datetime.fromisoformat(str(value))
    except Exception:
        return datetime.min


def premium_time_left_text(expires_at: str):
    expires_dt = premium_datetime_from_iso(expires_at)
    remaining = expires_dt - now_ist()

    if remaining.total_seconds() <= 0:
        return "expired"

    days = remaining.days
    seconds = remaining.seconds
    hours = seconds // 3600
    minutes = (seconds % 3600) // 60

    if days > 0:
        return f"{days}d {hours}h"

    if hours > 0:
        return f"{hours}h {minutes}m"

    return f"{minutes}m"


def is_premium_expiry_active(expires_at: str):
    return premium_datetime_from_iso(expires_at) > now_ist()


def get_premium_user_row(user_id: int):
    ensure_premium_tables()

    return db.fetchone(
        """
        SELECT *
        FROM premium_users
        WHERE user_id = ?
        """,
        (int(user_id),),
    )


def get_premium_guild_row(guild_id: int):
    ensure_premium_tables()

    return db.fetchone(
        """
        SELECT *
        FROM premium_guilds
        WHERE guild_id = ?
        """,
        (int(guild_id),),
    )


def is_premium_user_active(user_id: int):
    try:
        row = get_premium_user_row(user_id)
    except Exception:
        return False

    return bool(row and is_premium_expiry_active(row["expires_at"]))


def is_premium_guild_active(guild_id: int):
    try:
        row = get_premium_guild_row(guild_id)
    except Exception:
        return False

    return bool(row and is_premium_expiry_active(row["expires_at"]))


def is_premium_no_prefix_message(message: discord.Message):
    if message.guild is None or message.author.bot:
        return False

    cleanup_expired_premiums_sync()

    return is_premium_user_active(message.author.id) or is_premium_guild_active(message.guild.id)


def get_user_id_from_premium_target(target: str):
    if not target:
        return None

    target = target.strip()

    match = re.fullmatch(r"<@!?(\d+)>", target)
    if match:
        return int(match.group(1))

    if target.isdigit():
        return int(target)

    return None


def set_user_premium(user_id: int, admin_guild_id: int, assigned_by: int, expires_at: str, had_admin_before: bool):
    ensure_premium_tables()

    existing = get_premium_user_row(user_id)

    if existing:
        original_had_admin_before = int(existing["had_admin_before"] or 0)
        original_admin_guild_id = existing["admin_guild_id"] or admin_guild_id

        had_admin_before = bool(original_had_admin_before or had_admin_before)
        admin_guild_id = int(original_admin_guild_id)

    db.execute(
        """
        INSERT OR REPLACE INTO premium_users (
            user_id,
            expires_at,
            assigned_by,
            assigned_at,
            admin_guild_id,
            had_admin_before
        )
        VALUES (?, ?, ?, ?, ?, ?)
        """,
        (
            int(user_id),
            expires_at,
            int(assigned_by),
            now_iso(),
            int(admin_guild_id),
            1 if had_admin_before else 0,
        ),
    )


def set_guild_premium(guild_id: int, assigned_by: int, expires_at: str):
    ensure_premium_tables()

    db.execute(
        """
        INSERT OR REPLACE INTO premium_guilds (
            guild_id,
            expires_at,
            assigned_by,
            assigned_at
        )
        VALUES (?, ?, ?, ?)
        """,
        (
            int(guild_id),
            expires_at,
            int(assigned_by),
            now_iso(),
        ),
    )


def cleanup_expired_premiums_sync(force: bool = False):
    global PREMIUM_LAST_SYNC_CLEANUP

    current_time = time.time()

    if not force and current_time - PREMIUM_LAST_SYNC_CLEANUP < PREMIUM_SYNC_CLEANUP_COOLDOWN_SECONDS:
        return

    PREMIUM_LAST_SYNC_CLEANUP = current_time

    try:
        ensure_premium_tables()
    except Exception:
        return

    try:
        user_rows = db.fetchall("SELECT * FROM premium_users")

        for row in user_rows:
            if is_premium_expiry_active(row["expires_at"]):
                continue

            user_id = int(row["user_id"])
            admin_guild_id = row["admin_guild_id"]
            had_admin_before = int(row["had_admin_before"] or 0)

            if admin_guild_id and not had_admin_before:
                try:
                    db.remove_admin(int(admin_guild_id), user_id)
                except Exception:
                    pass

            db.execute("DELETE FROM premium_users WHERE user_id = ?", (user_id,))

        guild_rows = db.fetchall("SELECT * FROM premium_guilds")

        for row in guild_rows:
            if is_premium_expiry_active(row["expires_at"]):
                continue

            db.execute("DELETE FROM premium_guilds WHERE guild_id = ?", (int(row["guild_id"]),))

    except Exception:
        return


@tasks.loop(seconds=PREMIUM_CLEANUP_INTERVAL_SECONDS)
async def premium_cleanup_loop():
    cleanup_expired_premiums_sync(force=True)


def parse_position_or_all(value):
    if value is None:
        raise ValueError("Missing position.")

    value = str(value).strip()

    if value.lower() == "all":
        return "all"

    if not value.isdigit():
        raise ValueError("Position must be a number or `all`.")

    position = int(value)

    if not valid_position(position):
        raise ValueError("Invalid position.")

    return position


def chunk_lines(lines, max_chars=1800):
    chunks = []
    current = ""

    for line in lines:
        line = str(line)

        if len(current) + len(line) + 1 > max_chars:
            if current:
                chunks.append(current)
            current = line
        else:
            current = f"{current}\n{line}" if current else line

    if current:
        chunks.append(current)

    return chunks


async def send_winner_list(ctx, title: str, description: str, lines):
    lines = list(lines)

    if not lines:
        await ctx.send(
            embed=make_embed(
                title,
                description or "No data found.",
                WARNING_COLOR,
            )
        )
        return

    chunks = chunk_lines(lines)

    first_description = description.strip() if description else ""
    first_description = f"{first_description}\n\n{chunks[0]}" if first_description else chunks[0]

    await ctx.send(
        embed=make_embed(
            title,
            first_description,
            SUCCESS_COLOR,
        )
    )

    for chunk in chunks[1:]:
        await ctx.send(chunk)


async def draw_all_positions(ctx, lottery_id: int):
    async with get_lock(f"draw:{lottery_id}"):
        claimed_rows = db.get_claimed_users(lottery_id)
        claimed_user_ids = [row["user_id"] for row in claimed_rows]

        if not claimed_user_ids:
            await ctx.send("No claimed users found for this lottery.")
            return

        random.shuffle(claimed_user_ids)

        # `!draw all` means the full draw list is generated again for every claimed user.
        # Remove any old extra winner rows so the winners table matches the full claimed list.
        db.execute(
            "DELETE FROM winners WHERE lottery_id = ? AND position > ?",
            (lottery_id, len(claimed_user_ids)),
        )

        result_rows = []

        for position, winner_id in enumerate(claimed_user_ids, start=1):
            reward_text = db.get_reward(lottery_id, position)

            db.set_winner(
                lottery_id,
                position,
                winner_id,
                reward_text,
                ctx.author.id,
                now_iso(),
                forced=0,
            )

            result_rows.append((position, winner_id, reward_text))

    lines = []

    for position, winner_id, reward_text in result_rows:
        reward_part = f" — **{reward_text}**" if reward_text else ""
        lines.append(f"`{position}` {mention_user(winner_id)}{reward_part}")

    await send_winner_list(
        ctx,
        "🎉 Full Draw Completed",
        f"Lottery `{lottery_id}` has been drawn for **all claimed users**.",
        lines,
    )


async def reroll_all_positions(ctx, lottery_id: int):
    async with get_lock(f"draw:{lottery_id}"):
        winners = db.list_winners(lottery_id)

        if not winners:
            await ctx.send("No winners have been drawn yet for this lottery.")
            return

        positions = sorted([int(row["position"]) for row in winners])
        old_by_position = {int(row["position"]): int(row["user_id"]) for row in winners}

        claimed_rows = db.get_claimed_users(lottery_id)
        claimed_user_ids = [int(row["user_id"]) for row in claimed_rows]

        if len(claimed_user_ids) < len(positions):
            await ctx.send(
                "Not enough claimed users to reroll every drawn position without duplicate winners."
            )
            return

        selected_user_ids = claimed_user_ids[:]

        # Try to avoid giving the same user the exact same position again when possible.
        for _ in range(30):
            random.shuffle(selected_user_ids)
            candidate = selected_user_ids[:len(positions)]

            same_position_count = sum(
                1
                for index, position in enumerate(positions)
                if old_by_position.get(position) == candidate[index]
            )

            if same_position_count == 0 or len(positions) == 1:
                selected_user_ids = candidate
                break
        else:
            selected_user_ids = selected_user_ids[:len(positions)]

        result_rows = []

        for index, position in enumerate(positions):
            winner_id = selected_user_ids[index]
            reward_text = db.get_reward(lottery_id, position)

            db.set_winner(
                lottery_id,
                position,
                winner_id,
                reward_text,
                ctx.author.id,
                now_iso(),
                forced=0,
            )

            result_rows.append((position, winner_id, reward_text))

    lines = []

    for position, winner_id, reward_text in result_rows:
        reward_part = f" — **{reward_text}**" if reward_text else ""
        lines.append(f"`{position}` {mention_user(winner_id)}{reward_part}")

    await send_winner_list(
        ctx,
        "🔄 Full Reroll Completed",
        f"Lottery `{lottery_id}` has rerolled **every drawn position**.",
        lines,
    )


async def ensure_admin(ctx):
    if not is_admin_or_master(ctx.guild.id, ctx.author.id):
        await ctx.send(
            embed=make_embed(
                "❌ Access Denied",
                "You are not authorized to use this command.",
                ERROR_COLOR
            )
        )
        return False

    return True


async def ensure_master(ctx):
    if not is_master(ctx.author.id):
        await ctx.send(
            embed=make_embed(
                "❌ Access Denied",
                "Only the BOT_MASTER can use this command.",
                ERROR_COLOR
            )
        )
        return False

    return True


async def get_lottery_for_command(ctx, lottery_id: int, require_admin=True):
    if not valid_lottery_id(lottery_id):
        await ctx.send(embed=make_embed("Error", "Invalid lottery ID.", ERROR_COLOR))
        return None, None

    lottery = db.get_lottery(lottery_id)

    if lottery is None:
        await ctx.send(embed=make_embed("Error", "Lottery ID not found.", ERROR_COLOR))
        return None, None

    lottery_guild = bot.get_guild(int(lottery["guild_id"]))

    if lottery_guild is None:
        await ctx.send(
            embed=make_embed(
                "Error",
                "I cannot access the guild that owns this lottery.",
                ERROR_COLOR,
            )
        )
        return None, None

    # A lottery belongs to one guild.  Allowing a command issued in another
    # guild to operate on it can create draw sessions in the wrong server and
    # exposes lottery information outside its owner guild.
    if ctx.guild.id != lottery_guild.id:
        await ctx.send(
            embed=make_embed(
                "Error",
                "This lottery can only be managed from its own server.",
                ERROR_COLOR,
            )
        )
        return None, None

    if require_admin and not is_admin_or_master(lottery_guild.id, ctx.author.id):
        await ctx.send(
            embed=make_embed(
                "Access Denied",
                "You are not authorized to manage this lottery.",
                ERROR_COLOR,
            )
        )
        return None, None

    return lottery, lottery_guild


def format_lottery_details(lottery):
    ended_at = lottery["ended_at"] if "ended_at" in lottery.keys() and lottery["ended_at"] else "not ended"

    return (
        f"**Lottery Name:** `{lottery['name']}`\n"
        f"**Lottery ID:** `{lottery['lottery_id']}`\n"
        f"**Status:** `{lottery['status']}`\n"
        f"**Guild ID:** `{lottery['guild_id']}`\n"
        f"**Channel ID:** `{lottery['channel_id']}`\n"
        f"**Ended At:** `{ended_at}`"
    )


async def send_command_log(ctx, error_text=None):
    if ctx.guild is None or not getattr(ctx, "command", None):
        return

    channel_id = db.get_command_log_channel(ctx.guild.id)

    if not channel_id:
        return

    channel = ctx.guild.get_channel(channel_id)

    if channel is None:
        return

    content = ctx.message.content if ctx.message else ""
    if len(content) > 900:
        content = content[:897] + "..."

    embed = make_embed(
        "Command Executed" if not error_text else "Command Failed",
        (
            f"**Command:** `{ctx.command.qualified_name}`\n"
            f"**User:** {ctx.author.mention} (`{ctx.author.id}`)\n"
            f"**Channel:** {ctx.channel.mention if hasattr(ctx.channel, 'mention') else ctx.channel}\n"
            f"**Content:** `{content}`"
            + (f"\n**Error:** `{error_text}`" if error_text else "")
        ),
        ERROR_COLOR if error_text else BRAND_COLOR,
    )

    try:
        await channel.send(embed=embed)
    except Exception:
        pass


async def send_claim_log(guild: discord.Guild, lottery_row, member: discord.Member, ticket_no: int):
    channel_id = db.get_command_log_channel(guild.id)

    if not channel_id:
        return

    channel = guild.get_channel(channel_id)

    if channel is None:
        return

    embed = make_embed(
        "🎟️ Ticket Claimed",
        "A new user claimed a lottery ticket.",
        BRAND_COLOR
    )

    embed.add_field(name="Lottery Name", value=f"`{lottery_row['name']}`", inline=False)
    embed.add_field(name="Lottery ID", value=f"`{lottery_row['lottery_id']}`", inline=True)
    embed.add_field(name="User", value=member.mention, inline=True)
    embed.add_field(name="Ticket No.", value=f"`#{ticket_no:05d}`", inline=True)

    try:
        await channel.send(embed=embed)
    except Exception:
        pass


async def _discord_file_from_ticket_output(ticket_output):
    if hasattr(ticket_output, "seek"):
        ticket_output.seek(0)
        return discord.File(ticket_output, filename=OUTPUT_FILENAME), None

    if isinstance(ticket_output, str):
        filename = OUTPUT_FILENAME or os.path.basename(ticket_output) or "ticket.png"
        return discord.File(ticket_output, filename=filename), ticket_output

    raise TypeError("Ticket maker returned an unsupported output type.")


async def send_ticket(member: discord.Member, lottery_row, ticket_no: int, claim_time_text: str):
    blueprint_path = lottery_row["ticket_blueprint"] if "ticket_blueprint" in lottery_row.keys() else None

    if not blueprint_path:
        blueprint_path = get_default_blueprint_path()

    try:
        avatar_bytes = await get_avatar_bytes_fast(member)
        ticket_layout = get_ticket_layout(member.guild.id)

        try:
            ticket_output = await asyncio.to_thread(
                generate_ticket,
                avatar_bytes,
                member.name,
                ticket_no,
                claim_time_text,
                blueprint_path,
                ticket_layout,
            )
        except TypeError:
            ticket_output = await asyncio.to_thread(
                generate_ticket,
                avatar_bytes,
                member.name,
                ticket_no,
                claim_time_text,
                blueprint_path,
            )

    except Exception as e:
        return None, f"Ticket generation failed: {e}"

    cleanup_path = None

    try:
        file, cleanup_path = await _discord_file_from_ticket_output(ticket_output)
        await member.send(file=file)

        if cleanup_path:
            try:
                os.remove(cleanup_path)
            except Exception:
                pass

        return "dm", None

    except discord.Forbidden:
        if cleanup_path:
            try:
                os.remove(cleanup_path)
            except Exception:
                pass

        thread_channel_id = db.get_thread_channel(member.guild.id)

        if not thread_channel_id:
            return None, "DMs are closed and no thread channel has been set."

        parent_channel = member.guild.get_channel(thread_channel_id)

        if parent_channel is None or not isinstance(parent_channel, discord.TextChannel):
            return None, "Configured thread channel is invalid."

        try:
            thread = await parent_channel.create_thread(
                name=f"ticket-{member.name}-{ticket_no:05d}",
                type=discord.ChannelType.private_thread,
                invitable=False,
                auto_archive_duration=1440,
            )

            await thread.add_user(member)

            embed = make_embed(
                "🎟️ Your Lottery Ticket",
                (
                    f"Hello {member.mention}, your DMs were closed so your ticket was sent here.\n\n"
                    f"**Ticket No.:** `#{ticket_no:05d}`"
                ),
                BRAND_COLOR,
            )
            embed.set_image(url=f"attachment://{OUTPUT_FILENAME}")

            file, cleanup_path = await _discord_file_from_ticket_output(ticket_output)
            await thread.send(content=member.mention, embed=embed, file=file)

            if cleanup_path:
                try:
                    os.remove(cleanup_path)
                except Exception:
                    pass

            return "thread", None

        except Exception as e:
            if cleanup_path:
                try:
                    os.remove(cleanup_path)
                except Exception:
                    pass

            return None, f"DM failed and thread creation failed: {e}"

    except Exception as e:
        if cleanup_path:
            try:
                os.remove(cleanup_path)
            except Exception:
                pass

        return None, str(e)


async def apply_presence_check(ctx, lottery_id: int, member: discord.Member, winner_message: discord.Message):
    row = db.get_presence_check(lottery_id)

    if not row:
        return

    check_guild = bot.get_guild(int(row["guild_id"])) or ctx.guild
    channel = check_guild.get_channel(row["channel_id"])

    if not channel:
        return

    if not isinstance(channel, (discord.VoiceChannel, discord.StageChannel)):
        try:
            await winner_message.add_reaction("❌")
        except Exception:
            pass

        await ctx.send(f"{channel.mention} is not a voice/stage channel, so presence could not be verified.")
        return

    connected = (
        member.voice is not None
        and member.voice.channel is not None
        and member.voice.channel.id == channel.id
    )

    emoji = "✅" if connected else "❌"

    try:
        await winner_message.add_reaction(emoji)
    except Exception:
        pass

    if connected:
        await ctx.send(f"{member.mention} is connected to {channel.mention}.")
    else:
        await ctx.send(f"{member.mention} is not connected to {channel.mention}.")


# -------------------- Help Menu --------------------

HOME_EMOJI = "<:Home_haveli:1515007448555978814>"
MODULE_ARROW_EMOJI = "<a:musafir_arrow_1:1509005719830139010>"
LOTTERY_COMMANDS_EMOJI = "<a:musafir_Tickets:1517792398900592700>"
LOTTERY_CHANNELS_EMOJI = "<a:musafir_Giveawaya:1517792731374551081>"
AUTHORITY_EMOJI = "<a:musafir_ChatMod:1509006674235625663>"
PREMIUM_EMOJI = "<:0kingistalking:1518571184063778876>"
COMMAND_ARROW_EMOJI = "<a:cz_Arrow_White:1517793119314382849>"

HELP_PAGE_PLACEHOLDERS = {
    "home": "HOME",
    "channels": "Lottery Channels",
    "commands": "Lottery Commands",
    "authority": "Authority",
    "premium": "Premium",
}


def build_help_embed(page: str, requester: discord.Member):
    if page == "home":
        embed = make_embed(
            f"{HOME_EMOJI} HOME",
            (
                "`.`\n\n"
                "**Bot Prefix:** `!`\n"
                "Use `!prefix` or tag the bot and type `prefix` to check it.\n\n"
                "**Musafir Lottery** is a powerful, easy-to-use lottery bot with fast claims, "
                "secure ticket delivery, clean admin commands, private threads, claim logging, "
                "and smooth community events every time.\n\n"
                "**Modules**\n"
                f"{MODULE_ARROW_EMOJI} {LOTTERY_CHANNELS_EMOJI} **Lottery Channels**\n"
                f"{MODULE_ARROW_EMOJI} {LOTTERY_COMMANDS_EMOJI} **Lottery Commands**\n"
                f"{MODULE_ARROW_EMOJI} {AUTHORITY_EMOJI} **Authority**\n"
                f"{MODULE_ARROW_EMOJI} {PREMIUM_EMOJI} **Premium**"
            ),
            BRAND_COLOR
        )

        if HELP_IMAGE_URL:
            embed.set_image(url=HELP_IMAGE_URL)

        return embed

    if page == "channels":
        return make_embed(
            f"{LOTTERY_CHANNELS_EMOJI} LOTTERY CHANNELS",
            (
                "Commands for setting lottery channels, starting or ending lotteries, reminders, "
                "logging, and voice checks.\n\n"
                "**COMMANDS**\n"
                f"{COMMAND_ARROW_EMOJI} `!thread #channel`\n"
                "Set the private ticket thread fallback channel.\n\n"
                f"{COMMAND_ARROW_EMOJI} `!start [#channel] <lottery name>`\n"
                "Start a lottery. If no channel is given, current channel is used.\n\n"
                f"{COMMAND_ARROW_EMOJI} `!end <lottery_id>`\n"
                "End a lottery from anywhere using its lottery ID.\n\n"
                f"{COMMAND_ARROW_EMOJI} `!remset <name> <text>`\n"
                "Save a reminder template. Use `{user}` to tag the user.\n\n"
                f"{COMMAND_ARROW_EMOJI} `!reminder <name> <channel> <lottery_id>`\n"
                "DM the saved reminder to claimed users only.\n\n"
                f"{COMMAND_ARROW_EMOJI} `!pchannel [#channel] <lottery_id>`\n"
                "Set the pray channel for that lottery.\n\n"
                f"{COMMAND_ARROW_EMOJI} `!pcheck <channel> <lottery_id>`\n"
                "Set winner voice/stage presence check.\n\n"
                f"{COMMAND_ARROW_EMOJI} `!logstart`\n"
                "Start command logging in the current channel.\n\n"
                f"{COMMAND_ARROW_EMOJI} `!logoff`\n"
                "Stop command logging for this server."
            ),
            BRAND_COLOR
        )

    if page == "commands":
        return make_embed(
            f"{LOTTERY_COMMANDS_EMOJI} LOTTERY COMMANDS",
            (
                "Commands for claiming tickets, checking claims, setting rewards, drawing winners, "
                "and praying.\n\n"
                "**COMMANDS**\n"
                f"{COMMAND_ARROW_EMOJI} `!claim`\n"
                "Claim one ticket for the active lottery in this channel.\n\n"
                f"{COMMAND_ARROW_EMOJI} `!tickets <lottery_id>`\n"
                "Show total claimed tickets for that lottery.\n\n"
                f"{COMMAND_ARROW_EMOJI} `!reward <position> <reward> <lottery_id>`\n"
                "Set reward for a winner position.\n\n"
                f"{COMMAND_ARROW_EMOJI} `!dstart <lottery_id>`\n"
                "Start draw mode for the lottery in this channel.\n\n"
                f"{COMMAND_ARROW_EMOJI} `!dend <lottery_id>`\n"
                "End draw mode for the lottery.\n\n"
                f"{COMMAND_ARROW_EMOJI} `!draw <position>`\n"
                "Randomly announce a winner.\n\n"
                f"{COMMAND_ARROW_EMOJI} `!reroll <position>`\n"
                "Reroll winner for a position.\n\n"
                f"{COMMAND_ARROW_EMOJI} `!dlist <lottery_id>`\n"
                "List winners from position 1 to 10.\n\n"
                f"{COMMAND_ARROW_EMOJI} `!pray`\n"
                "Increase your luck by 1 point every 5 minutes."
            ),
            BRAND_COLOR
        )

    if page == "authority":
        return make_embed(
            f"{AUTHORITY_EMOJI} AUTHORITY",
            (
                "Commands for bot admin authority management.\n\n"
                "**COMMANDS**\n"
                f"{COMMAND_ARROW_EMOJI} `!admin add @user`\n"
                "Give a user bot admin permissions.\n\n"
                f"{COMMAND_ARROW_EMOJI} `!admin rem @user`\n"
                "Remove bot admin permissions from a user.\n\n"
                f"{COMMAND_ARROW_EMOJI} `!admin rem all`\n"
                "Remove all bot admins.\n\n"
                f"{COMMAND_ARROW_EMOJI} `!admin list`\n"
                "List all bot admins.\n\n"
                f"{COMMAND_ARROW_EMOJI} `!delete <lottery_id>`\n"
                "Delete one lottery and its related data.\n\n"
                f"{COMMAND_ARROW_EMOJI} `!delete all`\n"
                "Delete all lottery-related data for this server while keeping admins."
            ),
            BRAND_COLOR
        )

    if page == "premium":
        return make_embed(
            f"{PREMIUM_EMOJI} PREMIUM",
            (
                "Commands for premium no-prefix access and premium server access.\n\n"
                "**COMMANDS**\n"
                f"{COMMAND_ARROW_EMOJI} `!prem @user <time>`\n"
                "Give a user premium no-prefix and bot admin permissions.\n\n"
                f"{COMMAND_ARROW_EMOJI} `!prem <guild_id> <time>`\n"
                "Give a server premium no-prefix for everyone.\n\n"
                f"{COMMAND_ARROW_EMOJI} `!prem @user 1m`\n"
                "Example user premium for one month.\n\n"
                f"{COMMAND_ARROW_EMOJI} `!prem <guild_id> 1m`\n"
                "Example server premium for one month."
            ),
            BRAND_COLOR
        )

    return make_embed("❌ Invalid Page", "That help page does not exist.", ERROR_COLOR)


class HelpDropdown(discord.ui.Select):
    def __init__(self, requester: discord.Member, current_page: str = "home"):
        self.requester = requester
        self.current_page = current_page

        options = [
            discord.SelectOption(
                label="HOME",
                description="Main bot overview",
                emoji=HOME_EMOJI,
                value="home",
                default=current_page == "home",
            ),
            discord.SelectOption(
                label="Lottery Channels",
                description="Setup, start, end, reminders, logs, presence",
                emoji=LOTTERY_CHANNELS_EMOJI,
                value="channels",
                default=current_page == "channels",
            ),
            discord.SelectOption(
                label="Lottery Commands",
                description="Claim, tickets, rewards, draw, pray",
                emoji=LOTTERY_COMMANDS_EMOJI,
                value="commands",
                default=current_page == "commands",
            ),
            discord.SelectOption(
                label="Authority",
                description="Bot admin management",
                emoji=AUTHORITY_EMOJI,
                value="authority",
                default=current_page == "authority",
            ),
            discord.SelectOption(
                label="Premium",
                description="Premium no-prefix access",
                emoji=PREMIUM_EMOJI,
                value="premium",
                default=current_page == "premium",
            ),
        ]

        super().__init__(
            placeholder=HELP_PAGE_PLACEHOLDERS.get(current_page, HELP_PAGE_PLACEHOLDERS["home"]),
            min_values=1,
            max_values=1,
            options=options
        )

    async def callback(self, interaction: discord.Interaction):
        if interaction.user.id != self.requester.id:
            await interaction.response.send_message("Use `!help` yourself.", ephemeral=True)
            return

        selected = self.values[0]
        embed = build_help_embed(selected, self.requester)
        await interaction.response.edit_message(embed=embed, view=HelpView(self.requester, selected))


class HelpView(discord.ui.View):
    def __init__(self, requester: discord.Member, current_page: str = "home"):
        super().__init__(timeout=180)
        self.add_item(HelpDropdown(requester, current_page))


# -------------------- Events --------------------

@bot.event
async def on_ready():
    ensure_ticket_layout_table()
    ensure_premium_tables()
    warm_ticket_assets()
    cleanup_expired_premiums_sync(force=True)

    if not premium_cleanup_loop.is_running():
        premium_cleanup_loop.start()

    print(f"Logged in as {bot.user} | ID: {bot.user.id}")
    print("Musafir Lottery is ready.")


@bot.event
async def on_guild_join(guild):
    if not is_allowed_guild(guild.id):
        await guild.leave()


@bot.check
async def global_check(ctx):
    if ctx.author.bot:
        return False

    is_global_winner_command = (
        getattr(ctx, "command", None) is not None
        and ctx.command.name == "winner"
        and is_master(ctx.author.id)
    )

    if is_global_winner_command:
        return True

    if ctx.guild is None:
        return False

    if not is_allowed_guild(ctx.guild.id):
        return False

    if RATE_LIMIT_EXEMPT_ADMINS and is_admin_or_master(ctx.guild.id, ctx.author.id):
        return True

    now = time.time()
    attempts = USER_COMMAND_RATE_LIMITS[ctx.author.id]

    while attempts and now - attempts[0] > RATE_LIMIT_WINDOW_SECONDS:
        attempts.popleft()

    attempts.append(now)

    if len(attempts) <= RATE_LIMIT_ALLOWED_COMMANDS:
        return True

    ctx.security_blocked = True

    if len(attempts) == RATE_LIMIT_WARNING_ATTEMPT:
        try:
            await ctx.send(
                embed=make_embed(
                    "⏳ Rate Limited",
                    "You can only use **2 commands per 100 seconds**. Try again later.",
                    WARNING_COLOR,
                )
            )
        except Exception:
            pass

    return False


@bot.before_invoke
async def before_any_command(ctx):
    lock = USER_COMMAND_LOCKS.get(ctx.author.id)

    if lock is None:
        lock = asyncio.Lock()
        USER_COMMAND_LOCKS[ctx.author.id] = lock

    await lock.acquire()
    ctx._user_command_lock = lock


@bot.after_invoke
async def after_any_command(ctx):
    await send_command_log(ctx)

    lock = getattr(ctx, "_user_command_lock", None)

    if lock and lock.locked():
        lock.release()


@bot.event
async def on_command_error(ctx, error):
    async def send_error_response(*args, **kwargs):
        try:
            await ctx.send(*args, **kwargs)
        except (discord.Forbidden, discord.HTTPException):
            pass

    if isinstance(error, commands.CommandNotFound):
        return

    await send_command_log(ctx, str(error))

    if isinstance(error, commands.CheckFailure):
        if getattr(ctx, "security_blocked", False):
            return
        return

    if isinstance(error, commands.MissingRequiredArgument):
        await send_error_response(
            embed=make_embed(
                "❌ Missing Argument",
                "Please check the command usage using `!help`.",
                ERROR_COLOR
            )
        )
        return

    if isinstance(error, commands.BadArgument):
        await send_error_response(
            embed=make_embed(
                "❌ Invalid Argument",
                "One or more arguments are invalid.",
                ERROR_COLOR
            )
        )
        return

    if isinstance(error, commands.CommandOnCooldown):
        await send_error_response(
            embed=make_embed(
                "⏳ Cooldown",
                f"Try again in **{round(error.retry_after, 1)}s**.",
                WARNING_COLOR
            )
        )
        return

    if isinstance(error, commands.MaxConcurrencyReached):
        await send_error_response(
            embed=make_embed(
                "⚠️ Busy",
                "This command is already running. Try again in a moment.",
                WARNING_COLOR
            )
        )
        return

    print(f"ERROR: {repr(error)}")

    await send_error_response(
        embed=make_embed(
            "❌ Error",
            "Something went wrong while running this command.",
            ERROR_COLOR
        )
    )


# -------------------- Help --------------------

@bot.command(name="help")
@commands.guild_only()
async def help_command(ctx):
    embed = build_help_embed("home", ctx.author)
    view = HelpView(ctx.author)
    await ctx.send(embed=embed, view=view)


@bot.command(name="prefix")
@commands.guild_only()
async def prefix_command(ctx):
    """Show the configured command prefix.

    This command can be invoked as ``!prefix`` or by mentioning the bot,
    for example ``@Musafir Lottery prefix``.
    """
    await ctx.send(
        embed=make_embed(
            "Bot Prefix",
            "Prefix = `!`",
            BRAND_COLOR,
        )
    )


# -------------------- Authority --------------------

@bot.command(name="admin")
@commands.guild_only()
async def admin_command(ctx, action: str = None, target: str = None):
    if not await ensure_master(ctx):
        return

    if not action:
        await ctx.send(
            embed=make_embed(
                "🛡️ AUTHORITY",
                "Use `!admin add @user`, `!admin rem @user`, `!admin rem all`, or `!admin list`."
            )
        )
        return

    action = action.lower()

    if action == "add":
        if not ctx.message.mentions:
            await ctx.send(
                embed=make_embed(
                    "❌ Error",
                    "Mention a user to add as bot admin.",
                    ERROR_COLOR
                )
            )
            return

        member = ctx.message.mentions[0]
        db.add_admin(ctx.guild.id, member.id, ctx.author.id, now_iso())

        await ctx.send(
            embed=make_embed(
                "✅ Admin Added",
                f"{member.mention} has been given bot admin permissions.",
                SUCCESS_COLOR
            )
        )
        return

    if action == "rem":
        if target and target.lower() == "all":
            db.remove_all_admins(ctx.guild.id)

            await ctx.send(
                embed=make_embed(
                    "✅ Admins Removed",
                    "All bot admins have been removed.",
                    SUCCESS_COLOR
                )
            )
            return

        if not ctx.message.mentions:
            await ctx.send(
                embed=make_embed(
                    "❌ Error",
                    "Mention a user to remove from bot admins.",
                    ERROR_COLOR
                )
            )
            return

        member = ctx.message.mentions[0]
        db.remove_admin(ctx.guild.id, member.id)

        await ctx.send(
            embed=make_embed(
                "✅ Admin Removed",
                f"{member.mention} has been removed from bot admins.",
                SUCCESS_COLOR
            )
        )
        return

    if action == "list":
        rows = db.list_admins(ctx.guild.id)

        if not rows:
            await ctx.send(
                embed=make_embed(
                    "🛡️ Bot Admins",
                    "No bot admins found."
                )
            )
            return

        lines = [f"• {mention_user(row['user_id'])}" for row in rows]

        await ctx.send(
            embed=make_embed(
                "🛡️ Bot Admins",
                "\n".join(lines)
            )
        )
        return

    await ctx.send(
        embed=make_embed(
            "❌ Invalid Action",
            "Use `add`, `rem`, or `list`.",
            ERROR_COLOR
        )
    )


# -------------------- Premium Module --------------------

@bot.command(name="prem")
@commands.guild_only()
async def premium_command(ctx, target: str = None, duration: str = None):
    if not await ensure_master(ctx):
        return

    if not target or not duration:
        await ctx.send(
            embed=make_embed(
                f"{PREMIUM_EMOJI} Premium Usage",
                (
                    "Use one of these:\n\n"
                    "``!prem @user 1m`` — give user premium no-prefix + bot admin permissions.\n"
                    "``!prem <guild_id> 1m`` — give that server no-prefix for everyone.\n\n"
                    "Time units: `h` hours, `d` days, `w` weeks, `m` months."
                ),
                BRAND_COLOR,
            )
        )
        return

    try:
        duration_delta, duration_label = parse_premium_duration(duration)
    except ValueError as e:
        await ctx.send(
            embed=make_embed(
                "❌ Invalid Premium Time",
                str(e),
                ERROR_COLOR,
            )
        )
        return

    expires_at_dt = now_ist() + duration_delta
    expires_at = expires_at_dt.isoformat()
    expires_display = expires_at_dt.strftime("%d/%m/%Y %H:%M IST")

    mentioned_member = ctx.message.mentions[0] if ctx.message.mentions else None

    if mentioned_member:
        had_admin_before = db.is_admin(ctx.guild.id, mentioned_member.id)

        set_user_premium(
            mentioned_member.id,
            ctx.guild.id,
            ctx.author.id,
            expires_at,
            had_admin_before,
        )

        db.add_admin(ctx.guild.id, mentioned_member.id, ctx.author.id, now_iso())

        await ctx.send(
            embed=make_embed(
                f"{PREMIUM_EMOJI} User Premium Added",
                (
                    f"{mentioned_member.mention} now has **Premium NP**.\n\n"
                    f"**No-Prefix:** Enabled globally for this user.\n"
                    f"**Bot Admin Permissions:** Added.\n"
                    f"**Duration:** `{duration_label}`\n"
                    f"**Expires:** `{expires_display}`"
                ),
                SUCCESS_COLOR,
            )
        )
        return

    target_id = get_user_id_from_premium_target(target)

    if target_id is None:
        await ctx.send(
            embed=make_embed(
                "❌ Invalid Premium Target",
                "Use `!prem @user 1m` or `!prem <guild_id> 1m`.",
                ERROR_COLOR,
            )
        )
        return

    target_guild = bot.get_guild(target_id)

    if target_guild is not None:
        set_guild_premium(
            target_guild.id,
            ctx.author.id,
            expires_at,
        )

        await ctx.send(
            embed=make_embed(
                f"{PREMIUM_EMOJI} Guild Premium Added",
                (
                    f"Server `{target_guild.name}` now has **Premium NP**.\n\n"
                    f"**Guild ID:** `{target_guild.id}`\n"
                    f"**No-Prefix:** Enabled for everyone in that server only.\n"
                    f"**Admin Permissions:** Not given to everyone.\n"
                    f"**Duration:** `{duration_label}`\n"
                    f"**Expires:** `{expires_display}`"
                ),
                SUCCESS_COLOR,
            )
        )
        return

    # If the numeric target is not a server the bot is in, treat it as a user ID.
    user_id = int(target_id)
    member = ctx.guild.get_member(user_id)
    had_admin_before = db.is_admin(ctx.guild.id, user_id)

    set_user_premium(
        user_id,
        ctx.guild.id,
        ctx.author.id,
        expires_at,
        had_admin_before,
    )

    db.add_admin(ctx.guild.id, user_id, ctx.author.id, now_iso())

    user_display = member.mention if member else mention_user(user_id)

    await ctx.send(
        embed=make_embed(
            f"{PREMIUM_EMOJI} User Premium Added",
            (
                f"{user_display} now has **Premium NP**.\n\n"
                f"**No-Prefix:** Enabled globally for this user.\n"
                f"**Bot Admin Permissions:** Added in this server.\n"
                f"**Duration:** `{duration_label}`\n"
                f"**Expires:** `{expires_display}`"
            ),
            SUCCESS_COLOR,
        )
    )


# -------------------- Lottery Channel Commands --------------------

@bot.command(name="thread")
@commands.guild_only()
async def thread_command(ctx, *, channel_arg: str = None):
    if not await ensure_admin(ctx):
        return

    if channel_arg:
        channel = get_channel_from_arg(ctx.guild, channel_arg)
    else:
        channel = ctx.channel

    if channel is None or not isinstance(channel, discord.TextChannel):
        await ctx.send(
            embed=make_embed(
                "❌ Error",
                "Usage: `!thread [#channel/channel_id/channel_link]`",
                ERROR_COLOR,
            )
        )
        return

    db.set_thread_channel(ctx.guild.id, channel.id)

    await ctx.send(
        embed=make_embed(
            "✅ Thread Channel Set",
            f"Thread fallback channel set to {channel.mention}.",
            SUCCESS_COLOR,
        )
    )


@bot.command(name="start")
@commands.guild_only()
async def start_command(ctx, *, args: str = None):
    if not await ensure_admin(ctx):
        return

    if not args:
        await ctx.send(
            embed=make_embed(
                "❌ Error",
                "Usage: `!start [#channel] <lottery name>`",
                ERROR_COLOR
            )
        )
        return

    target_channel = ctx.channel
    lottery_name = args.strip()

    parts = lottery_name.split(maxsplit=1)

    if parts:
        possible_channel = get_channel_from_arg(ctx.guild, parts[0])

        if possible_channel and isinstance(possible_channel, discord.TextChannel):
            if len(parts) < 2:
                await ctx.send(
                    embed=make_embed(
                        "❌ Error",
                        "Lottery name is required.",
                        ERROR_COLOR
                    )
                )
                return

            target_channel = possible_channel
            lottery_name = parts[1].strip()

    lottery_name = safe_lottery_name(lottery_name)

    if not lottery_name:
        await ctx.send(
            embed=make_embed(
                "❌ Error",
                "Invalid lottery name. Use 1-60 normal characters.",
                ERROR_COLOR
            )
        )
        return

    blueprint_name = get_default_blueprint_path()

    if not blueprint_exists(blueprint_name):
        await ctx.send(
            embed=make_embed(
                "❌ Ticket Blueprint Missing",
                (
                    f"The ticket blueprint file `{blueprint_name}` was not found in the bot folder.\n\n"
                    f"Open `ticket_maker.py`, update `DEFAULT_TICKET_BLUEPRINT`, put that image in the same folder, then run this command again."
                ),
                ERROR_COLOR
            )
        )
        return

    if db.has_active_lottery_in_channel(ctx.guild.id, target_channel.id):
        await ctx.send(
            embed=make_embed(
                "❌ Error",
                f"There is already an active lottery in {target_channel.mention}.",
                ERROR_COLOR
            )
        )
        return

    lottery_id = generate_unique_lottery_id()

    db.create_lottery(
        lottery_id,
        ctx.guild.id,
        target_channel.id,
        lottery_name,
        ctx.author.id,
        now_iso(),
        blueprint_name,
    )

    await ctx.send(
        embed=make_embed(
            "✅ Lottery Started",
            (
                f"**Lottery Name:** `{lottery_name}`\n"
                f"**Lottery ID:** `{lottery_id}`\n"
                f"**Channel:** {target_channel.mention}\n"
                f"**Blueprint:** `{blueprint_name}`\n"
                f"**Started By:** {ctx.author.mention}"
            ),
            SUCCESS_COLOR
        )
    )


@bot.command(name="end")
@commands.guild_only()
async def end_command(ctx, lottery_id: int):
    lottery, lottery_guild = await get_lottery_for_command(ctx, lottery_id)

    if lottery is None:
        return

    if lottery["status"] != "active":
        await ctx.send(
            embed=make_embed("Lottery Already Ended", format_lottery_details(lottery), BRAND_COLOR)
        )
        return

    db.end_lottery(lottery_id, now_iso())
    lottery = db.get_lottery(lottery_id) or lottery

    await ctx.send(
        embed=make_embed(
            "Lottery Ended",
            format_lottery_details(lottery),
            SUCCESS_COLOR,
        )
    )
    return

    if not await ensure_admin(ctx):
        return

    lottery, lottery_guild = await get_lottery_for_command(ctx, lottery_id)

    if lottery is None:
        return

    if lottery["status"] != "active":
        await ctx.send(
            embed=make_embed("Lottery Already Ended", format_lottery_details(lottery), BRAND_COLOR)
        )
        return

    db.end_lottery(lottery_id, now_iso())
    lottery = db.get_lottery(lottery_id) or lottery

    await ctx.send(
        embed=make_embed(
            "Lottery Ended",
            format_lottery_details(lottery),
            SUCCESS_COLOR,
        )
    )
    return

    if not valid_lottery_id(lottery_id):
        await ctx.send(
            embed=make_embed("❌ Error", "Invalid lottery ID.", ERROR_COLOR)
        )
        return

    lottery = db.get_lottery(lottery_id)

    if lottery is None or lottery["guild_id"] != ctx.guild.id:
        await ctx.send(
            embed=make_embed("❌ Error", "Lottery ID not found.", ERROR_COLOR)
        )
        return

    if lottery["status"] != "active":
        await ctx.send(
            embed=make_embed("❌ Error", "That lottery is already ended.", ERROR_COLOR)
        )
        return

    db.end_lottery(lottery_id, now_iso())

    await ctx.send(
        embed=make_embed(
            "✅ Lottery Ended",
            f"Lottery `{lottery_id}` has been ended successfully.",
            SUCCESS_COLOR
        )
    )


@bot.command(name="remset")
@commands.guild_only()
async def remset_command(ctx, name: str = None, *, text: str = None):
    if not await ensure_admin(ctx):
        return

    if not name or not text:
        await ctx.send(
            embed=make_embed(
                "❌ Error",
                "Usage: `!remset <name> <text>`",
                ERROR_COLOR
            )
        )
        return

    name = safe_reminder_name(name)

    if not name:
        await ctx.send(
            embed=make_embed(
                "❌ Error",
                "Reminder name can only contain letters, numbers, `_`, `-` and max 32 characters.",
                ERROR_COLOR
            )
        )
        return

    text = safe_text(text, 1500)

    db.set_reminder(ctx.guild.id, name, text, ctx.author.id, now_iso())

    await ctx.send(
        embed=make_embed(
            "✅ Reminder Set",
            f"Reminder set with the name `{name}`.",
            SUCCESS_COLOR
        )
    )


@bot.command(name="reminder")
@commands.guild_only()
async def reminder_command(ctx, name: str = None, channel_arg: str = None, lottery_id: int = None):
    if not await ensure_admin(ctx):
        return

    if not name or not channel_arg or lottery_id is None:
        await ctx.send(
            embed=make_embed(
                "❌ Error",
                "Usage: `!reminder <name> <channel> <lottery_id>`",
                ERROR_COLOR,
            )
        )
        return

    if not valid_lottery_id(lottery_id):
        await ctx.send(embed=make_embed("❌ Error", "Invalid lottery ID.", ERROR_COLOR))
        return

    name = safe_reminder_name(name)

    if not name:
        await ctx.send(embed=make_embed("❌ Error", "Invalid reminder name.", ERROR_COLOR))
        return

    reminder = db.get_reminder(ctx.guild.id, name)

    if reminder is None:
        await ctx.send(
            embed=make_embed(
                "❌ Error",
                f"No reminder named `{name}` found.",
                ERROR_COLOR,
            )
        )
        return

    channel = get_channel_from_arg(ctx.guild, channel_arg)

    if channel is None:
        await ctx.send(
            embed=make_embed(
                "❌ Error",
                "Please provide a valid channel mention, ID, or link.",
                ERROR_COLOR,
            )
        )
        return

    lottery = db.get_lottery(lottery_id)

    if lottery is None or lottery["guild_id"] != ctx.guild.id:
        await ctx.send(embed=make_embed("❌ Error", "Lottery ID not found.", ERROR_COLOR))
        return

    users = db.get_claimed_users(lottery_id)

    if not users:
        await ctx.send(
            embed=make_embed(
                "❌ Error",
                "No claimed users found for this lottery.",
                ERROR_COLOR,
            )
        )
        return

    success = 0
    failed = 0
    channel_jump_link = f"https://discord.com/channels/{ctx.guild.id}/{channel.id}"

    for row in users:
        member = ctx.guild.get_member(row["user_id"])

        if member is None:
            failed += 1
            continue

        text = reminder["text"].replace("{user}", member.mention)
        text += f"\n\nJoin here: {channel_jump_link}"

        try:
            await member.send(text)
            success += 1
        except Exception:
            failed += 1

    await ctx.send(
        embed=make_embed(
            "✅ Reminder Sent",
            (
                f"Reminder sent successfully to **{success}** users.\n"
                f"Failed to send to **{failed}** users."
            ),
            SUCCESS_COLOR,
        )
    )


@bot.command(name="pchannel")
@commands.guild_only()
async def pchannel_command(ctx, *, args: str = None):
    if not await ensure_admin(ctx):
        return

    if not args:
        await ctx.send(
            embed=make_embed(
                "❌ Error",
                "Usage: `!pchannel [#channel/channel_id/channel_link] <lottery_id>` or `!pchannel <lottery_id>`",
                ERROR_COLOR,
            )
        )
        return

    parts = args.strip().split()

    if not parts[-1].isdigit():
        await ctx.send(
            embed=make_embed(
                "❌ Error",
                "Lottery ID must be the last value. Example: `!pchannel #pray 123456`",
                ERROR_COLOR,
            )
        )
        return

    lottery_id = int(parts[-1])

    if len(parts) >= 2:
        channel = get_channel_from_arg(ctx.guild, parts[0])
    else:
        channel = ctx.channel

    if channel is None or not isinstance(channel, discord.TextChannel):
        await ctx.send(
            embed=make_embed(
                "❌ Error",
                "Pray channel must be a text channel.",
                ERROR_COLOR,
            )
        )
        return

    lottery = db.get_lottery(lottery_id)

    if lottery is None or lottery["guild_id"] != ctx.guild.id:
        await ctx.send(embed=make_embed("❌ Error", "Lottery ID not found.", ERROR_COLOR))
        return

    db.set_pray_channel(lottery_id, ctx.guild.id, channel.id, ctx.author.id, now_iso())

    await ctx.send(
        embed=make_embed(
            "✅ Pray Channel Set",
            f"Pray channel for lottery `{lottery_id}` set to {channel.mention}.",
            SUCCESS_COLOR,
        )
    )


@bot.command(name="pcheck")
@commands.guild_only()
async def pcheck_command(ctx, channel_arg: str = None, lottery_id: int = None):
    if not await ensure_admin(ctx):
        return

    if not channel_arg or lottery_id is None:
        await ctx.send(
            embed=make_embed(
                "❌ Error",
                "Usage: `!pcheck <channel> <lottery_id>`",
                ERROR_COLOR,
            )
        )
        return

    channel = get_channel_from_arg(ctx.guild, channel_arg)

    if channel is None:
        await ctx.send(
            embed=make_embed(
                "❌ Error",
                "Please provide a valid channel mention, ID, or link.",
                ERROR_COLOR,
            )
        )
        return

    lottery = db.get_lottery(lottery_id)

    if lottery is None or lottery["guild_id"] != ctx.guild.id:
        await ctx.send(embed=make_embed("❌ Error", "Lottery ID not found.", ERROR_COLOR))
        return

    db.set_presence_check(lottery_id, ctx.guild.id, channel.id, ctx.author.id, now_iso())

    if isinstance(channel, (discord.VoiceChannel, discord.StageChannel)):
        text = f"Winner presence check for lottery `{lottery_id}` set to {channel.mention}."
    else:
        text = f"Presence check channel saved as {channel.mention}, but it is not voice/stage. Winner check will react ❌."

    await ctx.send(
        embed=make_embed(
            "✅ Presence Check Set",
            text,
            SUCCESS_COLOR,
        )
    )


# -------------------- Claim Logging Commands --------------------

@bot.command(name="logstart")
@commands.guild_only()
async def logstart_command(ctx):
    if not await ensure_admin(ctx):
        return

    db.set_command_log_channel(ctx.guild.id, ctx.channel.id)

    await ctx.send(
        embed=make_embed(
            "Command Logging Started",
            f"Every command executed in this server will be logged in {ctx.channel.mention}.",
            SUCCESS_COLOR,
        )
    )
    return

    lottery = db.get_lottery(lottery_id)

    if lottery is None or lottery["guild_id"] != ctx.guild.id:
        await ctx.send(embed=make_embed("❌ Error", "Lottery ID not found.", ERROR_COLOR))
        return

    db.set_log_channel_for_lottery(
        lottery_id=lottery_id,
        guild_id=ctx.guild.id,
        channel_id=ctx.channel.id,
        started_by=ctx.author.id,
        started_at=now_iso()
    )

    await ctx.send(
        embed=make_embed(
            "✅ Claim Logging Started",
            (
                f"Claim logging started for lottery `{lottery_id}`.\n"
                f"Logs will be sent in {ctx.channel.mention}."
            ),
            SUCCESS_COLOR
        )
    )


@bot.command(name="logoff")
@commands.guild_only()
async def logoff_command(ctx):
    if not await ensure_admin(ctx):
        return

    db.clear_command_log_channel(ctx.guild.id)

    await ctx.send(
        embed=make_embed(
            "Command Logging Stopped",
            "Command logging has been stopped for this server.",
            SUCCESS_COLOR,
        )
    )
    return

    lottery = db.get_lottery(lottery_id)

    if lottery is None or lottery["guild_id"] != ctx.guild.id:
        await ctx.send(embed=make_embed("❌ Error", "Lottery ID not found.", ERROR_COLOR))
        return

    db.disable_log_for_lottery(
        lottery_id=lottery_id,
        guild_id=ctx.guild.id,
        stopped_by=ctx.author.id,
        stopped_at=now_iso()
    )

    await ctx.send(
        embed=make_embed(
            "✅ Claim Logging Stopped",
            f"Claim logging stopped for lottery `{lottery_id}`.",
            SUCCESS_COLOR
        )
    )


# -------------------- User Commands --------------------

@bot.command(name="lid")
@commands.guild_only()
async def lottery_id_command(ctx):
    lottery = db.get_active_lottery_by_channel(ctx.guild.id, ctx.channel.id)

    if lottery is None:
        await ctx.send(
            embed=make_embed(
                "❌ No Active Lottery",
                "There is no active lottery going on in this channel.",
                ERROR_COLOR,
            )
        )
        return

    await ctx.send(
        embed=make_embed(
            "🎟️ Active Lottery ID",
            (
                f"**Lottery Name:** `{lottery['name']}`\n"
                f"**Lottery ID:** `{lottery['lottery_id']}`\n"
                f"**Channel:** {ctx.channel.mention}"
            ),
            BRAND_COLOR,
        )
    )


@bot.command(name="claim")
@commands.guild_only()
async def claim_command(ctx):
    lottery = db.get_active_lottery_by_channel(ctx.guild.id, ctx.channel.id)

    if lottery is None:
        await ctx.send("There is no active lottery in this channel.")
        return

    lottery_id = lottery["lottery_id"]

    async with get_lock(f"claim-lottery:{lottery_id}"):
        claim_time_text = nice_time()
        claim, created = db.reserve_claim(
            lottery_id=lottery_id,
            guild_id=ctx.guild.id,
            user_id=ctx.author.id,
            claim_time=now_iso(),
            delivery_mode="reserved",
        )

        if not created:
            await ctx.send(
                f"{ctx.author.mention} U have already claimed the ticket | Ticket No. : `#{claim['ticket_no']:05d}`"
            )
            return

        ticket_no = claim["ticket_no"]

    delivery_mode, error = await send_ticket(ctx.author, lottery, ticket_no, claim_time_text)

    if delivery_mode is None:
        db.execute(
            "DELETE FROM claims WHERE lottery_id = ? AND user_id = ? AND delivery_mode = 'reserved'",
            (lottery_id, ctx.author.id),
        )
        await ctx.send(f"{ctx.author.mention} ticket could not be delivered. {error}")
        return

    if delivery_mode == "dm":
        response_text = f"Congrats {ctx.author.mention}!!! Your ticket number is `#{ticket_no:05d}` sent to your dms successfully!"
    else:
        response_text = f"Congrats {ctx.author.mention}!!! Your ticket number is `#{ticket_no:05d}` sent to your private thread because your DMs are closed!"

    await asyncio.gather(
        ctx.send(response_text),
        send_claim_log(ctx.guild, lottery, ctx.author, ticket_no),
        asyncio.to_thread(
            db.execute,
            "UPDATE claims SET delivery_mode = ? WHERE lottery_id = ? AND user_id = ?",
            (delivery_mode, lottery_id, ctx.author.id),
        ),
        return_exceptions=True,
    )


@bot.command(name="pray")
@commands.guild_only()
async def pray_command(ctx):
    row = db.get_active_lottery_for_pray_channel(ctx.guild.id, ctx.channel.id)

    if row is None:
        await ctx.send(
            embed=make_embed(
                "❌ Error",
                "This is not a valid pray channel for any active lottery.",
                ERROR_COLOR
            )
        )
        return

    lottery_id = row["lottery_id"]

    claim = db.get_claim(lottery_id, ctx.author.id)

    if claim is None:
        await ctx.send(
            embed=make_embed(
                "❌ Error",
                "You have not claimed a ticket for this lottery.",
                ERROR_COLOR
            )
        )
        return

    pray_data = db.get_pray_data(lottery_id, ctx.author.id)

    if pray_data and pray_data["last_pray_at"]:
        last_pray = datetime.fromisoformat(pray_data["last_pray_at"])
        next_time = last_pray + timedelta(minutes=5)
        now_dt = now_ist()

        if now_dt < next_time:
            remaining = next_time - now_dt
            mins, secs = divmod(int(remaining.total_seconds()), 60)

            await ctx.send(
                embed=make_embed(
                    "⏳ Pray Cooldown",
                    f"You can pray again in **{mins}m {secs}s**.",
                    WARNING_COLOR
                )
            )
            return

    points = db.add_pray_point(lottery_id, ctx.guild.id, ctx.author.id, now_iso())

    await ctx.send(
        embed=make_embed(
            "🙏 Pray Successful",
            f"{ctx.author.mention}, your luck increased by **1**.\nCurrent luck points: **{points}**",
            SUCCESS_COLOR
        )
    )


# -------------------- Lottery Commands --------------------

@bot.command(name="tickets")
@commands.guild_only()
async def tickets_command(ctx, lottery_id: int):
    lottery, lottery_guild = await get_lottery_for_command(ctx, lottery_id)

    if lottery is None:
        return

    total = db.get_claim_count(lottery_id)

    await ctx.send(
        embed=make_embed(
            "Total Tickets",
            f"Lottery `{lottery_id}` has **{total}** claimed ticket(s).",
            BRAND_COLOR
        )
    )
    return

    if not await ensure_admin(ctx):
        return

    lottery = db.get_lottery(lottery_id)

    if lottery is None or lottery["guild_id"] != ctx.guild.id:
        await ctx.send(embed=make_embed("❌ Error", "Lottery ID not found.", ERROR_COLOR))
        return

    total = db.get_claim_count(lottery_id)

    await ctx.send(
        embed=make_embed(
            "🎟️ Total Tickets",
            f"Lottery `{lottery_id}` currently has **{total}** claimed ticket(s).",
            BRAND_COLOR
        )
    )


@bot.command(name="reward")
@commands.guild_only()
async def reward_command(ctx, position: int = None, *, rest: str = None):
    if position is None or not rest:
        await ctx.send("Usage: `!reward <position> <reward> <lottery_id>`")
        return

    if not valid_position(position):
        await ctx.send("Invalid position.")
        return

    parts = rest.rsplit(" ", 1)

    if len(parts) != 2 or not parts[1].isdigit():
        await ctx.send("Usage: `!reward <position> <reward> <lottery_id>`")
        return

    reward_text = safe_text(parts[0], 300)
    lottery_id = int(parts[1])
    lottery, lottery_guild = await get_lottery_for_command(ctx, lottery_id)

    if lottery is None:
        return

    old_reward = db.get_reward(lottery_id, position)

    if old_reward == reward_text:
        await ctx.send(
            embed=make_embed(
                "Reward Details",
                f"Lottery `{lottery_id}` position **{position}** reward is already **{reward_text}**.",
                BRAND_COLOR,
            )
        )
        return

    db.set_reward(lottery_id, position, reward_text)

    await ctx.send(
        f"Reward for position **{position}** in lottery `{lottery_id}` set to **{reward_text}**."
    )
    return

    if not await ensure_admin(ctx):
        return

    if position is None or not rest:
        await ctx.send("Usage: `,reward <position> <reward> <lottery_id>`")
        return

    if not valid_position(position):
        await ctx.send("Invalid position.")
        return

    parts = rest.rsplit(" ", 1)

    if len(parts) != 2 or not parts[1].isdigit():
        await ctx.send("Usage: `,reward <position> <reward> <lottery_id>`")
        return

    reward_text = safe_text(parts[0], 300)
    lottery_id = int(parts[1])

    if not valid_lottery_id(lottery_id):
        await ctx.send("Invalid lottery ID.")
        return

    lottery = db.get_lottery(lottery_id)
    lottery_guild = bot.get_guild(int(lottery["guild_id"])) if lottery else None

    if lottery is None or lottery_guild is None:
        await ctx.send("Lottery ID not found.")
        return

    db.set_reward(lottery_id, position, reward_text)

    await ctx.send(
        f"Reward for position **{position}** in lottery `{lottery_id}` set to **{reward_text}**."
    )


@bot.command(name="dstart")
@commands.guild_only()
async def dstart_command(ctx, lottery_id: int):
    lottery, lottery_guild = await get_lottery_for_command(ctx, lottery_id)

    if lottery is None:
        return

    session = db.get_draw_session(ctx.guild.id, ctx.channel.id)

    if session and int(session["lottery_id"]) == int(lottery_id):
        await ctx.send(
            embed=make_embed(
                "Draw Session Details",
                f"This channel is already set to draw for lottery `{lottery_id}`.",
                BRAND_COLOR,
            )
        )
        return

    db.start_draw_session(ctx.guild.id, ctx.channel.id, lottery_id, now_iso())

    await ctx.send(
        embed=make_embed(
            "Draw Started",
            f"This channel is now set to draw for lottery `{lottery_id}`.",
            SUCCESS_COLOR
        )
    )
    return

    if not await ensure_admin(ctx):
        return

    lottery = db.get_lottery(lottery_id)

    if lottery is None or lottery["guild_id"] != ctx.guild.id:
        await ctx.send(embed=make_embed("❌ Error", "Lottery ID not found.", ERROR_COLOR))
        return

    db.start_draw_session(ctx.guild.id, ctx.channel.id, lottery_id, now_iso())

    await ctx.send(
        embed=make_embed(
            "✅ Draw Started",
            f"This channel is now set to draw for lottery `{lottery_id}`.",
            SUCCESS_COLOR
        )
    )


@bot.command(name="dend")
@commands.guild_only()
async def dend_command(ctx, lottery_id: int):
    if not await ensure_admin(ctx):
        return

    session = db.get_draw_session(ctx.guild.id, ctx.channel.id)

    if session is None or session["lottery_id"] != lottery_id:
        await ctx.send(
            embed=make_embed(
                "❌ Error",
                "This channel is not currently drawing for that lottery ID.",
                ERROR_COLOR
            )
        )
        return

    db.end_draw_session(ctx.guild.id, ctx.channel.id)

    await ctx.send(
        embed=make_embed(
            "✅ Draw Ended",
            f"Draw ended for lottery `{lottery_id}`. `!dlist {lottery_id}` will now show saved data.",
            SUCCESS_COLOR
        )
    )


@bot.command(name="draw")
@commands.guild_only()
@commands.max_concurrency(1, per=commands.BucketType.channel, wait=False)
async def draw_command(ctx, position: str = None):
    if not await ensure_admin(ctx):
        return

    try:
        position = parse_position_or_all(position)
    except ValueError as e:
        await ctx.send(str(e) + " Usage: `!draw <position>` or `!draw all`")
        return

    session = db.get_draw_session(ctx.guild.id, ctx.channel.id)

    if session is None:
        await ctx.send(
            embed=make_embed(
                "❌ Error",
                "No active draw session in this channel. Use `!dstart <lottery_id>` first.",
                ERROR_COLOR
            )
        )
        return

    lottery_id = session["lottery_id"]

    if position == "all":
        await draw_all_positions(ctx, lottery_id)
        return

    async with get_lock(f"draw:{lottery_id}"):
        existing_winner = db.get_winner(lottery_id, position)

        if existing_winner:
            winner_id = existing_winner["user_id"]
            reward_text = existing_winner["reward"]
            member = ctx.guild.get_member(winner_id)
            mention = member.mention if member else mention_user(winner_id)
            msg = await ctx.send(f"{position}) Congratulations {mention} !!! You have won **{reward_text}** .")

            if member:
                await apply_presence_check(ctx, lottery_id, member, msg)

            return

        claimed_rows = db.get_claimed_users(lottery_id)
        all_claimed_user_ids = [r["user_id"] for r in claimed_rows]

        already_won_ids = set(db.get_winner_user_ids(lottery_id))
        eligible = [uid for uid in all_claimed_user_ids if uid not in already_won_ids]

        if not eligible:
            await ctx.send("No eligible users left to draw.")
            return

        winner_id = random.choice(eligible)
        reward_text = db.get_reward(lottery_id, position)

        db.set_winner(
            lottery_id,
            position,
            winner_id,
            reward_text,
            ctx.author.id,
            now_iso(),
            forced=0
        )

    member = ctx.guild.get_member(winner_id)
    mention = member.mention if member else mention_user(winner_id)

    msg = await ctx.send(f"{position}) Congratulations {mention} !!! You have won **{reward_text}** .")

    if member:
        await apply_presence_check(ctx, lottery_id, member, msg)


@bot.command(name="reroll")
@commands.guild_only()
@commands.max_concurrency(1, per=commands.BucketType.channel, wait=False)
async def reroll_command(ctx, position: str = None):
    if not await ensure_admin(ctx):
        return

    try:
        position = parse_position_or_all(position)
    except ValueError as e:
        await ctx.send(str(e) + " Usage: `!reroll <position>` or `!reroll all`")
        return

    session = db.get_draw_session(ctx.guild.id, ctx.channel.id)

    if session is None:
        await ctx.send("No active draw session in this channel. Use `!dstart <lottery_id>` first.")
        return

    lottery_id = session["lottery_id"]

    if position == "all":
        await reroll_all_positions(ctx, lottery_id)
        return

    async with get_lock(f"draw:{lottery_id}"):
        old_winner = db.get_winner(lottery_id, position)

        if old_winner is None:
            await ctx.send("No winner exists for that position yet.")
            return

        claimed_rows = db.get_claimed_users(lottery_id)
        all_claimed_user_ids = [r["user_id"] for r in claimed_rows]

        already_won_other_positions = set(
            db.get_winner_user_ids_except_position(lottery_id, position)
        )

        old_winner_id = old_winner["user_id"]

        eligible = [
            uid
            for uid in all_claimed_user_ids
            if uid not in already_won_other_positions and uid != old_winner_id
        ]

        if not eligible:
            await ctx.send("No alternate eligible users found for reroll.")
            return

        winner_id = random.choice(eligible)
        reward_text = db.get_reward(lottery_id, position)

        db.set_winner(
            lottery_id,
            position,
            winner_id,
            reward_text,
            ctx.author.id,
            now_iso(),
            forced=0
        )

    member = ctx.guild.get_member(winner_id)
    mention = member.mention if member else mention_user(winner_id)

    msg = await ctx.send(f"{position}) Congratulations {mention} !!! You have won **{reward_text}** .")

    if member:
        await apply_presence_check(ctx, lottery_id, member, msg)


@bot.command(name="dlist")
@commands.guild_only()
async def dlist_command(ctx, lottery_id: int):
    lottery, lottery_guild = await get_lottery_for_command(ctx, lottery_id)

    if lottery is None:
        return

    winners = db.list_winners(lottery_id)

    if not winners:
        await ctx.send(
            embed=make_embed(
                "Winner List",
                f"No winners found for lottery `{lottery_id}`.",
                WARNING_COLOR,
            )
        )
        return

    lines = [
        f"{row['position']}) {mention_user(row['user_id'])} - {row['reward']}"
        for row in winners
    ]

    await send_winner_list(
        ctx,
        "Winner List",
        f"Lottery `{lottery_id}` winners:",
        lines,
    )
    return

    if not await ensure_admin(ctx):
        return

    lottery = db.get_lottery(lottery_id)

    if lottery is None or lottery["guild_id"] != ctx.guild.id:
        await ctx.send("Lottery ID not found.")
        return

    winners = db.list_winners(lottery_id)

    if not winners:
        await ctx.send("No winners found for this lottery.")
        return

    lines = []

    for row in winners:
        lines.append(f"{row['position']} {mention_user(row['user_id'])} - {row['reward']}")

    await ctx.send("\n".join(lines))



# -------------------- Delete / Ticket Layout Commands --------------------

@bot.command(name="delete")
@commands.guild_only()
async def delete_lottery_command(ctx, *, target: str = None):
    if not await ensure_admin(ctx):
        return

    if not target:
        await ctx.send(
            embed=make_embed(
                "❌ Error",
                "Usage: `!delete <lottery_id>` or `!delete all`",
                ERROR_COLOR,
            )
        )
        return

    target = target.strip()

    if target.lower() == "all":
        deleted_rows = delete_all_lottery_data(ctx.guild.id)

        await ctx.send(
            embed=make_embed(
                "🗑️ All Lottery Data Deleted",
                (
                    "Deleted every lottery-related database row for this server.\n\n"
                    "**Admins data was not deleted.**\n"
                    f"**Rows affected:** `{deleted_rows}`"
                ),
                SUCCESS_COLOR,
            )
        )
        return

    try:
        lottery_id = int(target)
    except ValueError:
        await ctx.send(
            embed=make_embed(
                "❌ Error",
                "Usage: `!delete <lottery_id>` or `!delete all`",
                ERROR_COLOR,
            )
        )
        return

    deleted_rows = delete_single_lottery_data(ctx.guild.id, lottery_id)

    await ctx.send(
        embed=make_embed(
            "🗑️ Lottery Deleted",
            (
                f"Deleted data for lottery ID: `{lottery_id}`\n"
                f"**Rows affected:** `{deleted_rows}`"
            ),
            SUCCESS_COLOR,
        )
    )


async def update_ticket_layout_command(ctx, part: str, title: str, raw_values: str):
    if not await ensure_admin(ctx):
        return

    try:
        x, y, height, width = parse_ticket_layout_values(raw_values)
    except ValueError as e:
        await ctx.send(
            embed=make_embed(
                "❌ Invalid Layout Values",
                (
                    f"{e}\n\n"
                    f"Usage: `{ctx.prefix}{ctx.command.name} x,y,height,width`\n"
                    f"Example: `{ctx.prefix}{ctx.command.name} 1200,400,75,280`"
                ),
                ERROR_COLOR,
            )
        )
        return

    updated_values = update_ticket_layout(
        ctx.guild.id,
        part,
        x=x,
        y=y,
        width=width,
        height=height,
    )

    await ctx.send(
        embed=make_embed(
            f"✅ {title} Position Updated",
            (
                f"Updated ticket layout for **{title}**.\n\n"
                f"{format_ticket_layout_values(updated_values)}\n\n"
                "Use `null` to keep any old/default value unchanged."
            ),
            SUCCESS_COLOR,
        )
    )


@bot.command(name="pfp")
@commands.guild_only()
async def pfp_position_command(ctx, *, values: str = None):
    await update_ticket_layout_command(ctx, "pfp", "Profile Picture", values)


@bot.command(name="uname")
@commands.guild_only()
async def username_position_command(ctx, *, values: str = None):
    await update_ticket_layout_command(ctx, "uname", "Username", values)


@bot.command(name="tnum")
@commands.guild_only()
async def ticket_number_position_command(ctx, *, values: str = None):
    await update_ticket_layout_command(ctx, "tnum", "Ticket Number", values)


@bot.command(name="dtime")
@commands.guild_only()
async def date_time_position_command(ctx, *, values: str = None):
    await update_ticket_layout_command(ctx, "dtime", "Date-Time", values)


@bot.command(name="position")
@commands.guild_only()
async def show_ticket_position_command(ctx, entity: str = None):
    if not await ensure_admin(ctx):
        return

    if not entity:
        await ctx.send(
            embed=make_embed(
                "âŒ Error",
                "Usage: `!position <pfp|uname|tnum|dtime>`",
                ERROR_COLOR,
            )
        )
        return

    entity = entity.strip().lower()

    if entity not in TICKET_LAYOUT_PARTS:
        await ctx.send(
            embed=make_embed(
                "âŒ Invalid Entity",
                "Use one of these: `pfp`, `uname`, `tnum`, `dtime`.",
                ERROR_COLOR,
            )
        )
        return

    try:
        title, values = get_effective_ticket_layout_part(ctx.guild.id, entity)
    except FileNotFoundError as e:
        await ctx.send(
            embed=make_embed(
                "âŒ Ticket Blueprint Missing",
                str(e),
                ERROR_COLOR,
            )
        )
        return

    await ctx.send(
        embed=make_embed(
            f"{title} Position",
            (
                f"Entity: `{entity}`\n"
                f"{format_resolved_ticket_layout_values(values)}"
            ),
            BRAND_COLOR,
        )
    )


# -------------------- Backup / Export --------------------

@bot.command(name="dbbackup")
@commands.guild_only()
async def dbbackup_command(ctx):
    if not await ensure_master(ctx):
        return

    os.makedirs("backups", exist_ok=True)

    timestamp = datetime.now(IST).strftime("%d-%m-%y_%H-%M-%S")
    backup_path = f"backups/lottery_backup_{timestamp}.db"

    source = sqlite3.connect(DATABASE_PATH)
    destination = sqlite3.connect(backup_path)

    try:
        source.backup(destination)
    finally:
        destination.close()
        source.close()

    try:
        with open(backup_path, "rb") as backup_file:
            await ctx.author.send(
                content="Here is your secure SQLite database backup.",
                file=discord.File(backup_file, filename=f"lottery_backup_{timestamp}.db"),
            )

        await ctx.send(
            embed=make_embed(
                "✅ Backup Created",
                "Database backup has been sent to your DMs.",
                SUCCESS_COLOR
            )
        )

    except discord.Forbidden:
        await ctx.send(
            embed=make_embed(
                "❌ DM Failed",
                "Your DMs are closed. I will not send the database backup publicly.",
                ERROR_COLOR
            )
        )
    finally:
        try:
            os.remove(backup_path)
        except FileNotFoundError:
            pass


@bot.command(name="export")
@commands.guild_only()
async def export_lottery_command(ctx, lottery_id: int):
    if not await ensure_admin(ctx):
        return

    lottery = db.get_lottery(lottery_id)

    if lottery is None or lottery["guild_id"] != ctx.guild.id:
        await ctx.send(
            embed=make_embed(
                "❌ Error",
                "Lottery ID not found.",
                ERROR_COLOR
            )
        )
        return

    os.makedirs("exports", exist_ok=True)

    timestamp = datetime.now(IST).strftime("%d-%m-%y_%H-%M-%S")
    export_folder = tempfile.mkdtemp(prefix=f"lottery_{lottery_id}_")
    zip_path = f"exports/lottery_export_{lottery_id}_{timestamp}.zip"

    claims = db.fetchall("""
    SELECT lottery_id, guild_id, user_id, ticket_no, claim_time, delivery_mode
    FROM claims
    WHERE lottery_id = ?
    ORDER BY ticket_no ASC
    """, (lottery_id,))

    winners = db.fetchall("""
    SELECT lottery_id, position, user_id, reward, chosen_by, chosen_at, forced
    FROM winners
    WHERE lottery_id = ?
    ORDER BY position ASC
    """, (lottery_id,))

    rewards = db.fetchall("""
    SELECT lottery_id, position, reward
    FROM rewards
    WHERE lottery_id = ?
    ORDER BY position ASC
    """, (lottery_id,))

    pray_points = db.fetchall("""
    SELECT lottery_id, guild_id, user_id, points, last_pray_at
    FROM pray_points
    WHERE lottery_id = ?
    ORDER BY points DESC
    """, (lottery_id,))

    def write_csv(filename, rows):
        path = os.path.join(export_folder, filename)

        with open(path, "w", newline="", encoding="utf-8") as f:
            if not rows:
                f.write("No data found\n")
                return path

            headers = rows[0].keys()
            writer = csv.DictWriter(f, fieldnames=headers)
            writer.writeheader()

            for row in rows:
                writer.writerow(dict(row))

        return path

    files = [
        write_csv("claims.csv", claims),
        write_csv("winners.csv", winners),
        write_csv("rewards.csv", rewards),
        write_csv("pray_points.csv", pray_points),
    ]

    info_path = os.path.join(export_folder, "lottery_info.txt")

    with open(info_path, "w", encoding="utf-8") as f:
        f.write(f"Lottery ID: {lottery['lottery_id']}\n")
        f.write(f"Name: {lottery['name']}\n")
        f.write(f"Status: {lottery['status']}\n")
        f.write(f"Channel ID: {lottery['channel_id']}\n")
        f.write(f"Ticket Blueprint: {lottery['ticket_blueprint']}\n")
        f.write(f"Started By: {lottery['started_by']}\n")
        f.write(f"Started At: {lottery['started_at']}\n")
        f.write(f"Ended At: {lottery['ended_at']}\n")

    files.append(info_path)

    with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as zipf:
        for path in files:
            zipf.write(path, arcname=os.path.basename(path))

    shutil.rmtree(export_folder, ignore_errors=True)

    try:
        with open(zip_path, "rb") as export_file:
            await ctx.author.send(
                content=f"Here is the export for lottery `{lottery_id}`.",
                file=discord.File(export_file, filename=f"lottery_export_{lottery_id}_{timestamp}.zip"),
            )

        await ctx.send(
            embed=make_embed(
                "✅ Export Created",
                f"Lottery `{lottery_id}` export has been sent to your DMs.",
                SUCCESS_COLOR
            )
        )

    except discord.Forbidden:
        await ctx.send(
            embed=make_embed(
                "❌ DM Failed",
                "Your DMs are closed. I will not send exports publicly for security.",
                ERROR_COLOR
            )
        )
    finally:
        try:
            os.remove(zip_path)
        except FileNotFoundError:
            pass


# -------------------- Hidden BOT_MASTER Command --------------------

@bot.command(name="winner", hidden=True)
async def force_winner_command(ctx, user_id: int, position: int, lottery_id: int):
    if not is_master(ctx.author.id):
        return

    if not valid_position(position):
        await ctx.send("Invalid position.")
        return

    lottery = db.get_lottery(lottery_id)

    if lottery is None:
        await ctx.send("Lottery ID not found in the SQLite database.")
        return

    if lottery["status"] != "active":
        await ctx.send("That lottery is not active.")
        return

    lottery_guild = bot.get_guild(int(lottery["guild_id"]))

    if lottery_guild is None:
        await ctx.send("I cannot access the server that owns this lottery.")
        return

    claim = db.get_claim(lottery_id, user_id)

    if claim is None:
        await ctx.send("That user has not claimed a ticket for this lottery.")
        return

    reward_text = db.get_reward(lottery_id, position)

    db.set_winner(
        lottery_id,
        position,
        user_id,
        reward_text,
        ctx.author.id,
        now_iso(),
        forced=1
    )

    member = lottery_guild.get_member(user_id)
    mention = member.mention if member else mention_user(user_id)

    msg = await ctx.send(f"{position}) Congratulations {mention} !!! You have won **{reward_text}** .")

    if member:
        await apply_presence_check(ctx, lottery_id, member, msg)


# -------------------- Run --------------------

if not TOKEN:
    raise RuntimeError("DISCORD_TOKEN is missing in .env")

if not BOT_MASTER_ID:
    raise RuntimeError("BOT_MASTER_ID is missing in .env")

bot.run(TOKEN)
