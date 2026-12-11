from dataclasses import dataclass
from contextlib import nullcontext

PERIODS = (1, 7, 14)
DAY = 86400
BUCKET = 60


@dataclass(frozen=True)
class ActivitySummary:
    messages: int
    voice_seconds: float
    recent_messages: tuple[int, ...]
    recent_voice: tuple[float, ...]


class ActivityStats:
    def __init__(self, db):
        self.db = db
        with db:
            db.executescript('''
                CREATE TABLE IF NOT EXISTS profile_activity_totals (
                    guild_id INTEGER NOT NULL, user_id INTEGER NOT NULL,
                    messages INTEGER NOT NULL, voice_seconds REAL NOT NULL,
                    PRIMARY KEY (guild_id, user_id));
                CREATE TABLE IF NOT EXISTS profile_activity_minutes (
                    guild_id INTEGER NOT NULL, user_id INTEGER NOT NULL, minute INTEGER NOT NULL,
                    messages INTEGER NOT NULL, voice_seconds REAL NOT NULL,
                    PRIMARY KEY (guild_id, user_id, minute));
                CREATE INDEX IF NOT EXISTS profile_activity_retention ON profile_activity_minutes (minute);
            ''')

    def _add(self, totals, buckets):
        with (nullcontext() if self.db.in_transaction else self.db):
            self.db.executemany('''
                INSERT INTO profile_activity_totals VALUES (?, ?, ?, ?)
                ON CONFLICT (guild_id, user_id) DO UPDATE SET
                    messages=messages+excluded.messages, voice_seconds=voice_seconds+excluded.voice_seconds
            ''', totals)
            self.db.executemany('''
                INSERT INTO profile_activity_minutes VALUES (?, ?, ?, ?, ?)
                ON CONFLICT (guild_id, user_id, minute) DO UPDATE SET
                    messages=messages+excluded.messages, voice_seconds=voice_seconds+excluded.voice_seconds
            ''', buckets)

    def message(self, key, at):
        self._add([(*key, 1, 0)], [(*key, int(at // BUCKET), 1, 0)])

    def voice(self, members, end, elapsed):
        if not members or elapsed <= 0:
            return
        start = max(end - elapsed, end - max(PERIODS) * DAY - BUCKET)
        portions = []
        while start < end:
            minute = int(start // BUCKET)
            boundary = min((minute + 1) * BUCKET, end)
            portions.append((minute, boundary - start))
            start = boundary
        self._add(
            [(*key, 0, elapsed) for key in members],
            ((*key, minute, 0, seconds) for key in members for minute, seconds in portions),
        )

    def prune(self, now):
        with (nullcontext() if self.db.in_transaction else self.db):
            self.db.execute('DELETE FROM profile_activity_minutes WHERE minute < ?',
                            (int((now - max(PERIODS) * DAY) // BUCKET),))

    def summary(self, guild_id, user_id, now):
        key = guild_id, user_id
        messages, seconds = self.db.execute(
            'SELECT messages, voice_seconds FROM profile_activity_totals WHERE guild_id=? AND user_id=?', key,
        ).fetchone() or (0, 0)
        cutoffs = [int((now - days * DAY) // BUCKET) for days in PERIODS]
        recent_messages = [0] * len(PERIODS)
        recent_voice = [0.0] * len(PERIODS)
        for minute, count, duration in self.db.execute('''
            SELECT minute, messages, voice_seconds FROM profile_activity_minutes
            WHERE guild_id=? AND user_id=? AND minute BETWEEN ? AND ?
        ''', (*key, min(cutoffs), int(now // BUCKET))):
            for index, cutoff in enumerate(cutoffs):
                if minute >= cutoff:
                    recent_messages[index] += count
                    recent_voice[index] += duration
        return ActivitySummary(messages, seconds, tuple(recent_messages), tuple(recent_voice))
