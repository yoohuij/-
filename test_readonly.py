import asyncio
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock

import discord
import member_logs as ml


async def check():
    base = Mock(spec=discord.Role, id=1)
    me = Mock(spec=discord.Member, id=2, bot=True)
    role = Mock(spec=discord.Role, id=3)
    person = Mock(spec=discord.Member, id=4, bot=False)
    guild = NS(id=1, name='test', default_role=base, me=me)
    rules = {role: discord.PermissionOverwrite(send_messages=True, attach_files=False),
             person: discord.PermissionOverwrite(send_messages_in_threads=True, view_channel=False)}
    desired = ml.log_overwrites(guild, rules)
    assert desired[base].view_channel and desired[base].read_message_history
    assert desired[me].send_messages and desired[me].embed_links and desired[me].view_channel
    assert all(getattr(desired[base], flag) is False for flag in ml.WRITE_FLAGS)
    assert desired[role].send_messages is None and desired[role].attach_files is False
    assert desired[person].send_messages_in_threads is None and desired[person].view_channel is False
    assert rules[role].send_messages is True
    assert ml.log_overwrites(guild, desired) == desired
    private = ml.log_overwrites(guild, {base: discord.PermissionOverwrite(view_channel=False)})
    assert private[base].view_channel is False
    channels = {i: Mock(spec=discord.TextChannel, overwrites=rules, edit=AsyncMock()) for i in (5,6,7)}
    guild.get_channel = channels.get
    service = object.__new__(ml.MemberLogs)
    service.bot = NS(guilds=[guild])
    service.settings = lambda _: (5,6)
    service.setup_locks = {}
    service.seed = AsyncMock()
    await service.ready()
    for i in (5,6):
        channels[i].edit.assert_awaited_once()
        assert channels[i].edit.await_args.kwargs['overwrites'] == desired
        channels[i].overwrites = desired
    await service.ready()
    for i in (5,6):
        channels[i].edit.assert_awaited_once()
    channels[7].edit.assert_not_awaited()
    print('PASS', ml.__file__)


if __name__ == '__main__':
    asyncio.run(check())
