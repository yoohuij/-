import asyncio
import copy
import logging
import sqlite3
from contextlib import AsyncExitStack, closing
from dataclasses import dataclass

import discord
from role_access import CATEGORIES as ROLE_CATEGORIES
from away_ratio import parse_duration, format_duration, ensure_ratio, DEFAULT_ACTIVITY, DEFAULT_AWAY
from discord import app_commands


LOG = logging.getLogger(__name__)
async def acknowledge(interaction):
    if interaction.response.is_done():
        return True
    try:
        await interaction.response.defer(ephemeral=True)
        return True
    except discord.NotFound as exc:
        if exc.code != 10062:
            raise
        LOG.warning('설정패널 요청 만료: 다시 실행해 주세요.')
        return False


async def private_reply(interaction, content, **kwargs):
    try:
        if interaction.response.is_done():
            await interaction.followup.send(content, **kwargs)
        else:
            await interaction.response.send_message(content, **kwargs)
    except discord.HTTPException:
        LOG.warning('설정패널 안내 전송 실패: 요청이 만료되었거나 연결되지 않습니다.')


BACKUP_BRANCH = 'backup/settings-panel-before-2026-12-04'
REPLACED = (
    '회의방등록', '로그방등록', '공지방등록', '사유방등록', '회의채팅방지정',
    '후원공지방등록', '후원랭킹방등록', '후원기록공지등록', '후원랭킹메시지',
    '후원역할', '후원자역할', '랭크역할', '역할카테고리설정', '역할카테고리목록',
    '특수카테고리설정', '특수카테고리목록', '마지막특수카테고리',
    '관리자', '업자', '예외설정', '예외설정역할', '예외목록',
    '역할예외설정', '역할예외제거', '예외역할목록', '경고역할', '무법지대지정',
)
CATEGORIES = ('회의', '개인 음성방', '후원', '후원역할', '카테고리', '역할', '외활', '예외', '기타', '인증')
TIERS = (300, 100, 60, 40, 20)
PAGE_SIZE = 6


@dataclass(frozen=True)
class Field:
    label: str
    table: str
    column: str
    kind: str
    permission: str = 'owner'
    multiple: bool = False
    scope: str = 'server'
    where: tuple = ()
    assignable: bool = False
    limit: int = 1800


FIELDS = {
    'meeting': Field('회의방', 'meeting_settings', 'meeting_channel_id', 'voice'),
    'chat': Field('회의채팅방', 'meeting_chat', 'channel_id', 'text'),
    'notice': Field('회의공지방', 'meeting_settings', 'notice_channel_id', 'text'),
    'reason': Field('불참사유방', 'meeting_settings', 'reason_channel_id', 'text'),
    'log': Field('회의방 입퇴장 로그방', 'meeting_settings', 'log_channel_id', 'text'),
    'donation_text': Field('후원메시지', 'donation_settings', 'notice_template', 'message', 'registered', limit=1500),
    'ranking_text': Field('후원랭킹 메시지', 'donation_settings', 'ranking_template', 'message', 'registered', limit=1500),
    'donation_channel': Field('후원기록방', 'donation_settings', 'notice_channel', 'text', 'bot_owner'),
    'ranking_channel': Field('후원랭킹방', 'donation_settings', 'ranking_channel', 'text', 'bot_owner'),
    'supporter': Field('기본 후원자 역할', 'donation_supporter_role', 'role_id', 'role', 'bot_owner', assignable=True),
    'first': Field('1위 역할', 'donation_rank_roles', 'first_role', 'role', 'bot_owner', assignable=True),
    'second': Field('2위 역할', 'donation_rank_roles', 'second_role', 'role', 'bot_owner', assignable=True),
    'third': Field('3위 역할', 'donation_rank_roles', 'third_role', 'role', 'bot_owner', assignable=True),
    'categories': Field('일반 역할카테고리', 'role_categories', 'role_id', 'role', multiple=True, assignable=True),
    'special': Field('특수역할카테고리', 'special_role_categories', 'role_id', 'role', multiple=True, assignable=True),
    'end': Field('마지막 특수카테고리', 'special_category_end', 'role_id', 'role'),
    'exempt_users': Field('개인 예외', 'global_exemptions', 'user_id', 'user', 'bot_owner', True, 'global'),
    'exempt_roles': Field('역할 예외', 'role_exemptions', 'role_id', 'role', 'bot_owner', True),
    'nickname_exclusions': Field('자동 닉네임 제외 역할', 'nickname_excluded_roles', 'role_id', 'role', multiple=True),
    'nickname_auto': Field('자동 역할 닉네임', 'nickname_auto', 'guild_id', 'toggle'),
    'warning': Field('경고역할', 'warning_settings', 'role_id', 'role', assignable=True),
    'lawless_channel': Field('무법지대 채널', 'lawless_settings', 'channel_id', 'text'),
    'lawless_notice': Field('무법지대 고정 공지', 'lawless_settings', 'notice', 'message'),
    'lawless_target': Field('무법지대 대상 메시지 · {user}', 'lawless_settings', 'target_template', 'message', limit=1500),
    'raid_log': Field('테러방지 기록방', 'raid_config', 'log_channel', 'text'),
}
for number, label in enumerate(ROLE_CATEGORIES):
    FIELDS[f'profile_{number}'] = Field(label, 'profile_roles', 'role_id', 'role', where=('category', label))
FIELDS['away_channel'] = Field('외활 요청방', 'away_settings', 'channel_id', 'text')
FIELDS['away_activity'] = Field('활동시간', 'away_ratios', 'activity_seconds', 'duration')
FIELDS['away_duration'] = Field('외활시간', 'away_ratios', 'away_seconds', 'duration')
for amount in TIERS:
    FIELDS[f'tier_{amount}'] = Field(f'{amount}만 원 이상', 'donation_tiers', 'role_id', 'role', 'bot_owner', where=('amount', amount * 10000), assignable=True)
for key, label in (('member', '서버원'), ('family', '팸원'), ('adult', '성인'), ('minor', '미성년자'), ('male', '남자'), ('female', '여자'), ('newface', '뉴페이스')):
    FIELDS[f'verify_{key}'] = Field(label, 'verification_settings', f'{key}_role', 'role', assignable=True)
