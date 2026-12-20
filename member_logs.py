import asyncio
import logging
from contextlib import closing

import discord
from discord import app_commands


LOG = logging.getLogger(__name__)


LOG_CATEGORY = '╭──・⋆・🚪・입퇴장로그・⋆・──╮'
LOG_CHANNELS = ('╭『📥』ㆍ입장로그', '╰『📤』ㆍ퇴장로그')


def is_log_name(name):
    return any(word in name for word in ('입장로그', '퇴장로그', '입퇴장로그'))


def exclude_logs(data):
    """Filter both current snapshots and older snapshots before reconciliation."""
    removed = {c['id'] for c in data['channels'] if is_log_name(c['name'])}
    data['channels'] = [c for c in data['channels'] if c['id'] not in removed]
    for c in data['channels']:
        if c.get('category') in removed:
            c['category'] = None
    settings = data.get('settings', {})
    settings.pop('member_log_settings', None)
    settings.get('__database__', {}).get('tables', {}).pop('member_log_settings', None)
    data.pop('panel_names', None)


def ensure_settings(database):
    with closing(database()) as db, db:
        db.execute('CREATE TABLE IF NOT EXISTS member_log_settings (guild_id INTEGER PRIMARY KEY, join_channel INTEGER, leave_channel INTEGER)')
        db.execute('CREATE TABLE IF NOT EXISTS member_invite_counts (guild_id INTEGER NOT NULL, inviter_id INTEGER NOT NULL, total INTEGER NOT NULL DEFAULT 0, PRIMARY KEY(guild_id,inviter_id))')


def make_embed(member, joined, now, inviter=None, banner=None, member_count=None):
    event_time = (member.joined_at or now) if joined else now
    label = '입장시각' if joined else '퇴장시각'
    name = discord.utils.escape_markdown(member.display_name)
    description = f'{member.mention}\n{name} ({member.id})\n\n{label} : {discord.utils.format_dt(event_time, "F")}\n\n계정생성시각 : {discord.utils.format_dt(member.created_at, "F")} ({discord.utils.format_dt(member.created_at, "R")})'
    if joined:
        description += f'\n\n초대유저 : {inviter or "#n/0"}'
    count_text = f'{member_count:,}명' if member_count is not None else '확인 불가'
    description += f'\n\n{discord.utils.format_dt(event_time, "R")} · 서버 인원 {count_text}'
    embed = discord.Embed(description=description, colour=discord.Colour.blue() if joined else discord.Colour.red())
    embed.set_thumbnail(url=str(member.display_avatar.url))
    if banner:
        embed.set_image(url=str(banner.url))
    return embed


WRITE_FLAGS = ('send_messages', 'send_messages_in_threads',
               'create_public_threads', 'create_private_threads')


def log_overwrites(guild, existing):
    # Work on copies so the caller can compare against the original permissions.
    result = {}
    for target, current in existing.items():
        rule = discord.PermissionOverwrite.from_pair(*current.pair())
        if target.id == guild.me.id:
            target = guild.me
        elif target.id == guild.id:
            target = guild.default_role
        elif not getattr(target, 'bot', False):
            # An explicit allow on a role or user overrides the @everyone deny.
            for flag in WRITE_FLAGS:
                if getattr(rule, flag) is True:
                    setattr(rule, flag, None)
        if not rule.is_empty():
            result[target] = rule
    base = result.setdefault(guild.default_role, discord.PermissionOverwrite())
    for flag in WRITE_FLAGS:
        setattr(base, flag, False)
    # Preserve deliberate privacy restrictions.
    if base.view_channel is not False:
        base.view_channel = True
    if base.read_message_history is not False:
        base.read_message_history = True
    writer = result.setdefault(guild.me, discord.PermissionOverwrite())
    writer.update(view_channel=True, read_message_history=True, send_messages=True, embed_links=True)
    return result


async def lock_log(guild, channel):
    current = channel.overwrites
    desired = log_overwrites(guild, current)
    if current != desired:
        await channel.edit(overwrites=desired, reason='입퇴장 로그 읽기 전용 설정')


async def disable_system_notices(guild):
    """Keep unrelated system channel preferences and the channel itself intact."""
    flags = getattr(guild, 'system_channel_flags', None)
    if flags is None:
        return
    before = flags.value
    flags.join_notifications = False
    flags.join_notification_replies = False
    flags.premium_subscriptions = False
    flags.guild_reminder_notifications = False
    if flags.value == before:
        return
    try:
        await guild.edit(system_channel_flags=flags, reason='입퇴장 로그 사용 · 참가 알림 4종 끄기')
    except (discord.DiscordException, asyncio.TimeoutError) as exc:
        LOG.warning('참가 알림 설정 실패 | 서버명=%r 서버ID=%s 서버 관리 권한 확인 | %s',
                    guild.name, guild.id, exc)


