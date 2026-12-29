import asyncio
import sqlite3
import tempfile
from types import SimpleNamespace as NS
from unittest.mock import Mock, AsyncMock
import discord
import personal_voice as pv
import settings_panel
import backup_settings
from contextlib import closing


async def check():
    with tempfile.TemporaryDirectory() as tmp:
        def db():
            return sqlite3.connect(tmp+'/rooms.db')
        bot=discord.Client(intents=discord.Intents.none())
        service=pv.VoiceRooms(bot,db)
        service.register()
        assert all(v.is_persistent() for v in service.views.values())
        store=settings_panel.Store(db)
        base=store.read(1)
        store.commit(1,base,dict(base,pv_on=True,pv_lobby=2,pv_cat=3,pv_cap=4))
        assert service.config(1)==(2,3,4)
        assert backup_settings.snapshot(db,1)['personal_voice_settings'][0]['lobby']==2
        g=Mock(id=1,unavailable=False)
        bot.get_guild=lambda gid:g
        lobby=Mock(id=2)
        cat=Mock(spec=discord.CategoryChannel,id=3)
        cat.overwrites={}
        cat.permissions_for.return_value=discord.Permissions.all()
        room=Mock(id=4,guild=g,category=cat,user_limit=4)
        room.name='테스트님의 방'
        room.send=AsyncMock(return_value=NS(id=500))
        room.delete=AsyncMock()
        room.get_partial_message.return_value.edit=AsyncMock()
        async def edit(**kw):
            for k,v in kw.items():
                setattr(room,k,v)
            return room
        room.edit=AsyncMock(side_effect=edit)
        g.create_voice_channel=AsyncMock(return_value=room)
        g.get_channel={2:lobby,3:cat,4:room}.get
        m=Mock(id=10,guild=g,display_name='테스트',bot=False)
        m.voice=NS(channel=lobby)
        friend=Mock(id=11,guild=g,bot=False)
        friend.guild_permissions=discord.Permissions.none()
        friend.voice=NS(channel=room)
        friend.move_to=AsyncMock()
        g.get_member={10:m,11:friend}.get
        async def move(c,**kw):
            m.voice.channel=c
            room.members=[m]
        m.move_to=AsyncMock(side_effect=move)
        ui=settings_panel.Panel(NS(allowed=lambda *args:True,store=store),NS(user=m,guild=NS(id=1,get_channel=lambda uid:discord.Object(id=uid))))
        ui.category='개인 음성방'
        ui.build()
        assert ui.to_components()
        worker=asyncio.create_task(service.worker())
        try:
            for _ in range(2):
                await service.event(m,NS(channel=None),m.voice)
            await asyncio.wait_for(service.queue.join(),3)
            g.create_voice_channel.assert_awaited_once()
            room.send.assert_awaited_once()
            i=NS(channel_id=4,guild_id=1,channel=room,user=m)
            i.message=NS(id=500)
            i.response=NS(send_modal=AsyncMock())
            for button in service.views['방 설정'].children[1:]:
                await button.callback(i)
                assert isinstance(i.response.send_modal.await_args.args[0],pv.Entry)
            assert i.response.send_modal.await_count==2
            assert service.authorized(i,500) and not service.authorized(i,501)
            for action,val in [('분류','방 설정'),('이름 변경','작업방'),('인원 제한','9'),('잠금',None),
                               ('숨기기',None),('입장 허용',11)]:
                await service.change(room,action,val)
            assert room.overwrites[g.default_role].connect is False
            assert room.overwrites[friend].connect and room.overwrites[friend].view_channel
            assert service.prefs.load(1,10,0)==('작업방',9)
            await service.change(room,'입장 차단',11)
            friend.move_to.assert_awaited_once()
            for action in ['잠금 해제','숨김 해제']:
                await service.change(room,action,None)
            assert room.overwrites[g.default_role].connect is None
            reboot=pv.VoiceRooms(bot,db)
            reboot.register()
            assert reboot.authorized(i,500)
            room.members=[friend]
            await reboot.reconcile(room)
            assert reboot.rooms[4]['owner']==11 and not reboot.authorized(i,500)
            room.send.assert_awaited_once()
            with closing(db()) as conn, conn:
                tables=backup_settings.save_archive(conn,1)['tables']
                assert not {'personal_voice_preferences','personal_voice_rooms'} & tables.keys()
            room.members=[]
            await reboot.reconcile(room)
            room.delete.assert_awaited_once()
            assert not reboot.rooms
        finally:
            worker.cancel()
            await asyncio.gather(worker,return_exceptions=True)
        print('personal voice PASS')

if __name__=='__main__':
    asyncio.run(check())
