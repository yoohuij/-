import asyncio,sqlite3,tempfile,sys
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock,Mock
import discord
import antiraid,server_setup as s,settings_panel
from pathlib import Path

class R:
    def __init__(self,id,name,pos):
        self.id,self.name,self.position=id,name,pos
        self.managed=False
        self.permissions=discord.Permissions(0)
        self.colour=discord.Colour(0)
        self.hoist=self.mentionable=False
        self.edit=AsyncMock(return_value=self)
        self.delete=AsyncMock()
    def is_default(self): return self.name=='@everyone'
    def __lt__(self,other):return self.position<other.position
    def __ge__(self,other):return self.position>=other.position

def channel(id,name,t,parent=None):
    c=NS(id=id,name=name,type=discord.ChannelType(t),category_id=parent,position=0,overwrites={},delete=AsyncMock())
    c.edit=AsyncMock(return_value=c)
    return c

async def check_setup():
    with tempfile.TemporaryDirectory(dir='.') as temp:
        def db():return sqlite3.connect(Path(temp)/'test.db')
        bot=discord.Client(intents=discord.Intents.none())
        bot.tree=discord.app_commands.CommandTree(bot)
        f=antiraid.install(bot,db,lambda i:True)
        assert bot.tree.get_command('세팅') and not bot.tree.get_command('서버이전') and not bot.tree.get_command('복구')
        with db() as conn:
            conn.executescript('CREATE TABLE meeting_chat(guild_id INTEGER PRIMARY KEY,channel_id INTEGER); CREATE TABLE warning_settings(guild_id INTEGER PRIMARY KEY,role_id INTEGER); INSERT INTO meeting_chat VALUES(1,4); INSERT INTO warning_settings VALUES(1,2);')
        conn.close()
        roles=[R(10,'@everyone',0),R(20,'경고',1)]
        cat=channel(30,'회의',4)
        ch=channel(40,'대화',0,30)
        channels=[cat,ch]
        member=NS(id=55,roles=[],bot=False,add_roles=AsyncMock())
        async def members(limit):
            yield member
            yield NS(id=67,roles=[],bot=False)
            yield NS(id=68,roles=[],bot=True)
        guild=NS(id=10,me=NS(top_role=R(99,'bot',9)),fetch_members=members,fetch_roles=AsyncMock(return_value=roles),
            fetch_channels=AsyncMock(return_value=channels),create_category=AsyncMock(return_value=cat),
            create_text_channel=AsyncMock(return_value=ch),create_voice_channel=None,create_stage_channel=None,
            create_role=AsyncMock(return_value=roles[1]))
        data=dict(roles=[dict(id=r.id//10,name=r.name,permissions=0,position=r.position,colour=0,mentionable=False,hoist=False,managed=False) for r in roles],
            channels=[dict(id=3,name='회의',type=4,category=None,position=0,overwrites=[]),dict(id=4,name='대화',type=0,category=3,position=0,overwrites=[])],
            members={'55':[2],'56':[],'68':[]},bot_ids=[68],settings=s.backup_settings.snapshot(db,1))
        data['panel_names']=s.panel_names(data)
        def plan(rs,cs):return s.Plan(guild,1,data,rs,cs)
        for rs,cs in [(roles,channels),(roles[:1],[])]:
            p=plan(rs,cs)
            assert not p.delete
            result=await p.apply(f)
            assert result[2:]==([56],[67]),result
            with db() as conn:
                assert conn.execute('SELECT role_id FROM warning_settings WHERE guild_id=10').fetchone()==(20,)
                assert conn.execute('SELECT channel_id FROM meeting_chat WHERE guild_id=10').fetchone()==(40,)
                assert conn.execute('SELECT channel_id FROM meeting_chat WHERE guild_id=1').fetchone()==(4,)
            conn.close()
        assert member.add_roles.await_count==2
        assert guild.create_category.await_count==guild.create_text_channel.await_count==guild.create_role.await_count==1
        assert ch.edit.await_count==cat.edit.await_count==roles[1].edit.await_count==0
        x=channel(41,'삭제',0)
        y=channel(42,'포럼',15)
        z=R(31,'상위',10)
        p=plan(roles+[z],channels+[x,y])
        assert p.delete==[x]
        guild.fetch_channels.return_value=channels+[x,y]
        await p.apply(f)
        assert x.delete.await_count==1 and not y.delete.called and not z.delete.called
        assert plan(roles,[cat,channel(70,'대화',0)]).channels[4].id==70
        from copy import deepcopy
        extra=R(22,'경고',2)
        twin=channel(80,'대화',0,30)
        p=plan(roles+[extra],channels+[twin])
        assert p.duplicates=={'경고'} and p.channel_skips and not p.delete and not p.create
        assert roles[1] in p.protected and extra in p.protected and twin in p.protected and ch in p.protected
        count=member.add_roles.await_count
        assert (await p.apply(f))[2:]==([56],[67])
        assert member.add_roles.await_count==count and not extra.edit.called and not twin.edit.called
        p=plan(roles+[extra],channels)
        assert p.maps()['channels']['4']==40 and '2' not in p.maps()['roles']
        await p.apply(f)
        p=plan(roles,channels+[twin])
        await p.apply(f)
        assert member.add_roles.await_count==count+1
        old=deepcopy(data)
        old['roles'].append(dict(old['roles'][1],id=6))
        old['channels'].append(dict(old['channels'][1],id=7))
        p=s.Plan(guild,1,old,roles,channels)
        assert not p.create and not p.delete and p.skip_ids=={2,6} and {4,7}<=p.held
        await p.apply(f)
        p=plan(roles,channels+[channel(88,'회의',4)])
        assert not p.delete and not p.create and {3,4}<=p.held
        await p.apply(f)
        p=plan(roles,channels+[channel(98,'별도',4),channel(99,'대화',0,98)])
        assert p.channels[4].id==40 and not p.channel_skips
        restricted=deepcopy(data)
        restricted['channels'][1]['overwrites']=[[2,True,0,1024]]
        p=s.Plan(guild,1,restricted,roles+[extra],channels)
        assert 4 in p.held
        await p.apply(f)
        assert not ch.edit.called and not roles[1].delete.called
        assert len(s.report('',[],list(range(41)),[11]))==3
        assert '<@123>' in s.report('',[],[123],[])[0].description
        assert len(s.report('',[],[],[]))==1
        print('PASS',s.__file__)
if __name__ == '__main__':
    asyncio.run(check_setup())