class MemberLogs:
    def __init__(self, bot, database):
        self.bot, self.database = bot, database
        self.snapshots = {}
        self.locks = {}
        self.setup_locks = {}
        ensure_settings(database)

    def settings(self, guild_id):
        with closing(self.database()) as db:
            row = db.execute('SELECT join_channel,leave_channel FROM member_log_settings WHERE guild_id=?', (guild_id,)).fetchone()
        return row or (None, None)

    async def create_channels(self, guild, *, fresh=False, previous_logs=()):
        async with self.setup_locks.setdefault(guild.id, asyncio.Lock()):
            if not guild.me.guild_permissions.manage_channels:
                raise ValueError('봇의 채널 관리 권한이 필요합니다.')
            categories = [] if fresh else [c for c in guild.categories if c.name in (LOG_CATEGORY, '입퇴장로그')]
            if len(categories) > 1:
                raise ValueError('입퇴장로그 카테고리가 여러 개 있습니다. 하나만 남기거나 이름을 구분해 주세요.')
            old_category = next((c for c in previous_logs if c.type.value == 4), None)
            perms = {'overwrites': old_category.overwrites} if old_category else {}
            category = categories[0] if categories else await guild.create_category(LOG_CATEGORY, **perms, reason='입퇴장 로그 자동 설정')
            if category.name != LOG_CATEGORY:
                await category.edit(name=LOG_CATEGORY, reason='입퇴장 로그 이름 변경')
            await category.edit(position=0, reason='입퇴장 로그 카테고리 맨 위 배치')
            saved = self.settings(guild.id)
            channels = []
            for index, name in enumerate(LOG_CHANNELS):
                matches = [c for c in category.text_channels if c.name == name]
                if len(matches) > 1:
                    raise ValueError(f'{name} 채널이 여러 개 있습니다. 중복 채널 이름을 구분해 주세요.')
                channel = matches[0] if matches else None
                previous = guild.get_channel(saved[index]) if saved[index] else None
                if not fresh and channel is None and isinstance(previous, discord.TextChannel) and previous.name == name:
                    channel = previous
                    await channel.edit(category=category, reason='입퇴장 로그 카테고리 정리')
                if channel is None:
                    old = next((c for c in previous_logs if c.type.value == 0 and c.id == saved[index]), None)
                    if old is None:
                        old = next((c for c in previous_logs if c.type.value == 0 and c.name == name), None)
                    base = old.overwrites if old else category.overwrites
                    channel = await guild.create_text_channel(
                        name, category=category, overwrites=log_overwrites(guild, base),
                        reason='입퇴장 로그 자동 설정')
                else:
                    await lock_log(guild, channel)
                channels.append(channel)
            await channels[0].edit(position=0, reason='입장 로그 위쪽 배치')
            await channels[1].edit(position=1, reason='퇴장 로그 아래쪽 배치')
            with closing(self.database()) as db, db:
                db.execute('INSERT INTO member_log_settings VALUES (?,?,?) ON CONFLICT(guild_id) DO UPDATE SET join_channel=excluded.join_channel,leave_channel=excluded.leave_channel', (guild.id, channels[0].id, channels[1].id))
            await disable_system_notices(guild)
            await self.seed(guild)
            return channels

    async def read_invites(self, guild):
        try:
            invites = await guild.invites()
            return {i.code: (i.uses or 0, i.inviter.id if i.inviter else None) for i in invites}
        except discord.HTTPException:
            return None

    async def seed(self, guild):
        if not self.settings(guild.id)[0]:
            return
        async with self.locks.setdefault(guild.id, asyncio.Lock()):
            self.snapshots[guild.id] = await self.read_invites(guild)

    async def ready(self):
        for guild in self.bot.guilds:
            async with self.setup_locks.setdefault(guild.id, asyncio.Lock()):
                registered = self.settings(guild.id)
                if any(registered):
                    await disable_system_notices(guild)
                for cid in dict.fromkeys(registered):
                    if not cid:
                        continue
                    try:
                        channel = guild.get_channel(cid) or await guild.fetch_channel(cid)
                        if isinstance(channel, discord.TextChannel):
                            await lock_log(guild, channel)
                    except (discord.DiscordException, asyncio.TimeoutError) as exc:
                        LOG.warning('입퇴장 로그 권한 적용 실패 | 서버명=%r 서버ID=%s 채널ID=%s 원인=%s',
                                    guild.name, guild.id, cid, exc)
            await self.seed(guild)

    async def invite_created(self, invite):
        if invite.guild is None:
            return
        async with self.locks.setdefault(invite.guild.id, asyncio.Lock()):
            previous = self.snapshots.get(invite.guild.id)
            if previous is not None:
                previous[invite.code] = (invite.uses or 0, invite.inviter.id if invite.inviter else None)

    async def invite_deleted(self, invite):
        if invite.guild is None:
            return
        async with self.locks.setdefault(invite.guild.id, asyncio.Lock()):
            previous = self.snapshots.get(invite.guild.id)
            if previous is not None:
                previous.pop(invite.code, None)

    async def inviter(self, guild):
        async with self.locks.setdefault(guild.id, asyncio.Lock()):
            previous = self.snapshots.get(guild.id)
            current = await self.read_invites(guild)
            self.snapshots[guild.id] = current
            if previous is None or current is None:
                return None
            changes = [(uses - previous[code][0], uid) for code, (uses, uid) in current.items() if code in previous and uses > previous[code][0]]
            if len(changes) == 1 and changes[0][0] == 1 and changes[0][1]:
                inviter_id = changes[0][1]
                with closing(self.database()) as db, db:
                    db.execute('INSERT INTO member_invite_counts VALUES (?,?,1) ON CONFLICT(guild_id,inviter_id) DO UPDATE SET total=total+1', (guild.id, inviter_id))
                    total = db.execute('SELECT total FROM member_invite_counts WHERE guild_id=? AND inviter_id=?', (guild.id, inviter_id)).fetchone()[0]
                return f'<@{inviter_id}> ({total}번째 초대)'
        return None

    async def send(self, member, joined):
        now = discord.utils.utcnow()
        member_count = member.guild.member_count
        channel_id = self.settings(member.guild.id)[0 if joined else 1]
        if not channel_id:
            return
        inviter = await self.inviter(member.guild) if joined else None
        channel = member.guild.get_channel(channel_id)
        context = "서버명=%r 서버ID=%s 구분=%s 채널ID=%s"
        fields = (member.guild.name, member.guild.id, '입장' if joined else '퇴장', channel_id)
        if not isinstance(channel, discord.TextChannel):
            reason = '서버 채널 캐시에 없음' if channel is None else f'텍스트 채널 아님 ({type(channel).__name__})'
            LOG.warning('입퇴장 로그 채널 조회 실패 | ' + context + ' 원인=%s', *fields, reason)
            return
        banner = None
        try:
            user = await self.bot.fetch_user(member.id)
            banner = user.banner
        except discord.HTTPException:
            pass
        try:
            await channel.send(embed=make_embed(member, joined, now, inviter, banner, member_count), allowed_mentions=discord.AllowedMentions.none())
        except discord.HTTPException as exc:
            LOG.warning('입퇴장 로그 전송 실패 | ' + context + ' 원인=%s: %s', *fields,
                        type(exc).__name__, ' '.join(str(exc).splitlines()))

    async def joined(self, member):
        await self.send(member, True)

    async def left(self, member):
        await self.send(member, False)


