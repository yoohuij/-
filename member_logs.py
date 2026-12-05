import asyncio
import logging
from contextlib import closing

import discord


LOG = logging.getLogger(__name__)


def ensure_settings(database):
    with closing(database()) as db, db:
        db.execute('CREATE TABLE IF NOT EXISTS member_log_settings (guild_id INTEGER PRIMARY KEY, join_channel INTEGER, leave_channel INTEGER)')


def make_embed(member, joined, now, inviter=None, banner=None):
    event_time = (member.joined_at or now) if joined else now
    label = '입장시각' if joined else '퇴장시각'
    name = discord.utils.escape_markdown(member.display_name)
    description = f'{member.mention}\n{name} ({member.id})\n\n{label} : {discord.utils.format_dt(event_time, "F")}\n\n계정생성시각 : {discord.utils.format_dt(member.created_at, "F")} ({discord.utils.format_dt(member.created_at, "R")})'
    if joined:
        description += f'\n\n초대유저 : {inviter or "확인 불가"}'
    embed = discord.Embed(description=description, colour=discord.Colour.blue() if joined else discord.Colour.red(), timestamp=now)
    embed.set_thumbnail(url=str(member.display_avatar.url))
    if banner:
        embed.set_image(url=str(banner.url))
    embed.set_footer(text='로그 전송 시각')
    return embed


class MemberLogs:
    def __init__(self, bot, database):
        self.bot, self.database = bot, database
        self.snapshots = {}
        self.locks = {}
        ensure_settings(database)

    def settings(self, guild_id):
        with closing(self.database()) as db:
            row = db.execute('SELECT join_channel,leave_channel FROM member_log_settings WHERE guild_id=?', (guild_id,)).fetchone()
        return row or (None, None)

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
                return f'<@{changes[0][1]}>'
        return None

    async def send(self, member, joined):
        now = discord.utils.utcnow()
        channel_id = self.settings(member.guild.id)[0 if joined else 1]
        if not channel_id:
            return
        inviter = await self.inviter(member.guild) if joined else None
        channel = member.guild.get_channel(channel_id)
        if not isinstance(channel, discord.TextChannel):
            LOG.warning('입퇴장 로그 채널을 찾을 수 없음: %s', channel_id)
            return
        banner = None
        try:
            user = await self.bot.fetch_user(member.id)
            banner = user.banner
        except discord.HTTPException:
            pass
        await channel.send(embed=make_embed(member, joined, now, inviter, banner), allowed_mentions=discord.AllowedMentions.none())

    async def joined(self, member):
        await self.send(member, True)

    async def left(self, member):
        await self.send(member, False)


def install(bot, database):
    feature = MemberLogs(bot, database)
    for event, handler in (('on_ready', feature.ready), ('on_guild_join', feature.seed), ('on_member_join', feature.joined), ('on_member_remove', feature.left), ('on_invite_create', feature.invite_created), ('on_invite_delete', feature.invite_deleted)):
        original = getattr(bot, event, None)
        async def wrapped(*args, previous=original, callback=handler):
            async def log_event():
                try:
                    await callback(*args)
                except Exception:
                    LOG.exception('입퇴장 로그 처리 실패')
            if previous:
                await asyncio.gather(previous(*args), log_event())
            else:
                await log_event()
        setattr(bot, event, wrapped)
    return feature
