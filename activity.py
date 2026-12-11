import asyncio
import copy
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
import logging
import os
import sqlite3
import time
from dataclasses import dataclass
from pathlib import Path

from discord.ext import tasks
from activity_stats import ActivityStats, DAY

IDLE_LIMIT = 1800
LOG = logging.getLogger(__name__)


def format_activity_time(seconds):
    hours, minutes = divmod(max(0, int(seconds)) // 60, 60)
    return f'{hours}시간 {minutes}분'


@dataclass
class Session:
    stamp: float
    voice_active: bool
    pending: float = 0
    inactive: bool = False


class ActivityStore:
    def __init__(self, path=None, connection=None):
        if connection is None:
            path = Path(path)
            path.parent.mkdir(parents=True, exist_ok=True)
        self.db = connection if connection is not None else sqlite3.connect(path)
        self.db.execute('PRAGMA journal_mode=WAL')
        self.db.execute('''CREATE TABLE IF NOT EXISTS activity_totals (
            guild_id INTEGER NOT NULL, user_id INTEGER NOT NULL,
            active_seconds REAL NOT NULL DEFAULT 0,
            PRIMARY KEY(guild_id, user_id))''')
        self.db.commit()

    def add(self, key, seconds):
        with (nullcontext() if self.db.in_transaction else self.db):
            self.db.execute('''INSERT INTO activity_totals VALUES (?, ?, ?)
                ON CONFLICT(guild_id,user_id) DO UPDATE SET
                active_seconds=active_seconds+excluded.active_seconds''',
                (*key, max(0, seconds)))

    def total(self, guild_id, user_id):
        row = self.db.execute('SELECT active_seconds FROM activity_totals WHERE guild_id=? AND user_id=?',
                              (guild_id, user_id)).fetchone()
        return row[0] if row else 0

class ActivityClock:
    def __init__(self, store):
        self.store = store
        self.sessions = {}

    def advance(self, key, now):
        state = self.sessions[key]
        elapsed = max(0, now - state.stamp)
        if state.voice_active:
            self.store.add(key, elapsed)
        elif not state.inactive:
            state.pending += elapsed
            if state.pending >= IDLE_LIMIT:
                state.pending = 0
                state.inactive = True
        state.stamp = now

    def update(self, key, now, voice_active, message=False):
        if key not in self.sessions:
            self.store.add(key, 0)
            self.sessions[key] = Session(now, voice_active)
        else:
            self.advance(key, now)
        state = self.sessions[key]
        if voice_active or message:
                                                                                   
                                                                               
            self.store.add(key, state.pending)
            state.pending = 0
            state.inactive = False
        state.voice_active = voice_active

    def leave(self, key, now):
        if key in self.sessions:
            self.advance(key, now)
            state = self.sessions.pop(key)
            self.store.add(key, state.pending)

    def interrupt(self, now):
                                                                          
        for key in list(self.sessions):
            self.advance(key, now)
        self.sessions.clear()


class ActivityTracker:
    def __init__(self, bot, database):
        self.bot = bot
        self.store = ActivityStore(connection=database())
        self.clock = ActivityClock(self.store)
        self.stats = ActivityStats(self.store.db)
        self.voice_members = set()
        self.voice_stamp = None
        self.next_prune = 0
        self.online = False
        self.database = database
        self.executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix='activity-db')
        self.writer_store = None
        self.writer_stats = None
        self.closed = False

    def snapshot(self):
        result = {}
        voice_members = set()
        for guild in self.bot.guilds:
            if guild.unavailable:
                continue
            for channel in (*guild.voice_channels, *guild.stage_channels):
                people = [m for m in channel.members if not m.bot]
                for member in people:
                    voice = member.voice
                    if voice is None:
                        continue
                    active = (len(people) >= 2 and channel != guild.afk_channel
                              and not any((voice.self_mute, voice.mute,
                                           voice.self_deaf, voice.deaf, voice.suppress)))
                    key = guild.id, member.id
                    result[key] = active
                    if channel != guild.afk_channel:
                        voice_members.add(key)
        return result, voice_members

    def process(self, now, wall_time, current, voice_members, message=None, disconnect=False):
        if self.writer_store is None:
            self.writer_store = ActivityStore(connection=self.database())
            self.writer_stats = ActivityStats(self.writer_store.db)
            self.clock.store = self.writer_store
        db = self.writer_store.db
        sessions = copy.deepcopy(self.clock.sessions)
        previous = self.voice_stamp, self.voice_members, self.next_prune
        try:
            db.execute('BEGIN IMMEDIATE')
            if message is not None:
                key, at = message
                self.writer_stats.message(key, at)
            if current is not None or disconnect:
                if message is None or disconnect:
                    if self.voice_stamp is not None:
                        self.writer_stats.voice(self.voice_members, wall_time, now - self.voice_stamp)
                    self.voice_stamp = None if disconnect else now
                    self.voice_members = voice_members
                    if wall_time >= self.next_prune:
                        self.writer_stats.prune(wall_time)
                        self.next_prune = wall_time + DAY
                if disconnect:
                    self.clock.interrupt(now)
                else:
                    for key in list(self.clock.sessions):
                        if key not in current:
                            self.clock.leave(key, now)
                    for key, active in current.items():
                        self.clock.update(key, now, active, message=message is not None and key == message[0])
            db.commit()
        except BaseException:
            db.rollback()
            self.clock.sessions = sessions
            self.voice_stamp, self.voice_members, self.next_prune = previous
            raise

    async def submit(self, current, voice_members, message=None, disconnect=False):
        if self.closed:
            return
        future = asyncio.get_running_loop().run_in_executor(
            self.executor, self.process, time.monotonic(), time.time(),
            current, voice_members, message, disconnect)
        await asyncio.shield(future)

    async def reconcile(self, message_key=None):
        if not self.online:
            return
        current, voice_members = self.snapshot()
        await self.submit(current, voice_members)

    async def ready(self):
        self.online = True
        await self.reconcile()
        if not self.tick.is_running():
            self.tick.start()

    async def disconnect(self):
        self.online = False
        await self.submit(None, set(), disconnect=True)

    @tasks.loop(seconds=10)
    async def tick(self):
        await self.reconcile()

    @tick.error
    async def tick_error(self, error):
        self.online = False
        LOG.error('활동 저장 실패: 저장소 상태를 확인해 주세요.', exc_info=error)

    async def message(self, message):
        if message.guild and not message.author.bot and not message.webhook_id:
            key = message.guild.id, message.author.id
            current, voice_members = self.snapshot() if self.online else (None, set())
            await self.submit(current, voice_members, (key, message.created_at.timestamp()))

    def close_writer(self):
        if self.writer_store is not None:
            self.writer_store.db.close()

    async def close(self):
        if self.closed:
            return
        self.tick.cancel()
        try:
            await self.disconnect()
        finally:
            self.closed = True
            await asyncio.get_running_loop().run_in_executor(self.executor, self.close_writer)
            self.executor.shutdown(wait=False)
            self.store.db.close()