FIELDS['welcome'] = Field('환영 메시지', 'verification_settings', 'welcome', 'message')
FIELDS['welcome_channel'] = Field('메인채팅방', 'verification_settings', 'welcome_channel', 'text')
FIELDS.update({
    'pv_on': Field('개인 음성방 사용', 'personal_voice_enabled', 'guild_id', 'toggle'),
    'pv_lobby': Field('생성용 음성채널', 'personal_voice_settings', 'lobby', 'lobby'),
    'pv_cat': Field('생성 카테고리', 'personal_voice_settings', 'category_id', 'category'),
    'pv_cap': Field('기본 인원 제한 (0은 무제한)', 'personal_voice_settings', 'cap', 'cap'),
})
PAGES = {
    '개인 음성방': [('자동 생성', ['pv_lobby', 'pv_cat', 'pv_cap', 'pv_on'])],
    '회의': [('방 지정', ['meeting', 'chat', 'notice', 'reason', 'log'])],
    '후원': [('메시지·채널', ['donation_text', 'ranking_text', 'donation_channel', 'ranking_channel'])],
    '후원역할': [('금액별 역할', [f'tier_{n}' for n in TIERS]), ('기본·순위 역할', ['supporter', 'first', 'second', 'third'])],
    '카테고리': [('일반 역할카테고리', ['categories']), ('특수역할카테고리', ['special', 'end'])],
    '역할': [('운영 역할', [f'profile_{n}' for n in range(len(ROLE_CATEGORIES))])],
    '외활': [('시간 비율·요청방', ['away_activity', 'away_duration', 'away_channel'])],
    '예외': [('개인 예외', ['exempt_users']), ('역할 예외', ['exempt_roles'])],
    '기타': [('무법지대', ['lawless_channel', 'lawless_notice', 'lawless_target']), ('닉네임·경고', ['nickname_auto', 'warning']), ('닉네임 제외 역할', ['nickname_exclusions']), ('테러방지·활동률', ['raid_log'])],
    '인증': [('인증 역할·환영 메시지', [f'verify_{k}' for k in ('member', 'family', 'adult', 'minor', 'male', 'female', 'newface')] + ['welcome_channel', 'welcome'])],
}


def ensure_verification(database):
    with closing(database()) as db, db:
        db.execute('CREATE TABLE IF NOT EXISTS verification_settings (guild_id INTEGER PRIMARY KEY, member_role INTEGER, family_role INTEGER, adult_role INTEGER, minor_role INTEGER, male_role INTEGER, female_role INTEGER, welcome TEXT)')
        columns = {row[1] for row in db.execute('PRAGMA table_info(verification_settings)')}
        if 'newface_role' not in columns:
            db.execute('ALTER TABLE verification_settings ADD COLUMN newface_role INTEGER')
        if 'welcome_channel' not in columns:
            db.execute('ALTER TABLE verification_settings ADD COLUMN welcome_channel INTEGER')


def render_verification_welcome(template, user_id):
    return (template or '').replace('{user}', f'<@{int(user_id)}>')


def condition(field, guild_id):
    parts, values = [], []
    if field.scope == 'server':
        parts.append('guild_id=?')
        values.append(guild_id)
    if field.where:
        parts.append(f'{field.where[0]}=?')
        values.append(field.where[1])
    return (' WHERE ' + ' AND '.join(parts) if parts else ''), values


class Store:
    def __init__(self, database):
        self.database = database

    def read(self, guild_id, db=None):
        if db is None:
            with closing(self.database()) as connection:
                return self.read(guild_id, connection)
        tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        result = {}
        for key, field in FIELDS.items():
            rows = []
            if field.table in tables:
                clause, values = condition(field, guild_id)
                rows = db.execute(f'SELECT {field.column} FROM {field.table}' + clause, values).fetchall()
            result[key] = sorted({r[0] for r in rows}) if field.multiple else (bool(rows) if field.kind == 'toggle' else (rows[0][0] if rows else None))
        for key, default in (('away_activity', DEFAULT_ACTIVITY), ('away_duration', DEFAULT_AWAY)):
            if result[key] is None:
                result[key] = default
        result['_legacy_tiers'] = db.execute('SELECT amount,role_id FROM donation_tiers WHERE guild_id=? AND amount NOT IN (200000,400000,600000,1000000,3000000) ORDER BY amount', (guild_id,)).fetchall() if 'donation_tiers' in tables else []
        return result

    def commit(self, guild_id, base, draft):
        changed = {k for k in FIELDS if base[k] != draft[k]}
        if not changed:
            return changed
        with closing(self.database()) as db, db:
            db.execute('BEGIN IMMEDIATE')
            current = self.read(guild_id, db)
            protected = set(changed)
            groups = (
                {'pv_on','pv_cat','pv_lobby','pv_cap'},
                {'away_activity', 'away_duration'},
                {'categories', 'special', 'end', 'exempt_roles'},
                {'meeting', 'chat', 'notice', 'reason', 'log', 'lawless_channel'},
                {'supporter', 'first', 'second', 'third', *(f'tier_{n}' for n in TIERS)},
                {'lawless_channel', 'lawless_notice', 'lawless_target'},
                {k for k, field in FIELDS.items() if field.table == 'verification_settings'},
            )
            for group in groups:
                if group & changed:
                    protected.update(group)
            if any(current[k] != base[k] for k in protected):
                raise ValueError('다른 설정 변경이 먼저 저장됐습니다. 덮어쓰지 않았습니다. 패널을 새로 열어 주세요.')
            tier_keys = {f'tier_{n}' for n in TIERS}
            if changed & tier_keys:
                if current['_legacy_tiers'] != base['_legacy_tiers']:
                    raise ValueError('기존 금액별 역할 설정이 변경됐습니다. 패널을 새로 열어 주세요.')
                db.execute('DELETE FROM donation_tiers WHERE guild_id=?', (guild_id,))
                for amount in TIERS:
                    role_id = draft[f'tier_{amount}']
                    if role_id is not None:
                        db.execute('INSERT INTO donation_tiers VALUES (?,?,?)', (guild_id, amount * 10000, role_id))
            profile_keys = {k for k in FIELDS if k.startswith('profile_')}
            if changed & profile_keys:
                if any(current[k] != base[k] for k in profile_keys):
                    raise ValueError('운영 역할 설정이 변경됐습니다. 패널을 다시 열어 주세요.')
                for key in changed & profile_keys:
                    db.execute('DELETE FROM profile_roles WHERE guild_id=? AND category=?', (guild_id, FIELDS[key].where[1]))
            grouped = {}
            for key in sorted(changed):
                if key in tier_keys:
                    continue
                field = FIELDS[key]
                clause, values = condition(field, guild_id)
                value = draft[key]
                if field.multiple or field.where or field.kind == 'toggle' or field.table in ('meeting_chat', 'warning_settings', 'special_category_end', 'donation_supporter_role', 'away_settings'):
                    db.execute(f'DELETE FROM {field.table}' + clause, values)
                    items = value if field.multiple else ([guild_id] if field.kind == 'toggle' and value else ([] if value is None or field.kind == 'toggle' else [value]))
                    for item in items:
                        row = {'guild_id': guild_id} if field.scope == 'server' else {}
                        if field.where:
                            row[field.where[0]] = field.where[1]
                        row[field.column] = item
                        names = list(row)
                        db.execute(f"INSERT INTO {field.table} ({','.join(names)}) VALUES ({','.join('?' for _ in names)})", list(row.values()))
                else:
                    grouped.setdefault(field.table, {})[field.column] = value
            for table, updates in grouped.items():
                cursor = db.execute(f'SELECT * FROM {table} WHERE guild_id=?', (guild_id,))
                names = [c[0] for c in cursor.description]
                old = cursor.fetchone()
                row = dict(zip(names, old)) if old else {'guild_id': guild_id}
                if table == 'lawless_settings':
                    if not old:
                        row.update(notice='', target_template='', notice_id=None, is_open=0)
                    if 'channel_id' in updates and updates['channel_id'] != row.get('channel_id'):
                        row.update(notice_id=None, is_open=0)
                if table == 'donation_settings' and 'ranking_channel' in updates and updates['ranking_channel'] != row.get('ranking_channel'):
                    row['ranking_message'] = None
                row.update(updates)
                if table == 'lawless_settings' and row.get('channel_id') is None:
                    db.execute('DELETE FROM lawless_settings WHERE guild_id=?', (guild_id,))
                    continue
                columns = list(row)
                db.execute(f"INSERT INTO {table} ({','.join(columns)}) VALUES ({','.join('?' for _ in columns)}) ON CONFLICT(guild_id) DO UPDATE SET " + ','.join(f'{c}=excluded.{c}' for c in columns if c != 'guild_id'), list(row.values()))
            if 'chat' in changed:
                db.execute('DELETE FROM meeting_chat_rotation WHERE guild_id=?', (guild_id,))
        return changed