def install(bot, database, panel_feature):
    feature = MemberLogs(bot, database)
    bot.member_log_service = feature

    @bot.tree.command(name='입퇴장로그생성', description='·')
    @app_commands.guild_only()
    async def create_logs(interaction: discord.Interaction):
        if not panel_feature.allowed(interaction, 'owner'):
            await interaction.response.send_message('봇 소유자 또는 서버 소유자만 사용할 수 있습니다.', ephemeral=True)
            return
        await interaction.response.defer(ephemeral=True)
        try:
            channels = await feature.create_channels(interaction.guild)
        except ValueError as exc:
            await interaction.followup.send(str(exc), ephemeral=True)
            return
        except discord.HTTPException:
            LOG.exception('입퇴장 로그 채널 생성 실패 | 서버명=%r 서버ID=%s', interaction.guild.name, interaction.guild.id)
            await interaction.followup.send('채널 설정을 완료하지 못했습니다. 봇의 채널 관리 권한을 확인하고 다시 실행해 주세요. 이미 생성된 채널은 재사용합니다.', ephemeral=True)
            return
        await interaction.followup.send(f'입퇴장 로그 설정을 완료했습니다.\n입장: {channels[0].mention}\n퇴장: {channels[1].mention}', ephemeral=True, allowed_mentions=discord.AllowedMentions.none())

    for event, handler in (('on_ready', feature.ready), ('on_guild_join', feature.seed), ('on_member_join', feature.joined), ('on_member_remove', feature.left), ('on_invite_create', feature.invite_created), ('on_invite_delete', feature.invite_deleted)):
        original = getattr(bot, event, None)
        async def wrapped(*args, previous=original, callback=handler):
            async def log_event():
                try:
                    await callback(*args)
                except Exception:
                    obj = args[0] if args else None
                    guild = getattr(obj, 'guild', obj)
                    LOG.exception('입퇴장 로그 처리 실패 | 서버명=%r 서버ID=%s 작업=%s',
                                  getattr(guild, 'name', '확인 불가'), getattr(guild, 'id', '-'), callback.__name__)
            if previous:
                await asyncio.gather(previous(*args), log_event())
            else:
                await log_event()
        setattr(bot, event, wrapped)
    return feature

