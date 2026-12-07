import re
from contextlib import closing


DEFAULT_ACTIVITY = 5 * 3600
DEFAULT_AWAY = 3600


def parse_duration(text):
    value = str(text).strip()
    if not re.fullmatch(r'[0-9]{1,5}(?:\.[0-9]{1,2})?', value):
        raise ValueError('숫자 또는 시간.분으로 입력해 주세요. 예: 5, 4.30, 0.30')
    hours, _, minutes = value.partition('.')
    minutes = int(minutes or 0)
    seconds = int(hours) * 3600 + minutes * 60
    if minutes > 59 or seconds <= 0:
        raise ValueError('시간은 0보다 커야 하고, 점 뒤의 분은 0~59여야 합니다.')
    return seconds


def format_duration(seconds):
    hours, remainder = divmod(int(seconds), 3600)
    minutes = remainder // 60
    return f'{hours}.{minutes:02d}' if minutes else str(hours)


def ensure_ratio(database):
    with closing(database()) as db, db:
        db.execute('CREATE TABLE IF NOT EXISTS away_ratios (guild_id INTEGER PRIMARY KEY, activity_seconds INTEGER NOT NULL DEFAULT 18000 CHECK(activity_seconds>0), away_seconds INTEGER NOT NULL DEFAULT 3600 CHECK(away_seconds>0))')

