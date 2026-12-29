"""Per-server personal voice preferences. All timestamps are Unix seconds."""
import asyncio
import logging
import sqlite3
import time
import calendar
from contextlib import closing
from datetime import datetime, timedelta, timezone

KST = timezone(timedelta(hours=9))


def expiry(now):
    start = datetime.fromtimestamp(now, KST)
    month = start.month % 12 + 1
    year = start.year + int(month == 1)
    day = min(start.day, calendar.monthrange(year, month)[1])
    return int(start.replace(year=year, month=month, day=day).timestamp())


class Preferences:
    def __init__(self, database):
        self.database = database
        with closing(database()) as db, db:
            db.execute("""CREATE TABLE IF NOT EXISTS personal_voice_preferences(
                guild_id INTEGER NOT NULL, user_id INTEGER NOT NULL, name TEXT,
                cap INTEGER NOT NULL, expires INTEGER NOT NULL,
                PRIMARY KEY(guild_id,user_id))""")
            db.execute("""CREATE INDEX IF NOT EXISTS personal_voice_expiry
                ON personal_voice_preferences(expires)""")

    def load(self, guild, user, now):
        with closing(self.database()) as db:
            return db.execute("""SELECT name,cap FROM personal_voice_preferences
                WHERE guild_id=? AND user_id=? AND expires>=?""", (guild,user,now)).fetchone()

    def save(self, guild, user, name, cap, now):
        with closing(self.database()) as db, db:
            db.execute("""INSERT INTO personal_voice_preferences VALUES (?,?,?,?,?)
                ON CONFLICT(guild_id,user_id) DO UPDATE SET
                name=excluded.name, cap=excluded.cap, expires=excluded.expires""",
                (guild,user,name,cap,expiry(now)))

    def prune(self, now, active):
        with closing(self.database()) as db, db:
            db.executemany("""UPDATE personal_voice_preferences SET expires=?
                WHERE guild_id=? AND user_id=?""",
                ((expiry(now),g,u) for g,u in active))
            return db.execute("DELETE FROM personal_voice_preferences WHERE expires<?", (now,)).rowcount

    async def cleanup_loop(self, active_keys, interval=3600):
        """Start after live rooms have been recovered. Cancel with bot shutdown."""
        while True:
            try:
                self.prune(int(time.time()), tuple(active_keys()))
            except sqlite3.Error:
                logging.getLogger(__name__).exception('개인 음성방 설정 정리 실패')
            await asyncio.sleep(interval)
