import asyncio, discord, tempfile, sqlite3
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock
import antiraid,server_setup

async def check():
    with tempfile.TemporaryDirectory(dir='.') as tmp:
        client=discord.Client(intents=discord.Intents.none())
        bot=NS()
        state=NS(http=NS(get_all_guild_channels=AsyncMock(return_value=[
            dict(type=20,id='1569595111447470201',parent_id='18',name='unknown'),
            dict(type=4,id='18',name='category',position=0,permission_overwrites=[]),
            dict(type=0,id='19',name='chat',position=1,permission_overwrites=[])
        ])))
        async def members(limit):
            yield NS(id=13,bot=False,roles=[])
        guild=NS(id=1,name='sample',fetch_channels=AsyncMock(side_effect=discord.InvalidData('Unknown channel type 20')),
                 _state=state,fetch_roles=AsyncMock(return_value=[]),fetch_members=members)
        feature=antiraid.AntiRaid(bot,lambda:sqlite3.connect(tmp+'/db'),lambda i:True)
        result=await feature.save_backup(guild)
        _,data,_=feature.backup(1)
        assert data['unsupported']==[1569595111447470201]
        assert [x['name'] for x in data['channels']]==['category','chat']
        assert '미지원 1개' in result
        message=NS(edit=AsyncMock())
        i=NS(guild=guild,user=NS(id=10),followup=NS(send=AsyncMock(return_value=message)))
        async def work(progress):
            await progress('step')
            return result
        await feature.run_operation(i,'저장',work)
        opts=i.followup.send.call_args.kwargs
        assert opts['ephemeral'] and opts['view'].children[0].label=='중단'
        assert message.edit.call_args.kwargs['view'] is None and result in message.edit.call_args.kwargs['content']
        async def waiting(progress):
            await asyncio.sleep(20)
        task=asyncio.create_task(feature.run_operation(i,'저장',waiting))
        await asyncio.sleep(0)
        view=i.followup.send.call_args.kwargs['view']
        click=NS(response=NS(defer=AsyncMock()),guild_id=1,user=i.user,followup=NS(send=AsyncMock()))
        await view.children[0].callback(click)
        await task
        assert '중단했습니다' in message.edit.call_args.kwargs['content']
        assert not feature.lock(1).locked()
        print('PASS',result)
if __name__=='__main__':
    asyncio.run(check())