class PanelFeature:
    def __init__(self, bot, ns):
        self.bot, self.ns = bot, ns
        self.store = Store(ns['database'])
        self.lock = asyncio.Lock()
        ensure_verification(ns['database'])
        ensure_ratio(ns['database'])
        from member_logs import ensure_settings
        ensure_settings(ns['database'])

    def initialize(self):
        for name, method in (('meeting_chat_feature', 'connect'), ('donation_feature', None), ('category_feature', 'connect'), ('lawless_feature', 'connect'), ('deputy_feature', 'connect'), ('voice_activity_feature', 'connect')):
            feature = self.ns[name]
            context = feature.store.connection() if method is None else closing(getattr(feature, method)())
            with context:
                pass
        with closing(self.ns['category_feature'].special.connect()):
            pass
        with closing(self.ns['nickname_database']()):
            pass
        self.ns['get_exemption_roles'](0)

    def allowed(self, interaction, permission):
        if interaction.guild is None or self.ns['is_suspended'](interaction.user.id):
            return False
        owner = interaction.user.id == self.bot.application_owner_id
        if permission == 'bot_owner':
            return owner
        if permission == 'owner':
            return owner or interaction.user.id == interaction.guild.owner_id
        registered = self.ns['is_bot_administrator'](interaction.guild.id, interaction.user.id)
        if permission == 'registered':
            return owner or registered
        return owner or registered or interaction.user.id == interaction.guild.owner_id

    def info(self, guild_id):
        with closing(self.ns['database']()) as db:
            saved = db.execute('SELECT saved FROM raid_backups WHERE guild_id=?', (guild_id,)).fetchone()
        stamp = f'<t:{int(saved[0])}:F>' if saved else '없음'
        channel_id = self.ns['voice_activity_feature'].channel_id(guild_id)
        return f'**테러방지 마지막 저장 시점**\n{stamp}\n**통방 활동률 표시방**\n' + (f'<#{channel_id}>' if channel_id else '없음') + '\n활동률 채널 생성·위치 변경: `/통방인원체크`\n백업 실행: `/저장` · 복구: `/세팅`'

    def validate_reference(self, guild, key, value):
        if value is None:
            return
        field = FIELDS[key]
        if field.kind == 'role':
            role = guild.get_role(value)
            if role is None or role.is_default():
                raise ValueError(f'{field.label}: 현재 서버의 @everyone 이외 역할을 선택해 주세요.')
            if field.assignable and (role.managed or guild.me is None or not guild.me.guild_permissions.manage_roles or role >= guild.me.top_role):
                raise ValueError(f'{field.label}: 봇이 관리할 수 있는 하위 일반 역할이 필요합니다.')
        elif field.kind in ('category', 'lobby'):
            channel = guild.get_channel(value)
            kind = discord.CategoryChannel if key == 'pv_cat' else discord.VoiceChannel
            if not isinstance(channel, kind) or value in getattr(getattr(self.bot, 'personal_voice', None), 'rooms', {}):
                raise ValueError('고정 음성채널과 생성 카테고리를 선택해 주세요.')
            perms = channel.permissions_for(guild.me)
            if not (perms.view_channel and perms.move_members and perms.connect):
                raise ValueError('봇의 채널 보기, 연결, 멤버 이동 권한이 필요합니다.')
            if key == 'pv_cat' and not (perms.manage_channels and perms.manage_roles and perms.send_messages and perms.embed_links):
                raise ValueError('봇의 채널·권한 관리, 메시지 전송, 링크 첨부 권한이 필요합니다.')
        elif field.kind in ('text', 'voice'):
            channel = guild.get_channel(value)
            valid = isinstance(channel, discord.TextChannel) if field.kind == 'text' else isinstance(channel, (discord.VoiceChannel, discord.StageChannel))
            if not valid:
                raise ValueError(f'{field.label}: 올바른 서버 채널을 선택해 주세요.')
            perms = channel.permissions_for(guild.me)
            if not perms.view_channel or (field.kind == 'text' and not perms.send_messages):
                raise ValueError(f'{field.label}: 봇의 채널 보기·메시지 보내기 권한을 확인해 주세요.')
        elif field.kind == 'user':
            user = guild.get_member(value) or self.bot.get_user(value)
            if user is not None and user.bot:
                raise ValueError('봇 계정은 등록할 수 없습니다.')

    async def validate(self, panel, interaction):
        changed = panel.changed()
        draft, guild = panel.draft, interaction.guild
        for key in changed:
            field = FIELDS[key]
            if not self.allowed(interaction, field.permission):
                raise ValueError(f'{field.label}: 변경 권한이 없습니다.')
            if field.kind == 'duration' and (not isinstance(draft[key], int) or draft[key] <= 0 or draft[key] % 60):
                raise ValueError(f'{field.label}: 올바른 시간·분을 입력해 주세요.')
            values = set(draft[key]) - set(panel.base[key]) if field.multiple else [draft[key]]
            for value in values:
                self.validate_reference(guild, key, value)
        if changed & {'pv_on','pv_cat','pv_lobby','pv_cap'} and draft['pv_on']:
            for key in ('pv_lobby','pv_cat'):
                if not draft[key]:
                    raise ValueError('개인 음성방의 생성용 채널과 카테고리를 모두 선택해 주세요.')
                self.validate_reference(guild,key,draft[key])
        if any(k.startswith('profile_') for k in changed):
            roles = [draft[k] for k in FIELDS if k.startswith('profile_') and draft[k] is not None]
            if len(roles) != len(set(roles)):
                raise ValueError('운영 분류별 역할은 서로 다르게 지정해 주세요.')
        if any(FIELDS[k].table == 'verification_settings' for k in changed):
            roles = [draft[k] for k in FIELDS if k.startswith('verify_') and draft[k] is not None]
            if len(roles) != len(set(roles)):
                raise ValueError('인증 역할 7개는 서로 다른 역할로 지정해 주세요.')
        for key in changed & {'donation_text', 'ranking_text'}:
            text = draft[key]
            if not text:
                raise ValueError('후원 메시지 양식은 비울 수 없습니다.')
            if key == 'donation_text' and ('{user}' not in text or not any(tag in text for tag in ('{money}', '{moeny}', '{usermoney}'))):
                raise ValueError('후원메시지에는 {user}와 {money} 또는 {usermoney}가 필요합니다.')
            if key == 'ranking_text':
                from donations import render_ranking
                if not all('{' + rank + kind + '}' in text for rank in ('1st', '2nd', '3rd') for kind in ('user', 'money')):
                    raise ValueError('랭킹 양식에는 1·2·3위의 유저와 금액 태그 6개가 필요합니다.')
                if len(render_ranking(text, [(10**20, 10**18)] * 3)) > 2000:
                    raise ValueError('치환한 랭킹 메시지가 너무 깁니다. 내용을 줄여 주세요.')
        if changed & {'categories', 'special', 'end', 'exempt_roles'}:
            normal, special, excluded = (set(draft[k]) for k in ('categories', 'special', 'exempt_roles'))
            if normal & special or (normal | special) & excluded or draft['end'] in normal | special:
                raise ValueError('일반·특수 카테고리, 예외역할, 마지막 특수카테고리는 겹칠 수 없습니다.')
            end = guild.get_role(draft['end']) if draft['end'] else None
            if end and any(end >= role for role in guild.roles if role.id in special):
                raise ValueError('마지막 특수카테고리는 모든 특수카테고리보다 아래여야 합니다.')
        donation_keys = {'supporter', 'first', 'second', 'third', *(f'tier_{n}' for n in TIERS)}
        if changed & donation_keys:
            ids = [draft[k] for k in donation_keys if draft[k]]
            if len(ids) != len(set(ids)):
                raise ValueError('금액별·순위별·기본 후원자 역할은 서로 다르게 지정해 주세요.')
            with self.ns['donation_feature'].store.connection() as db:
                legacy = [r[0] for r in db.execute('SELECT role_id FROM donation_tiers WHERE guild_id=? AND amount NOT IN (200000,400000,600000,1000000,3000000)', (guild.id,))]
            if not changed & {f'tier_{n}' for n in TIERS} and set(legacy) & set(ids):
                raise ValueError('이 역할은 기존 다른 금액 단계에서 사용 중입니다. 기존 금액 설정을 먼저 정리해 주세요.')
            with self.ns['donation_feature'].store.connection() as db:
                tracked = {kind: {r[0] for r in db.execute(f'SELECT DISTINCT role_id FROM {table} WHERE guild_id=?', (guild.id,))} for kind, table in (('rank', 'donation_role_assignments'), ('tier', 'donation_tier_assignments'), ('common', 'donation_supporter_assignments'))}
            new_rank = {draft[k] for k in ('first', 'second', 'third')} - {None}
            new_tier = {draft[f'tier_{n}'] for n in TIERS} - {None}
            new_common = {draft['supporter']} - {None}
            if new_rank & (tracked['tier'] | tracked['common']) or new_tier & (tracked['rank'] | tracked['common']) or new_common & (tracked['rank'] | tracked['tier']):
                raise ValueError('다른 후원 종류에서 지급 중인 역할입니다. 기존 설정을 해제·적용해 회수를 마친 뒤 다시 지정해 주세요.')
        if changed & {'chat', 'notice', 'reason', 'log', 'lawless_channel'}:
            if draft['chat'] and draft['chat'] in (draft['notice'], draft['reason'], draft['log'], draft['lawless_channel']):
                raise ValueError('회의채팅방은 공지·사유·로그·무법지대 채널과 겹칠 수 없습니다.')
            if draft['chat']:
                from types import SimpleNamespace
                await self.ns['meeting_chat_feature'].validate(guild, draft['chat'], SimpleNamespace(notice_channel_id=draft['notice'], reason_channel_id=draft['reason'], log_channel_id=draft['log']))
            rotation = self.ns['meeting_chat_feature'].rotation(guild.id)
            if rotation and rotation['phase'] != 'done':
                raise ValueError('회의채팅방 교체가 미완료입니다. 회의 종료를 마친 뒤 설정해 주세요.')
        if changed & {'lawless_channel', 'lawless_notice', 'lawless_target'} and draft['lawless_channel']:
            if not draft['lawless_notice'] or not draft['lawless_target'] or '{user}' not in draft['lawless_target']:
                raise ValueError('무법지대 공지와 {user}가 포함된 대상 메시지를 입력해 주세요.')
            await self.ns['lawless_feature'].channel(guild, draft['lawless_channel'])
            config = self.ns['lawless_feature'].settings(guild.id)
            if config and config['is_open']:
                raise ValueError('무법지대 종료 후 설정을 변경해 주세요.')
        if changed & {'ranking_channel', 'ranking_text'} and draft['ranking_channel']:
            channel = guild.get_channel(draft['ranking_channel'])
            if channel is None or not channel.permissions_for(guild.me).read_message_history:
                raise ValueError('랭킹방의 메시지 기록 보기 권한이 필요합니다.')

    async def apply(self, panel, interaction):
        raid = self.ns['antiraid_feature']
        if raid.lock(interaction.guild.id).locked():
            raise ValueError('저장·세팅 중입니다. 작업 종료 후 적용해 주세요.')
        async with self.lock, AsyncExitStack() as stack:
            await stack.enter_async_context(raid.lock(interaction.guild.id))
            await stack.enter_async_context(self.ns['meeting_chat_feature'].lock(interaction.guild.id))
            await stack.enter_async_context(self.ns['donation_feature'].lock)
            lawless = self.ns['lawless_feature']
            await stack.enter_async_context(lawless.locks.setdefault(interaction.guild.id, asyncio.Lock()))
            await self.validate(panel, interaction)
            changed = self.store.commit(interaction.guild.id, panel.base, panel.draft)
        return changed

    async def refresh(self, guild, changed):
        problems = []
        donation = self.ns['donation_feature']
        if changed & {'supporter', 'first', 'second', 'third', *(f'tier_{n}' for n in TIERS), 'ranking_channel', 'ranking_text'}:
            async with donation.lock:
                try:
                    if changed & {'supporter', 'first', 'second', 'third', *(f'tier_{n}' for n in TIERS)}:
                        await donation.update_rank_roles(guild.id)
                    config = donation.store.settings(guild.id)
                    if changed & {'ranking_channel', 'ranking_text'} and config['ranking_channel'] and config['ranking_template']:
                        await donation.update_ranking(guild.id)
                except (ValueError, discord.HTTPException) as exc:
                    problems.append(f'후원 자동 반영: {str(exc)[:350]}')
        category = self.ns['category_feature']
        if changed & {'categories', 'special', 'end', 'exempt_users', 'exempt_roles'}:
            for target in (self.bot.guilds if 'exempt_users' in changed else [guild]):
                category.queue(target)
        if changed & {'categories', 'special', 'end', 'exempt_users', 'exempt_roles', 'nickname_exclusions', 'nickname_auto', 'profile_0', 'profile_1'}:
            for target in (self.bot.guilds if 'exempt_users' in changed else [guild]):
                if self.ns['nickname_auto_enabled'](target.id):
                    try:
                        members = [member async for member in target.fetch_members(limit=None)]
                        self.ns['queue_nickname_updates'](target, members)
                    except (discord.HTTPException, discord.ClientException):
                        problems.append('닉네임 인원 조회 실패 · /역할닉설정으로 재시도')
        if changed & {'lawless_channel', 'lawless_notice', 'lawless_target'}:
            feature = self.ns['lawless_feature']
            async with feature.locks.setdefault(guild.id, asyncio.Lock()):
                config = feature.settings(guild.id)
                if config:
                    try:
                        channel = await feature.channel(guild, config['channel_id'])
                        await feature.ensure_notice(channel, guild.id, config)
                        await feature.set_writable(channel, config['is_open'])
                    except (ValueError, discord.HTTPException) as exc:
                        problems.append(f'무법지대 공지·잠금: {type(exc).__name__}')
        return problems


