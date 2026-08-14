import os
import sqlite3
import threading
import time
from datetime import datetime, timedelta, timezone


class Database:
    def __init__(self, path: str = "lottery.db"):
        self.conn = sqlite3.connect(path, check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        self._lock = threading.RLock()

        self._configure_sqlite()

        self.setup()

    def execute(self, query, params=()):
        with self._lock:
            return self._execute_sqlite(query, params)

    def fetchone(self, query, params=()):
        with self._lock:
            return self.conn.execute(query, params).fetchone()

    def fetchall(self, query, params=()):
        with self._lock:
            return self.conn.execute(query, params).fetchall()

    def _configure_sqlite(self):
        self.conn.execute("PRAGMA journal_mode=WAL;")
        self.conn.execute("PRAGMA synchronous=NORMAL;")
        self.conn.execute("PRAGMA foreign_keys=ON;")
        self.conn.execute("PRAGMA busy_timeout=30000;")
        self.conn.execute("PRAGMA temp_store=MEMORY;")
        self.conn.execute("PRAGMA cache_size=-20000;")
        self.conn.execute("PRAGMA mmap_size=67108864;")
        self.conn.execute("PRAGMA journal_size_limit=67108864;")

    def _execute_sqlite(self, query, params=()):
        for attempt in range(6):
            try:
                cur = self.conn.execute(query, params)
                self.conn.commit()
                return cur
            except sqlite3.OperationalError as e:
                if "locked" not in str(e).lower() or attempt == 5:
                    raise
                time.sleep(0.1 * (attempt + 1))

    def _ensure_column(self, table_name: str, column_name: str, alter_sql: str):
        rows = self.fetchall(f"PRAGMA table_info({_quote_identifier(table_name)})")
        existing_columns = {row["name"] for row in rows}

        if column_name not in existing_columns:
            self.execute(alter_sql)

    def setup(self):
        self.execute("""
        CREATE TABLE IF NOT EXISTS guild_settings (
            guild_id INTEGER PRIMARY KEY,
            thread_channel_id INTEGER,
            command_log_channel_id INTEGER
        )
        """)

        self._ensure_column(
            "guild_settings",
            "command_log_channel_id",
            "ALTER TABLE guild_settings ADD COLUMN command_log_channel_id INTEGER"
        )

        self.execute("""
        CREATE TABLE IF NOT EXISTS bot_admins (
            guild_id INTEGER NOT NULL,
            user_id INTEGER NOT NULL,
            added_by INTEGER NOT NULL,
            added_at TEXT NOT NULL,
            PRIMARY KEY (guild_id, user_id)
        )
        """)

        self.execute("""
        CREATE TABLE IF NOT EXISTS lotteries (
            lottery_id INTEGER PRIMARY KEY,
            guild_id INTEGER NOT NULL,
            channel_id INTEGER NOT NULL,
            name TEXT NOT NULL,
            status TEXT NOT NULL,
            started_by INTEGER NOT NULL,
            started_at TEXT NOT NULL,
            ended_at TEXT,
            ticket_blueprint TEXT
        )
        """)

        self._ensure_column(
            "lotteries",
            "ticket_blueprint",
            "ALTER TABLE lotteries ADD COLUMN ticket_blueprint TEXT"
        )

        self.execute("""
        CREATE TABLE IF NOT EXISTS reminders (
            guild_id INTEGER NOT NULL,
            name TEXT NOT NULL,
            text TEXT NOT NULL,
            created_by INTEGER NOT NULL,
            created_at TEXT NOT NULL,
            PRIMARY KEY (guild_id, name)
        )
        """)

        self.execute("""
        CREATE TABLE IF NOT EXISTS claims (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            lottery_id INTEGER NOT NULL,
            guild_id INTEGER NOT NULL,
            user_id INTEGER NOT NULL,
            ticket_no INTEGER NOT NULL,
            claim_time TEXT NOT NULL,
            delivery_mode TEXT NOT NULL,
            UNIQUE (lottery_id, user_id),
            UNIQUE (lottery_id, ticket_no)
        )
        """)

        self.execute("""
        CREATE TABLE IF NOT EXISTS pray_channels (
            lottery_id INTEGER PRIMARY KEY,
            guild_id INTEGER NOT NULL,
            channel_id INTEGER NOT NULL,
            set_by INTEGER NOT NULL,
            set_at TEXT NOT NULL
        )
        """)

        self.execute("""
        CREATE TABLE IF NOT EXISTS pray_points (
            lottery_id INTEGER NOT NULL,
            guild_id INTEGER NOT NULL,
            user_id INTEGER NOT NULL,
            points INTEGER NOT NULL DEFAULT 0,
            last_pray_at TEXT,
            PRIMARY KEY (lottery_id, user_id)
        )
        """)

        self.execute("""
        CREATE TABLE IF NOT EXISTS rewards (
            lottery_id INTEGER NOT NULL,
            position INTEGER NOT NULL,
            reward TEXT NOT NULL,
            PRIMARY KEY (lottery_id, position)
        )
        """)

        self.execute("""
        CREATE TABLE IF NOT EXISTS winners (
            lottery_id INTEGER NOT NULL,
            position INTEGER NOT NULL,
            user_id INTEGER NOT NULL,
            reward TEXT NOT NULL,
            chosen_by INTEGER NOT NULL,
            chosen_at TEXT NOT NULL,
            forced INTEGER NOT NULL DEFAULT 0,
            PRIMARY KEY (lottery_id, position)
        )
        """)

        self.execute("""
        CREATE TABLE IF NOT EXISTS draw_sessions (
            guild_id INTEGER NOT NULL,
            channel_id INTEGER NOT NULL,
            lottery_id INTEGER NOT NULL,
            active INTEGER NOT NULL,
            started_at TEXT NOT NULL,
            PRIMARY KEY (guild_id, channel_id)
        )
        """)

        self.execute("""
        CREATE TABLE IF NOT EXISTS presence_checks (
            lottery_id INTEGER PRIMARY KEY,
            guild_id INTEGER NOT NULL,
            channel_id INTEGER NOT NULL,
            set_by INTEGER NOT NULL,
            set_at TEXT NOT NULL
        )
        """)

        self.execute("""
        CREATE TABLE IF NOT EXISTS lottery_logs (
            lottery_id INTEGER PRIMARY KEY,
            guild_id INTEGER NOT NULL,
            channel_id INTEGER NOT NULL,
            active INTEGER NOT NULL DEFAULT 1,
            started_by INTEGER NOT NULL,
            started_at TEXT NOT NULL,
            stopped_by INTEGER,
            stopped_at TEXT
        )
        """)

        self.execute("""
        CREATE TABLE IF NOT EXISTS premium_users (
            user_id INTEGER PRIMARY KEY,
            expires_at TEXT NOT NULL,
            assigned_by INTEGER NOT NULL,
            assigned_at TEXT NOT NULL,
            admin_guild_id INTEGER,
            had_admin_before INTEGER DEFAULT 0
        )
        """)

        self.execute("""
        CREATE TABLE IF NOT EXISTS premium_guilds (
            guild_id INTEGER PRIMARY KEY,
            expires_at TEXT NOT NULL,
            assigned_by INTEGER NOT NULL,
            assigned_at TEXT NOT NULL
        )
        """)

        self.execute("""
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

        self.execute("CREATE INDEX IF NOT EXISTS idx_lotteries_guild_channel_status ON lotteries (guild_id, channel_id, status)")
        self.execute("CREATE INDEX IF NOT EXISTS idx_lotteries_status_started ON lotteries (status, started_at)")
        self.execute("CREATE INDEX IF NOT EXISTS idx_claims_lottery_user ON claims (lottery_id, user_id)")
        self.execute("CREATE INDEX IF NOT EXISTS idx_claims_lottery_ticket ON claims (lottery_id, ticket_no)")
        self.execute("CREATE INDEX IF NOT EXISTS idx_claims_guild_lottery ON claims (guild_id, lottery_id)")
        self.execute("CREATE INDEX IF NOT EXISTS idx_claims_lottery_ticket_user ON claims (lottery_id, ticket_no, user_id)")
        self.execute("CREATE INDEX IF NOT EXISTS idx_pray_points_lottery_points ON pray_points (lottery_id, points DESC)")
        self.execute("CREATE INDEX IF NOT EXISTS idx_winners_lottery_position ON winners (lottery_id, position)")
        self.execute("CREATE INDEX IF NOT EXISTS idx_winners_lottery_user ON winners (lottery_id, user_id)")
        self.execute("CREATE INDEX IF NOT EXISTS idx_draw_sessions_active ON draw_sessions (guild_id, channel_id, active)")
        self.execute("CREATE INDEX IF NOT EXISTS idx_lottery_logs_active ON lottery_logs (lottery_id, guild_id, active)")

        try:
            self.conn.execute("PRAGMA optimize;")
        except sqlite3.Error:
            pass

    # -------------------- Admins --------------------

    def add_admin(self, guild_id, user_id, added_by, added_at):
        self.execute("""
        INSERT OR REPLACE INTO bot_admins (guild_id, user_id, added_by, added_at)
        VALUES (?, ?, ?, ?)
        """, (guild_id, user_id, added_by, added_at))

    def remove_admin(self, guild_id, user_id):
        self.execute("""
        DELETE FROM bot_admins
        WHERE guild_id = ? AND user_id = ?
        """, (guild_id, user_id))

    def remove_all_admins(self, guild_id):
        self.execute("""
        DELETE FROM bot_admins
        WHERE guild_id = ?
        """, (guild_id,))

    def list_admins(self, guild_id):
        return self.fetchall("""
        SELECT user_id
        FROM bot_admins
        WHERE guild_id = ?
        ORDER BY added_at ASC
        """, (guild_id,))

    def is_admin(self, guild_id, user_id):
        row = self.fetchone("""
        SELECT 1
        FROM bot_admins
        WHERE guild_id = ? AND user_id = ?
        """, (guild_id, user_id))

        return row is not None

    # -------------------- Guild Settings --------------------

    def set_thread_channel(self, guild_id, channel_id):
        self.execute("""
        INSERT INTO guild_settings (guild_id, thread_channel_id)
        VALUES (?, ?)
        ON CONFLICT(guild_id) DO UPDATE SET
        thread_channel_id = excluded.thread_channel_id
        """, (guild_id, channel_id))

    def get_thread_channel(self, guild_id):
        row = self.fetchone("""
        SELECT thread_channel_id
        FROM guild_settings
        WHERE guild_id = ?
        """, (guild_id,))

        return row["thread_channel_id"] if row else None

    def set_command_log_channel(self, guild_id, channel_id):
        self.execute("""
        INSERT INTO guild_settings (guild_id, command_log_channel_id)
        VALUES (?, ?)
        ON CONFLICT(guild_id) DO UPDATE SET
        command_log_channel_id = excluded.command_log_channel_id
        """, (guild_id, channel_id))

    def clear_command_log_channel(self, guild_id):
        self.execute("""
        UPDATE guild_settings
        SET command_log_channel_id = NULL
        WHERE guild_id = ?
        """, (guild_id,))

    def get_command_log_channel(self, guild_id):
        row = self.fetchone("""
        SELECT command_log_channel_id
        FROM guild_settings
        WHERE guild_id = ?
        """, (guild_id,))

        return row["command_log_channel_id"] if row else None

    # -------------------- Lotteries --------------------

    def lottery_exists(self, lottery_id):
        row = self.fetchone("""
        SELECT 1
        FROM lotteries
        WHERE lottery_id = ?
        """, (lottery_id,))

        return row is not None

    def create_lottery(self, lottery_id, guild_id, channel_id, name, started_by, started_at, ticket_blueprint):
        self.execute("""
        INSERT INTO lotteries (
            lottery_id, guild_id, channel_id, name, status, started_by, started_at, ticket_blueprint
        )
        VALUES (?, ?, ?, ?, 'active', ?, ?, ?)
        """, (lottery_id, guild_id, channel_id, name, started_by, started_at, ticket_blueprint))

    def get_lottery(self, lottery_id):
        return self.fetchone("""
        SELECT *
        FROM lotteries
        WHERE lottery_id = ?
        """, (lottery_id,))

    def end_lottery(self, lottery_id, ended_at):
        self.execute("""
        UPDATE lotteries
        SET status = 'ended', ended_at = ?
        WHERE lottery_id = ? AND status = 'active'
        """, (ended_at, lottery_id))

    def get_active_lottery_by_channel(self, guild_id, channel_id):
        return self.fetchone("""
        SELECT *
        FROM lotteries
        WHERE guild_id = ? AND channel_id = ? AND status = 'active'
        ORDER BY started_at DESC
        LIMIT 1
        """, (guild_id, channel_id))

    def has_active_lottery_in_channel(self, guild_id, channel_id):
        return self.get_active_lottery_by_channel(guild_id, channel_id) is not None

    # -------------------- Reminders --------------------

    def set_reminder(self, guild_id, name, text, created_by, created_at):
        self.execute("""
        INSERT INTO reminders (guild_id, name, text, created_by, created_at)
        VALUES (?, ?, ?, ?, ?)
        ON CONFLICT(guild_id, name) DO UPDATE SET
        text = excluded.text,
        created_by = excluded.created_by,
        created_at = excluded.created_at
        """, (guild_id, name.lower(), text, created_by, created_at))

    def get_reminder(self, guild_id, name):
        return self.fetchone("""
        SELECT *
        FROM reminders
        WHERE guild_id = ? AND name = ?
        """, (guild_id, name.lower()))

    # -------------------- Claims --------------------

    def get_claim(self, lottery_id, user_id):
        return self.fetchone("""
        SELECT *
        FROM claims
        WHERE lottery_id = ? AND user_id = ?
        """, (lottery_id, user_id))

    def get_next_ticket_no(self, lottery_id):
        row = self.fetchone("""
        SELECT COALESCE(MAX(ticket_no), 0) + 1 AS next_no
        FROM claims
        WHERE lottery_id = ?
        """, (lottery_id,))

        return row["next_no"]

    def add_claim(self, lottery_id, guild_id, user_id, ticket_no, claim_time, delivery_mode):
        self.execute("""
        INSERT INTO claims (
            lottery_id, guild_id, user_id, ticket_no, claim_time, delivery_mode
        )
        VALUES (?, ?, ?, ?, ?, ?)
        """, (lottery_id, guild_id, user_id, ticket_no, claim_time, delivery_mode))

    def reserve_claim(self, lottery_id, guild_id, user_id, claim_time, delivery_mode="reserved"):
        with self._lock:
            for attempt in range(6):
                try:
                    self.conn.execute("BEGIN IMMEDIATE")

                    existing = self.conn.execute("""
                    SELECT *
                    FROM claims
                    WHERE lottery_id = ? AND user_id = ?
                    """, (lottery_id, user_id)).fetchone()

                    if existing:
                        self.conn.commit()
                        return existing, False

                    row = self.conn.execute("""
                    SELECT COALESCE(MAX(ticket_no), 0) + 1 AS next_no
                    FROM claims
                    WHERE lottery_id = ?
                    """, (lottery_id,)).fetchone()

                    ticket_no = row["next_no"]

                    self.conn.execute("""
                    INSERT INTO claims (
                        lottery_id, guild_id, user_id, ticket_no, claim_time, delivery_mode
                    )
                    VALUES (?, ?, ?, ?, ?, ?)
                    """, (lottery_id, guild_id, user_id, ticket_no, claim_time, delivery_mode))

                    self.conn.commit()
                    return self.get_claim(lottery_id, user_id), True

                except sqlite3.IntegrityError:
                    self.conn.rollback()
                    existing = self.get_claim(lottery_id, user_id)

                    if existing:
                        return existing, False

                    if attempt == 5:
                        raise

                    time.sleep(0.1 * (attempt + 1))

                except sqlite3.OperationalError as e:
                    self.conn.rollback()

                    if "locked" not in str(e).lower() or attempt == 5:
                        raise

                    time.sleep(0.1 * (attempt + 1))

    def get_claim_count(self, lottery_id):
        row = self.fetchone("""
        SELECT COUNT(*) AS total
        FROM claims
        WHERE lottery_id = ?
        """, (lottery_id,))

        return row["total"]

    def get_claimed_users(self, lottery_id):
        return self.fetchall("""
        SELECT user_id
        FROM claims
        WHERE lottery_id = ?
        ORDER BY ticket_no ASC
        """, (lottery_id,))

    # -------------------- Pray --------------------

    def set_pray_channel(self, lottery_id, guild_id, channel_id, set_by, set_at):
        self.execute("""
        INSERT INTO pray_channels (
            lottery_id, guild_id, channel_id, set_by, set_at
        )
        VALUES (?, ?, ?, ?, ?)
        ON CONFLICT(lottery_id) DO UPDATE SET
        channel_id = excluded.channel_id,
        set_by = excluded.set_by,
        set_at = excluded.set_at
        """, (lottery_id, guild_id, channel_id, set_by, set_at))

    def get_active_lottery_for_pray_channel(self, guild_id, channel_id):
        return self.fetchone("""
        SELECT p.lottery_id
        FROM pray_channels p
        JOIN lotteries l ON p.lottery_id = l.lottery_id
        WHERE p.guild_id = ? AND p.channel_id = ? AND l.status = 'active'
        ORDER BY l.started_at DESC
        LIMIT 1
        """, (guild_id, channel_id))

    def get_pray_data(self, lottery_id, user_id):
        return self.fetchone("""
        SELECT *
        FROM pray_points
        WHERE lottery_id = ? AND user_id = ?
        """, (lottery_id, user_id))

    def add_pray_point(self, lottery_id, guild_id, user_id, last_pray_at):
        row = self.get_pray_data(lottery_id, user_id)

        if row is None:
            self.execute("""
            INSERT INTO pray_points (
                lottery_id, guild_id, user_id, points, last_pray_at
            )
            VALUES (?, ?, ?, 1, ?)
            """, (lottery_id, guild_id, user_id, last_pray_at))

            return 1

        new_points = row["points"] + 1

        self.execute("""
        UPDATE pray_points
        SET points = ?, last_pray_at = ?
        WHERE lottery_id = ? AND user_id = ?
        """, (new_points, last_pray_at, lottery_id, user_id))

        return new_points

    # -------------------- Rewards --------------------

    def set_reward(self, lottery_id, position, reward):
        self.execute("""
        INSERT INTO rewards (lottery_id, position, reward)
        VALUES (?, ?, ?)
        ON CONFLICT(lottery_id, position) DO UPDATE SET
        reward = excluded.reward
        """, (lottery_id, position, reward))

    def get_reward(self, lottery_id, position):
        row = self.fetchone("""
        SELECT reward
        FROM rewards
        WHERE lottery_id = ? AND position = ?
        """, (lottery_id, position))

        return row["reward"] if row else "No reward set"

    # -------------------- Draw Sessions --------------------

    def start_draw_session(self, guild_id, channel_id, lottery_id, started_at):
        self.execute("""
        INSERT INTO draw_sessions (
            guild_id, channel_id, lottery_id, active, started_at
        )
        VALUES (?, ?, ?, 1, ?)
        ON CONFLICT(guild_id, channel_id) DO UPDATE SET
        lottery_id = excluded.lottery_id,
        active = 1,
        started_at = excluded.started_at
        """, (guild_id, channel_id, lottery_id, started_at))

    def end_draw_session(self, guild_id, channel_id):
        self.execute("""
        UPDATE draw_sessions
        SET active = 0
        WHERE guild_id = ? AND channel_id = ?
        """, (guild_id, channel_id))

    def get_draw_session(self, guild_id, channel_id):
        return self.fetchone("""
        SELECT d.*
        FROM draw_sessions d
        JOIN lotteries l ON l.lottery_id = d.lottery_id
        WHERE d.guild_id = ?
          AND d.channel_id = ?
          AND d.active = 1
          AND l.guild_id = ?
        """, (guild_id, channel_id, guild_id))

    # -------------------- Winners --------------------

    def get_winner(self, lottery_id, position):
        return self.fetchone("""
        SELECT *
        FROM winners
        WHERE lottery_id = ? AND position = ?
        """, (lottery_id, position))

    def list_winners(self, lottery_id):
        return self.fetchall("""
        SELECT *
        FROM winners
        WHERE lottery_id = ?
        ORDER BY position ASC
        """, (lottery_id,))

    def get_winner_user_ids(self, lottery_id):
        rows = self.fetchall("""
        SELECT user_id
        FROM winners
        WHERE lottery_id = ?
        """, (lottery_id,))

        return [r["user_id"] for r in rows]

    def get_winner_user_ids_except_position(self, lottery_id, position):
        rows = self.fetchall("""
        SELECT user_id
        FROM winners
        WHERE lottery_id = ? AND position != ?
        """, (lottery_id, position))

        return [r["user_id"] for r in rows]

    def set_winner(self, lottery_id, position, user_id, reward, chosen_by, chosen_at, forced=0):
        self.execute("""
        INSERT INTO winners (
            lottery_id, position, user_id, reward, chosen_by, chosen_at, forced
        )
        VALUES (?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(lottery_id, position) DO UPDATE SET
        user_id = excluded.user_id,
        reward = excluded.reward,
        chosen_by = excluded.chosen_by,
        chosen_at = excluded.chosen_at,
        forced = excluded.forced
        """, (lottery_id, position, user_id, reward, chosen_by, chosen_at, forced))

    # -------------------- Presence Checks --------------------

    def set_presence_check(self, lottery_id, guild_id, channel_id, set_by, set_at):
        self.execute("""
        INSERT INTO presence_checks (
            lottery_id, guild_id, channel_id, set_by, set_at
        )
        VALUES (?, ?, ?, ?, ?)
        ON CONFLICT(lottery_id) DO UPDATE SET
        channel_id = excluded.channel_id,
        set_by = excluded.set_by,
        set_at = excluded.set_at
        """, (lottery_id, guild_id, channel_id, set_by, set_at))

    def get_presence_check(self, lottery_id):
        return self.fetchone("""
        SELECT *
        FROM presence_checks
        WHERE lottery_id = ?
        """, (lottery_id,))

    # -------------------- Claim Logging --------------------

    def set_log_channel_for_lottery(self, lottery_id, guild_id, channel_id, started_by, started_at):
        self.execute("""
        INSERT INTO lottery_logs (
            lottery_id, guild_id, channel_id, active, started_by, started_at
        )
        VALUES (?, ?, ?, 1, ?, ?)
        ON CONFLICT(lottery_id) DO UPDATE SET
        guild_id = excluded.guild_id,
        channel_id = excluded.channel_id,
        active = 1,
        started_by = excluded.started_by,
        started_at = excluded.started_at,
        stopped_by = NULL,
        stopped_at = NULL
        """, (lottery_id, guild_id, channel_id, started_by, started_at))

    def disable_log_for_lottery(self, lottery_id, guild_id, stopped_by, stopped_at):
        self.execute("""
        UPDATE lottery_logs
        SET active = 0, stopped_by = ?, stopped_at = ?
        WHERE lottery_id = ? AND guild_id = ?
        """, (stopped_by, stopped_at, lottery_id, guild_id))

    def get_log_channel_for_lottery(self, lottery_id, guild_id):
        return self.fetchone("""
        SELECT *
        FROM lottery_logs
        WHERE lottery_id = ? AND guild_id = ? AND active = 1
        """, (lottery_id, guild_id))

    # -------------------- Delete / Reset Data --------------------

    def delete_lottery_data(self, guild_id, lottery_id):
        self.execute("DELETE FROM lottery_logs WHERE guild_id = ? AND lottery_id = ?", (guild_id, lottery_id))
        self.execute("DELETE FROM presence_checks WHERE guild_id = ? AND lottery_id = ?", (guild_id, lottery_id))
        self.execute("DELETE FROM draw_sessions WHERE guild_id = ? AND lottery_id = ?", (guild_id, lottery_id))
        self.execute("DELETE FROM winners WHERE lottery_id = ?", (lottery_id,))
        self.execute("DELETE FROM rewards WHERE lottery_id = ?", (lottery_id,))
        self.execute("DELETE FROM pray_points WHERE guild_id = ? AND lottery_id = ?", (guild_id, lottery_id))
        self.execute("DELETE FROM pray_channels WHERE guild_id = ? AND lottery_id = ?", (guild_id, lottery_id))
        self.execute("DELETE FROM claims WHERE guild_id = ? AND lottery_id = ?", (guild_id, lottery_id))
        self.execute("DELETE FROM lotteries WHERE guild_id = ? AND lottery_id = ?", (guild_id, lottery_id))

    def delete_all_data_except_admins(self, guild_id):
        self.execute("DELETE FROM lottery_logs WHERE guild_id = ?", (guild_id,))
        self.execute("DELETE FROM presence_checks WHERE guild_id = ?", (guild_id,))
        self.execute("DELETE FROM draw_sessions WHERE guild_id = ?", (guild_id,))

        self.execute("""
        DELETE FROM winners
        WHERE lottery_id IN (
            SELECT lottery_id FROM lotteries WHERE guild_id = ?
        )
        """, (guild_id,))

        self.execute("""
        DELETE FROM rewards
        WHERE lottery_id IN (
            SELECT lottery_id FROM lotteries WHERE guild_id = ?
        )
        """, (guild_id,))

        self.execute("DELETE FROM pray_points WHERE guild_id = ?", (guild_id,))
        self.execute("DELETE FROM pray_channels WHERE guild_id = ?", (guild_id,))
        self.execute("DELETE FROM claims WHERE guild_id = ?", (guild_id,))
        self.execute("DELETE FROM reminders WHERE guild_id = ?", (guild_id,))
        self.execute("DELETE FROM guild_settings WHERE guild_id = ?", (guild_id,))
        self.execute("DELETE FROM lotteries WHERE guild_id = ?", (guild_id,))


EXTRA_DATABASE_PATH = os.getenv("DATABASE_PATH", "lottery.db")


def _extra_connect():
    try:
        conn = get_conn()
    except NameError:
        conn = sqlite3.connect(EXTRA_DATABASE_PATH)
        conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode = WAL")
    conn.execute("PRAGMA synchronous = NORMAL")
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA busy_timeout = 30000")
    conn.execute("PRAGMA temp_store = MEMORY")
    conn.execute("PRAGMA cache_size = -20000")
    conn.execute("PRAGMA mmap_size = 67108864")
    conn.execute("PRAGMA journal_size_limit = 67108864")
    return conn


def _quote_identifier(name: str) -> str:
    return '"' + str(name).replace('"', '""') + '"'


IST = timezone(timedelta(hours=5, minutes=30))


def _now_ist_iso():
    return datetime.now(IST).replace(tzinfo=None).isoformat()


def ensure_ticket_layout_table():
    conn = _extra_connect()
    cur = conn.cursor()

    cur.execute(
        """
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
        """
    )

    conn.commit()
    conn.close()


def update_ticket_layout(guild_id: int, part: str, x=None, y=None, width=None, height=None):
    ensure_ticket_layout_table()

    allowed_parts = {"pfp", "uname", "tnum", "dtime"}
    if part not in allowed_parts:
        raise ValueError("Invalid ticket layout part.")

    conn = _extra_connect()
    cur = conn.cursor()

    cur.execute(
        """
        INSERT OR IGNORE INTO ticket_layouts (guild_id, updated_at)
        VALUES (?, ?)
        """,
        (int(guild_id), _now_ist_iso()),
    )

    update_fields = []
    params = []

    values = {
        f"{part}_x": x,
        f"{part}_y": y,
        f"{part}_width": width,
        f"{part}_height": height,
    }

    for column, value in values.items():
        if value is not None:
            update_fields.append(f"{_quote_identifier(column)} = ?")
            params.append(int(value))

    update_fields.append("updated_at = ?")
    params.append(_now_ist_iso())
    params.append(int(guild_id))

    cur.execute(
        f"""
        UPDATE ticket_layouts
        SET {", ".join(update_fields)}
        WHERE guild_id = ?
        """,
        params,
    )

    conn.commit()
    conn.close()

    return get_ticket_layout_part(guild_id, part)


def get_ticket_layout(guild_id: int):
    ensure_ticket_layout_table()

    conn = _extra_connect()
    cur = conn.cursor()

    cur.execute(
        """
        SELECT *
        FROM ticket_layouts
        WHERE guild_id = ?
        """,
        (int(guild_id),),
    )

    row = cur.fetchone()
    conn.close()

    if not row:
        return {
            "pfp": (None, None, None, None),
            "uname": (None, None, None, None),
            "tnum": (None, None, None, None),
            "dtime": (None, None, None, None),
        }

    return {
        "pfp": (
            row["pfp_x"],
            row["pfp_y"],
            row["pfp_width"],
            row["pfp_height"],
        ),
        "uname": (
            row["uname_x"],
            row["uname_y"],
            row["uname_width"],
            row["uname_height"],
        ),
        "tnum": (
            row["tnum_x"],
            row["tnum_y"],
            row["tnum_width"],
            row["tnum_height"],
        ),
        "dtime": (
            row["dtime_x"],
            row["dtime_y"],
            row["dtime_width"],
            row["dtime_height"],
        ),
    }


def get_ticket_layout_part(guild_id: int, part: str):
    layout = get_ticket_layout(guild_id)
    return layout.get(part, (None, None, None, None))


def delete_single_lottery_data(guild_id: int, lottery_id: int):
    conn = _extra_connect()
    cur = conn.cursor()

    protected_tables = {
        "admins",
        "admin",
        "bot_admins",
        "guild_admins",
        "assigned_admins",
        "sqlite_sequence",
    }

    cur.execute("SELECT name FROM sqlite_master WHERE type='table'")
    tables = [row[0] for row in cur.fetchall()]

    deleted_rows = 0

    for table in tables:
        if table in protected_tables:
            continue

        cur.execute(f"PRAGMA table_info({_quote_identifier(table)})")
        columns = [row[1] for row in cur.fetchall()]

        if table == "lotteries":
            continue

        if "lottery_id" in columns:
            cur.execute(
                f"DELETE FROM {_quote_identifier(table)} WHERE lottery_id = ?",
                (int(lottery_id),),
            )
            deleted_rows += cur.rowcount if cur.rowcount != -1 else 0

    if "lotteries" in tables:
        cur.execute(f"PRAGMA table_info({_quote_identifier('lotteries')})")
        columns = [row[1] for row in cur.fetchall()]

        if "guild_id" in columns:
            cur.execute(
                """
                DELETE FROM lotteries
                WHERE guild_id = ? AND lottery_id = ?
                """,
                (int(guild_id), int(lottery_id)),
            )
        elif "server_id" in columns:
            cur.execute(
                """
                DELETE FROM lotteries
                WHERE server_id = ? AND lottery_id = ?
                """,
                (int(guild_id), int(lottery_id)),
            )
        else:
            cur.execute(
                """
                DELETE FROM lotteries
                WHERE lottery_id = ?
                """,
                (int(lottery_id),),
            )

        deleted_rows += cur.rowcount if cur.rowcount != -1 else 0

    conn.commit()
    conn.close()

    return deleted_rows


def delete_all_lottery_data(guild_id: int):
    conn = _extra_connect()
    cur = conn.cursor()

    protected_tables = {
        "admins",
        "admin",
        "bot_admins",
        "guild_admins",
        "assigned_admins",
        "sqlite_sequence",
    }

    cur.execute("SELECT name FROM sqlite_master WHERE type='table'")
    tables = [row[0] for row in cur.fetchall()]

    lottery_ids = []

    if "lotteries" in tables:
        cur.execute(f"PRAGMA table_info({_quote_identifier('lotteries')})")
        columns = [row[1] for row in cur.fetchall()]

        if "guild_id" in columns:
            cur.execute(
                """
                SELECT lottery_id FROM lotteries
                WHERE guild_id = ?
                """,
                (int(guild_id),),
            )
            lottery_ids = [row[0] for row in cur.fetchall()]

        elif "server_id" in columns:
            cur.execute(
                """
                SELECT lottery_id FROM lotteries
                WHERE server_id = ?
                """,
                (int(guild_id),),
            )
            lottery_ids = [row[0] for row in cur.fetchall()]

    deleted_rows = 0

    for table in tables:
        if table in protected_tables:
            continue

        if table == "lotteries":
            continue

        cur.execute(f"PRAGMA table_info({_quote_identifier(table)})")
        columns = [row[1] for row in cur.fetchall()]

        if "lottery_id" in columns and lottery_ids:
            placeholders = ",".join(["?"] * len(lottery_ids))
            cur.execute(
                f"""
                DELETE FROM {_quote_identifier(table)}
                WHERE lottery_id IN ({placeholders})
                """,
                lottery_ids,
            )
            deleted_rows += cur.rowcount if cur.rowcount != -1 else 0

        elif "guild_id" in columns:
            cur.execute(
                f"""
                DELETE FROM {_quote_identifier(table)}
                WHERE guild_id = ?
                """,
                (int(guild_id),),
            )
            deleted_rows += cur.rowcount if cur.rowcount != -1 else 0

        elif "server_id" in columns:
            cur.execute(
                f"""
                DELETE FROM {_quote_identifier(table)}
                WHERE server_id = ?
                """,
                (int(guild_id),),
            )
            deleted_rows += cur.rowcount if cur.rowcount != -1 else 0

    if "lotteries" in tables:
        cur.execute(f"PRAGMA table_info({_quote_identifier('lotteries')})")
        columns = [row[1] for row in cur.fetchall()]

        if "guild_id" in columns:
            cur.execute(
                """
                DELETE FROM lotteries
                WHERE guild_id = ?
                """,
                (int(guild_id),),
            )

        elif "server_id" in columns:
            cur.execute(
                """
                DELETE FROM lotteries
                WHERE server_id = ?
                """,
                (int(guild_id),),
            )

        deleted_rows += cur.rowcount if cur.rowcount != -1 else 0

    conn.commit()
    conn.close()

    return deleted_rows
