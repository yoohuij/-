import asyncio, sqlite3, tempfile
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock
from contextlib import closing
import discord
import server_setup as s


async def check():
    with tempfile.TemporaryDirectory() as tmp:
        def database():
            return sqlite3.connect(tmp+'/test.db')
        with closing(database()) as db, db:
            db.executescript("""
            CREATE TABLE meeting_settings(guild_id INTEGER PRIMARY KEY,meeting_channel_id INTEGER,log_channel_id INTEGER);
            INSERT INTO meeting_settings VALUES(2,111,222);
            CREATE TABLE meeting_chat(guild_id INTEGER PRIMARY KEY,channel_id INTEGER NOT NULL);
            CREATE TABLE meeting_chat_rotation(guild_id INTEGER PRIMARY KEY,phase TEXT);
            """)
        def channel(uid,name,kind,parent):
            return NS(id=uid,name=name,type=discord.ChannelType(kind),category_id=parent,
                      position=0,overwrites={},edit=AsyncMock(),delete=AsyncMock())
        other=channel(90,'채팅',0,91)
        live=[other]
        async def create(name,**kwargs):
            parent=kwargs.get('category')
            c=channel(10+len(live),name,0 if parent else 4,parent.id if parent else None)
            live.append(c)
            return c
        error=discord.HTTPException(NS(status=400,reason='Bad Request'),dict(code=50024,message='stage'))
        guild=NS(id=2,default_role=Mock(),fetch_roles=AsyncMock(return_value=[]),
                 fetch_channels=AsyncMock(return_value=live),create_category=create,
                 create_text_channel=create,create_stage_channel=AsyncMock(side_effect=error),
                 create_voice_channel=AsyncMock())
        bot=discord.Client(intents=discord.Intents.none())
        bot.tree=discord.app_commands.CommandTree(bot)
        feature=NS(database=database,bot=bot)
        s.register(feature)
        assert bot.tree.get_command('회의세팅') and bot.tree.get_command('세팅')
        def row(uid,name,kind,parent):
            return dict(id=uid,name=name,type=kind,category=parent,position=0,overwrites=[])
        data=dict(roles=[],channels=[row(3,'🚪회의',4,None),row(4,'무대',13,3),
            row(5,'채팅',0,3),row(6,'일반',4,None),row(7,'채팅',0,6)],
            settings={'meeting_settings':[dict(meeting_channel_id=4,log_channel_id=7)],
                      'meeting_chat':[dict(channel_id=5)]})
        for _ in range(2):
            result=await s.restore_meeting(feature,guild,1,data)
            assert '50024' in result and len(live)==3 and live[2].category_id==live[1].id, result
            assert not other.edit.called and not other.delete.called
            with closing(database()) as db:
                assert db.execute('SELECT * FROM meeting_settings').fetchone()==(2,111,222)
                assert db.execute('SELECT * FROM meeting_chat').fetchone()==(2,live[2].id)
        roles = []
        async def create_role(**opts):
            role = Mock()
            role.name = opts['name']
            role.id = 88
            role.is_default.return_value = False
            roles.append(role)
            return role
        guild.create_role = AsyncMock(side_effect=create_role)
        guild.fetch_roles.return_value = roles
        template = dict(id=30,name='회의팀',managed=False,permissions=1024,colour=123,hoist=True,mentionable=False)
        data['roles'] = [template, dict(template,id=31,name='기타')]
        for index in (0,2):
            data['channels'][index]['overwrites'] = [[30,True,1024,0]]
        for c in live[1:]:
            c.edit.return_value = c
        for _ in range(2):
            await s.restore_meeting(feature,guild,1,data)
        guild.create_role.assert_awaited_once()
        assert guild.create_role.call_args.kwargs['permissions'].value == 1024
        assert roles[0] in live[2].edit.call_args.kwargs['overwrites']
        roles[0].edit.assert_not_called()
        roles.append(roles[0])
        result = await s.restore_meeting(feature,guild,1,data)
        assert '권한 대상 연결 불가' in result
        guild.create_role.assert_awaited_once()
        data['channels'].append(row(8,'회의2',4,None))
        try:
            await s.restore_meeting(feature,guild,1,data)
        except ValueError:
            pass
        else:
            raise AssertionError()
        print('PASS',s.__file__)

if __name__=='__main__':
    asyncio.run(check())