class TextModal(discord.ui.Modal):
    def __init__(self, panel, key):
        field = FIELDS[key]
        super().__init__(title=field.label[:45], timeout=600)
        self.panel, self.key, self.revision = panel, key, panel.revision
        self.input = discord.ui.TextInput(label=field.label[:45], style=discord.TextStyle.paragraph, default=str(panel.draft[key] or ''), required=False, max_length=field.limit)
        if field.kind == 'duration':
            self.input.style = discord.TextStyle.short
            self.input.default = format_duration(panel.draft[key])
            self.input.required = True
            self.input.max_length = 8
            self.input.placeholder = '시간.분 (예: 4.30 = 4시간 30분, 1 = 1시간)'
        if field.kind == 'cap':
            self.input.style = discord.TextStyle.short
            self.input.default = str(panel.draft[key] or 0)
            self.input.max_length = 2
        if key == 'welcome':
            self.input.placeholder = '{user}님, 인증을 완료하셨습니다. 환영합니다!'
        self.add_item(self.input)

    async def on_submit(self, interaction):
        if not await acknowledge(interaction):
            return
        async with self.panel.operation_lock:
            await self.submit(interaction)

    async def submit(self, interaction):
        panel = self.panel
        if not await panel.authorize(interaction):
            return
        if panel.revision != self.revision:
            await private_reply(interaction, '화면이 변경됐습니다. 입력창을 다시 열어 주세요.', ephemeral=True)
            return
        if not panel.feature.allowed(interaction, FIELDS[self.key].permission):
            await private_reply(interaction, '설정 변경 권한이 없습니다.', ephemeral=True)
            return
        try:
            value = parse_duration(self.input.value) if FIELDS[self.key].kind == 'duration' else self.input.value.strip() or None
            if self.key == 'pv_cap':
                if not value or not value.isascii() or not value.isdecimal() or int(value)>99:
                    raise ValueError('0~99 사이의 숫자를 입력하세요.')
                value = int(value)
        except ValueError as exc:
            await private_reply(interaction, str(exc), ephemeral=True)
            return
        panel.draft[self.key] = value
        panel.revision += 1
        await panel.redraw(interaction)

    async def on_error(self, interaction, error):
        LOG.error('설정 입력창 오류', exc_info=error)
        if not interaction.response.is_done():
            await private_reply(interaction, '입력 내용을 반영하지 못했습니다. 패널을 다시 열어 주세요.', ephemeral=True)


