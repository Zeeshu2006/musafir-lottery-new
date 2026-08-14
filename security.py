import asyncio
import re
import time
from collections import defaultdict, deque


class CommandRateLimiter:
    def __init__(self, max_commands=7, window_seconds=10, block_seconds=20):
        self.max_commands = max_commands
        self.window_seconds = window_seconds
        self.block_seconds = block_seconds
        self.usage = defaultdict(deque)
        self.blocked_until = {}

    def allow(self, guild_id: int, user_id: int):
        key = (guild_id, user_id)
        now = time.time()

        blocked = self.blocked_until.get(key)
        if blocked and now < blocked:
            return False, int(blocked - now)
        if blocked:
            self.blocked_until.pop(key, None)

        q = self.usage[key]

        while q and now - q[0] > self.window_seconds:
            q.popleft()

        q.append(now)

        if len(q) > self.max_commands:
            self.blocked_until[key] = now + self.block_seconds
            q.clear()
            return False, self.block_seconds

        return True, 0


rate_limiter = CommandRateLimiter()
_locks = defaultdict(asyncio.Lock)


def get_lock(name: str):
    return _locks[name]


def safe_lottery_name(name: str):
    if name is None:
        return None

    name = name.strip()

    if len(name) < 1 or len(name) > 60:
        return None

    name = re.sub(r"[@:`*_~|<>]", "", name)
    name = name.strip()

    return name if name else None


def safe_reminder_name(name: str):
    if name is None:
        return None

    name = name.lower().strip()

    if not re.fullmatch(r"[a-z0-9_-]{1,32}", name):
        return None

    return name


def safe_text(text: str, max_len=1500):
    if text is None:
        return ""

    text = text.strip()

    if len(text) > max_len:
        text = text[:max_len]

    return text


def valid_position(position: int):
    return 1 <= position <= 100


def valid_lottery_id(lottery_id: int):
    return 100000 <= lottery_id <= 999999