class Panel(discord.ui.LayoutView):
    def __init__(self, feature, interaction):
        super().__init__(timeout=900)
        self.feature, self.guild = feature, interaction.guild
        self.user_id = interaction.user.id
        self.access = {k: feature.allowed(interaction, f.permission) for k, f in FIELDS.items()}
        self.base = feature.store.read(self.guild.id)
        self.draft = copy.deepcopy(self.base)
        self.category = None
        self.tab = self.page = self.revision = 0
        self.closed = self.busy = False
        self.completed = False
        self.message = None
        self.operation_lock = asyncio.Lock()
        self.modal_buttons = set()
        self.status = ''
        self.pending_refresh = set()
        self.build()

    def changed(self):
        return {k for k in FIELDS if self.base[k] != self.draft[k]}

    async def authorize(self, interaction):
        if interaction.user.id != self.user_id or interaction.guild_id != self.guild.id or not self.feature.allowed(interaction, 'manager'):
            await private_reply(interaction, '이 패널을 사용할 권한이 없습니다.', ephemeral=True)
            return False
        if self.closed or self.busy:
            await private_reply(interaction, '닫혔거나 적용 중인 패널입니다. /설정패널로 다시 열어 주세요.', ephemeral=True)
            return False
        return True

    async def interaction_check(self, interaction):
        if (interaction.data or {}).get('custom_id') not in self.modal_buttons:
            if not await acknowledge(interaction):
                return False
        if (interaction.data or {}).get('custom_id') in ('settings-panel:confirm', 'settings-panel:close'):
            return await self.completion_authorized(interaction)
        if self.closed and self.pending_refresh and (interaction.data or {}).get('custom_id') == 'settings-panel:retry':
            return await self.retry_authorized(interaction)
        return await self.authorize(interaction)

    async def completion_authorized(self, interaction):
        if not self.completed or not self.closed or self.busy or interaction.user.id != self.user_id or interaction.guild_id != self.guild.id:
            await private_reply(interaction, '이 완료 화면을 사용할 수 없습니다.', ephemeral=True)
            return False
        return True

    async def reopen(self, interaction):
        if not await acknowledge(interaction):
            return
        async with self.operation_lock:
            if not await self.completion_authorized(interaction):
                return
            if not self.feature.allowed(interaction, 'manager'):
                await private_reply(interaction, '설정패널을 열 권한이 없습니다.', ephemeral=True)
                return
            self.access = {k: self.feature.allowed(interaction, f.permission) for k, f in FIELDS.items()}
            self.base = self.feature.store.read(self.guild.id)
            self.draft = copy.deepcopy(self.base)
            self.category = None
            self.tab = self.page = 0
            self.revision += 1
            self.closed = False
            self.completed = False
            self.pending_refresh.clear()
            self.status = ''
            await self.redraw(interaction)

    async def close_completed(self, interaction):
        if not await acknowledge(interaction):
            return
        async with self.operation_lock:
            if not await self.completion_authorized(interaction):
                return
            self.completed = False
            self.pending_refresh.clear()
            self.status = '설정패널을 닫았습니다. 저장된 설정은 유지됩니다.'
            await self.redraw(interaction)
            self.stop()

    async def retry_authorized(self, interaction):
        if self.busy or interaction.user.id != self.user_id or interaction.guild_id != self.guild.id or any(not self.feature.allowed(interaction, FIELDS[k].permission) for k in self.pending_refresh):
            await private_reply(interaction, '적용 중이거나 재시도 권한이 없습니다.', ephemeral=True)
            return False
        return True

    def button(self, label, callback, *, style=discord.ButtonStyle.secondary, disabled=False, modal=False):
        item = discord.ui.Button(label=label, style=style, disabled=disabled)
        if modal:
            self.modal_buttons.add(item.custom_id)
        revision = self.revision
        async def run(interaction):
            if modal:
                if self.operation_lock.locked():
                    await private_reply(interaction, '처리 중입니다. 잠시 후 다시 눌러 주세요.', ephemeral=True)
                    return
            elif not await acknowledge(interaction):
                return
            async with self.operation_lock:
                if not await self.authorize(interaction):
                    return
                if revision != self.revision:
                    await private_reply(interaction, '화면이 갱신됐습니다. 현재 버튼을 다시 눌러 주세요.', ephemeral=True)
                    return
                await callback(interaction)
        item.callback = run
        return item

    def menu(self, item, callback):
        revision = self.revision
        async def run(interaction):
            if not await acknowledge(interaction):
                return
            async with self.operation_lock:
                if not await self.authorize(interaction):
                    return
                if revision != self.revision:
                    await private_reply(interaction, '화면이 갱신됐습니다. 다시 선택해 주세요.', ephemeral=True)
                    return
                await callback(interaction, item)
        item.callback = run
        return discord.ui.ActionRow(item)

    async def redraw(self, interaction):
        if not await acknowledge(interaction):
            return
        self.build()
        await interaction.edit_original_response(view=self, allowed_mentions=discord.AllowedMentions.none())

    def available_pages(self):
        return [(label, keys) for label, keys in PAGES[self.category] if any(self.access[k] for k in keys)]

    def display(self, key, value):
        field = FIELDS[key]
        if field.kind == 'duration':
            return format_duration(value)
        if value is None:
            return '없음'
        if field.kind == 'role':
            role = self.guild.get_role(value)
            return role.mention if role else f'삭제되었거나 확인 불가한 역할 · {value}'
        if field.kind == 'user':
            user = self.guild.get_member(value) or self.feature.bot.get_user(value)
            name = discord.utils.escape_markdown(user.display_name[:70]) if user else '서버 밖 또는 확인되지 않은 유저'
            return f'<@{value}> · {name}'
        if field.kind in ('text', 'voice', 'category', 'lobby'):
            return f'<#{value}>' if self.guild.get_channel(value) else f'삭제되었거나 확인 불가한 채널 · {value}'
        if field.kind == 'toggle':
            return '켜짐' if value else '꺼짐'
        return discord.utils.escape_mentions(str(value))[:650] or '없음'

    def reference_picker(self, key, adding=False):
        field = FIELDS[key]
        defaults = []
        value = self.draft[key]
        if not adding and value:
            obj = self.guild.get_role(value) if field.kind == 'role' else self.guild.get_channel(value)
            if obj:
                defaults = [obj]
        opts = dict(placeholder=('추가할 ' if adding else '') + field.label + ' 선택', min_values=0, max_values=25 if adding else 1, disabled=not self.access[key])
        if field.kind == 'role':
            item = discord.ui.RoleSelect(default_values=defaults, **opts)
        elif field.kind == 'user':
            item = discord.ui.UserSelect(**opts)
        else:
            kinds = [discord.ChannelType.text, discord.ChannelType.news] if field.kind == 'text' else [discord.ChannelType.voice, discord.ChannelType.stage_voice]
            if field.kind == 'category':
                kinds = [discord.ChannelType.category]
            if field.kind == 'lobby':
                kinds = [discord.ChannelType.voice]
            item = discord.ui.ChannelSelect(channel_types=kinds, default_values=defaults, **opts)
        async def selected(interaction, select):
            if not self.feature.allowed(interaction, field.permission):
                await private_reply(interaction, '변경 권한이 없습니다.', ephemeral=True)
                return
            values = [v.id for v in select.values]
            try:
                for obj in select.values:
                    if field.kind == 'user' and obj.bot:
                        raise ValueError('봇 계정은 등록할 수 없습니다.')
                    self.feature.validate_reference(self.guild, key, obj.id)
            except ValueError as exc:
                await private_reply(interaction, str(exc), ephemeral=True)
                return
            if adding:
                self.draft[key] = sorted(set(self.draft[key]) | set(values))
            else:
                self.draft[key] = values[0] if values else None
            self.revision += 1
            await self.redraw(interaction)
        return self.menu(item, selected)

    def build(self):
        self.clear_items()
        self.modal_buttons.clear()
        box = discord.ui.Container(accent_colour=discord.Colour.blurple())
        box.add_item(discord.ui.TextDisplay('## 고죠봇 설정'))
        if self.closed:
            box.add_item(discord.ui.TextDisplay(self.status or '종료된 패널입니다.'))
            if self.completed:
                confirm = discord.ui.Button(label='확인', custom_id='settings-panel:confirm', style=discord.ButtonStyle.primary, disabled=self.busy)
                close = discord.ui.Button(label='닫기', custom_id='settings-panel:close', style=discord.ButtonStyle.secondary, disabled=self.busy)
                confirm.callback, close.callback = self.reopen, self.close_completed
                box.add_item(discord.ui.ActionRow(confirm, close))
            if self.pending_refresh:
                retry = discord.ui.Button(label='자동 반영 재시도', custom_id='settings-panel:retry', style=discord.ButtonStyle.primary, disabled=self.busy)
                retry.callback = self.retry_refresh
                box.add_item(discord.ui.ActionRow(retry))
            self.add_item(box)
            return
        options = [discord.SelectOption(label=c, value=c, default=c == self.category) for c in CATEGORIES if any(self.access[k] for _, keys in PAGES[c] for k in keys)]
        menu = discord.ui.Select(placeholder='선택하세요', options=options)
        async def category_changed(interaction, item):
            self.category, self.tab, self.page = item.values[0], 0, 0
            self.revision += 1
            await self.redraw(interaction)
        box.add_item(self.menu(menu, category_changed))
        if self.category is None:
            box.add_item(discord.ui.TextDisplay('없음'))
        else:
            pages = self.available_pages()
            self.tab = min(self.tab, len(pages) - 1)
            if len(pages) > 1:
                tabs = discord.ui.Select(placeholder='세부 설정', options=[discord.SelectOption(label=label, value=str(n), default=n == self.tab) for n, (label, _) in enumerate(pages)])
                async def tab_changed(interaction, item):
                    self.tab, self.page = int(item.values[0]), 0
                    self.revision += 1
                    await self.redraw(interaction)
                box.add_item(self.menu(tabs, tab_changed))
            _, keys = pages[self.tab]
            for key in keys:
                if not self.access[key]:
                    continue
                field, value = FIELDS[key], self.draft[key]
                suffix = ' · 변경 예정' if key in self.changed() else ''
                scope = ' · 봇 전체 공통' if field.scope == 'global' else ''
                box.add_item(discord.ui.TextDisplay(f'**{field.label}{scope}{suffix}**'))
                if field.multiple:
                    ids = list(value)
                    if field.kind == 'role':
                        ids.sort(key=lambda uid: getattr(self.guild.get_role(uid), 'position', -1), reverse=True)
                    total = max(1, (len(ids) + PAGE_SIZE - 1) // PAGE_SIZE)
                    self.page = min(self.page, total - 1)
                    for index, uid in enumerate(ids[self.page * PAGE_SIZE:(self.page + 1) * PAGE_SIZE], self.page * PAGE_SIZE + 1):
                        async def remove(interaction, k=key, target=uid):
                            if not self.feature.allowed(interaction, FIELDS[k].permission):
                                await private_reply(interaction, '변경 권한이 없습니다.', ephemeral=True)
                                return
                            self.draft[k] = [v for v in self.draft[k] if v != target]
                            self.revision += 1
                            await self.redraw(interaction)
                        box.add_item(discord.ui.Section(discord.ui.TextDisplay(f'{index}. {self.display(key, uid)}'), accessory=self.button('✕', remove)))
                    if not ids:
                        box.add_item(discord.ui.TextDisplay('없음'))
                    async def previous(interaction):
                        self.page -= 1
                        self.revision += 1
                        await self.redraw(interaction)
                    async def following(interaction):
                        self.page += 1
                        self.revision += 1
                        await self.redraw(interaction)
                    box.add_item(discord.ui.ActionRow(self.button('◀ 이전', previous, disabled=self.page == 0), self.button(f'{self.page + 1}/{total}', previous, disabled=True), self.button('다음 ▶', following, disabled=self.page + 1 == total)))
                    box.add_item(self.reference_picker(key, adding=True))
                elif field.kind in ('message', 'duration', 'cap'):
                    async def edit(interaction, k=key):
                        if not self.feature.allowed(interaction, FIELDS[k].permission):
                            await private_reply(interaction, '변경 권한이 없습니다.', ephemeral=True)
                            return
                        await interaction.response.send_modal(TextModal(self, k))
                    box.add_item(discord.ui.Section(discord.ui.TextDisplay(self.display(key, value)), accessory=self.button('수정', edit, modal=True)))
                    if key == 'welcome' and value:
                        preview = render_verification_welcome(value, self.user_id)
                        box.add_item(discord.ui.TextDisplay('**미리보기 · 본인 기준**\n' + preview[:650]))
                elif field.kind == 'toggle':
                    async def toggle(interaction, k=key):
                        self.draft[k] = not self.draft[k]
                        self.revision += 1
                        await self.redraw(interaction)
                    box.add_item(discord.ui.Section(discord.ui.TextDisplay(self.display(key, value)), accessory=self.button('켜기 / 끄기', toggle)))
                else:
                    if value and ('확인 불가' in self.display(key, value)):
                        box.add_item(discord.ui.TextDisplay(self.display(key, value)))
                    box.add_item(self.reference_picker(key))
            if self.category == '개인 음성방':
                box.add_item(discord.ui.TextDisplay('생성용 음성채널에 입장하면 지정한 카테고리에 방이 생깁니다. 기본 인원은 0(무제한)입니다.'))
            if self.category == '기타' and keys == ['raid_log']:
                box.add_item(discord.ui.TextDisplay(self.feature.info(self.guild.id)))
            if self.category == '인증':
                box.add_item(discord.ui.TextDisplay('/인증에서 나이·성별을 선택하고 전송하면 공통 역할 3개와 선택 역할 2개를 지급합니다.\n환영 메시지의 {user}는 인증한 유저 멘션이며, 지정한 메인채팅방에 전송됩니다.'))
            if self.category == '외활':
                box.add_item(discord.ui.TextDisplay('시간.분으로 입력합니다. 4.30은 4시간 30분, 0.30은 30분입니다.\n활동시간만큼 활동하면 외활시간만큼 사용할 수 있습니다. 적용을 눌러 저장하세요.'))
            if self.category == '후원역할' and self.tab == 0 and self.base['_legacy_tiers']:
                old = '\n'.join(f'{amount:,}원: <@&{role}>' for amount, role in self.base['_legacy_tiers'])
                box.add_item(discord.ui.TextDisplay('**기존 다른 금액 단계**\n' + old[:700] + '\n금액별 역할을 변경·적용하면 기존 단계 전체를 위 5개 금액 설정으로 교체합니다.'))
        if self.status:
            box.add_item(discord.ui.TextDisplay(self.status[:900]))
        count = len(self.changed())
        if self.category in ('후원', '후원역할'):
            async def reapply(interaction):
                await self.apply_changes(interaction, refresh_only=True)
            box.add_item(discord.ui.ActionRow(self.button('저장값 다시 반영', reapply, disabled=bool(count))))
        box.add_item(discord.ui.TextDisplay(f'변경 예정 {count}개 · 적용 시 모든 페이지의 변경을 저장합니다.\n취소하거나 15분 동안 조작하지 않으면 임시 변경을 버립니다.'))
        box.add_item(discord.ui.ActionRow(self.button('취소', self.cancel), self.button('적용', self.apply_changes, style=discord.ButtonStyle.primary, disabled=not count)))
        self.add_item(box)

    async def cancel(self, interaction):
        self.closed, self.status = True, '취소했습니다. 기존 설정을 유지합니다.'
        self.draft = copy.deepcopy(self.base)
        await self.redraw(interaction)
        self.stop()

    async def apply_changes(self, interaction, refresh_only=False):
        if not await acknowledge(interaction):
            return
        self.busy = True
        try:
            async with asyncio.timeout(120):
                changed = await self.feature.apply(self, interaction)
                if refresh_only:
                    changed = {k for _, keys in PAGES[self.category] for k in keys if self.feature.allowed(interaction, FIELDS[k].permission)}
        except (ValueError, sqlite3.Error, discord.HTTPException, TimeoutError) as exc:
            self.busy = False
            self.status = str(exc) if isinstance(exc, ValueError) else f'저장하지 못했습니다. ({type(exc).__name__})'
            self.build()
            await interaction.edit_original_response(view=self, allowed_mentions=discord.AllowedMentions.none())
            return
        self.closed = True
        self.status = '저장된 현재 설정으로 자동 기능을 다시 반영 중입니다.' if refresh_only else f'설정 {len(changed)}개를 저장했습니다. 관련 자동 기능을 갱신 중입니다.'
        self.build()
        try:
            await interaction.edit_original_response(view=self, allowed_mentions=discord.AllowedMentions.none())
        except discord.HTTPException:
            LOG.warning('설정 저장 메시지 갱신 실패 · 자동 반영은 계속합니다.')
        try:
            async with asyncio.timeout(600):
                problems = await self.feature.refresh(self.guild, changed)
            self.status = '설정 적용 완료. 자동 역할·닉네임 작업이 필요한 경우 순서대로 처리됩니다.'
            if problems:
                self.pending_refresh = changed
                self.status = '설정 저장 완료 · 일부 자동 반영 확인 필요\n' + '\n'.join(problems)
        except Exception as exc:
            LOG.exception('설정 저장 후 자동 반영 실패')
            self.pending_refresh = changed
            self.status = f'설정은 저장됐습니다. 자동 반영을 완료하지 못했습니다. ({type(exc).__name__})'
        self.busy = False
        self.completed = True
        self.build()
        try:
            await interaction.edit_original_response(view=self, allowed_mentions=discord.AllowedMentions.none())
        except discord.HTTPException:
            LOG.warning('설정 패널 완료 메시지를 갱신하지 못했습니다.')

    async def retry_refresh(self, interaction):
        if not await self.retry_authorized(interaction):
            return
        if not await acknowledge(interaction):
            return
        self.busy = True
        changed = set(self.pending_refresh)
        try:
            async with asyncio.timeout(600):
                problems = await self.feature.refresh(self.guild, changed)
            self.status = '자동 반영을 다시 요청했습니다.' if not problems else '설정은 저장되어 있습니다. 확인 필요:\n' + '\n'.join(problems)
            if not problems:
                self.pending_refresh.clear()
        except Exception as exc:
            LOG.exception('설정 자동 반영 재시도 실패')
            self.status = f'설정은 저장되어 있습니다. 자동 반영 실패: {type(exc).__name__}'
        finally:
            self.busy = False
        self.build()
        await interaction.edit_original_response(view=self, allowed_mentions=discord.AllowedMentions.none())

    async def on_timeout(self):
        if self.busy:
            return
        if self.closed:
            self.completed = False
            self.pending_refresh.clear()
            self.build()
            if self.message:
                try:
                    await self.message.edit(view=self, allowed_mentions=discord.AllowedMentions.none())
                except discord.HTTPException:
                    pass
            return
        self.closed = True
        self.draft = copy.deepcopy(self.base)
        self.status = '시간이 만료되어 임시 변경을 취소했습니다. /설정패널로 다시 열어 주세요.'
        self.build()
        if self.message:
            try:
                await self.message.edit(view=self, allowed_mentions=discord.AllowedMentions.none())
            except discord.HTTPException:
                pass

    async def on_error(self, interaction, error, item):
        if isinstance(error, discord.NotFound) and error.code == 10062:
            LOG.warning('설정패널 요청 만료: /설정패널로 다시 열어 주세요.')
            return
        LOG.error('설정 패널 오류', exc_info=error)
        self.busy = False
        await private_reply(interaction, '처리하지 못했습니다. 패널을 다시 열어 저장 상태를 확인해 주세요.', ephemeral=True)


def install(bot, ns):
    feature = PanelFeature(bot, ns)

    @bot.tree.command(name='설정패널', description='·')
    @app_commands.guild_only()
    async def open_panel(interaction: discord.Interaction):
        if not await acknowledge(interaction):
            return
        if not feature.allowed(interaction, 'manager'):
            await private_reply(interaction, '봇 소유자·서버 소유자·등록된 관리자만 사용할 수 있습니다.', ephemeral=True)
            return
        feature.initialize()
        panel = Panel(feature, interaction)
        panel.message = await interaction.followup.send(view=panel, ephemeral=True, wait=True, allowed_mentions=discord.AllowedMentions.none())

    for name in REPLACED:
        bot.tree.remove_command(name)
    import verification
    feature.verification = verification.install(bot, feature)
    import member_logs
    feature.member_logs = member_logs.install(bot, ns['database'], feature)
    return feature
