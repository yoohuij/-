import asyncio,tempfile,sqlite3
from types import SimpleNamespace as N
from unittest.mock import AsyncMock, Mock
import member_logs as ml,server_setup as ss
async def check():
    data={'channels':[dict(id=i,name=n,category=1 if i>1 else None) for i,n in enumerate([ml.LOG_CATEGORY,*ml.LOG_CHANNELS,'기타','새입장로그-보관','퇴장로그','입퇴장로그','입퇴장안내'],1)],'settings':{'member_log_settings':[{}],'__database__':{'tables':{'member_log_settings':{}}}},'panel_names':{'channels':{}}}
    ml.exclude_logs(data)
    assert [c['name'] for c in data['channels']]==['기타','입퇴장안내']
    assert all(c['category'] is None for c in data['channels'])
    assert 'member_log_settings' not in str(data)
    with tempfile.TemporaryDirectory(dir='.') as d:
        db=lambda:sqlite3.connect(d+'/test.db')
        service=ml.MemberLogs(None,db)
        def chan(i,t,n,parent=None):
            return N(id=i,type=N(value=t),name=n,category_id=parent,edit=AsyncMock(),overwrites={},text_channels=[],permissions_for=lambda _:N(view_channel=True,send_messages=True,embed_links=True))
        old=[chan(1,4,'입퇴장로그'),chan(2,0,ml.LOG_CHANNELS[0],1),chan(3,0,ml.LOG_CHANNELS[1],1),chan(4,0,'일반',1)]
        new=[chan(5,4,ml.LOG_CATEGORY),chan(6,0,ml.LOG_CHANNELS[0]),chan(7,0,ml.LOG_CHANNELS[1])]
        g=N(id=111,default_role=Mock(id=111),me=Mock(id=9,top_role=N(id=8),guild_permissions=N(manage_channels=True,manage_roles=True)),fetch_roles=AsyncMock(return_value=[]),fetch_channels=AsyncMock(return_value=old),create_category=AsyncMock(return_value=new[0]),create_text_channel=AsyncMock(side_effect=new[1:]),invites=AsyncMock(return_value=[]))
        data.update(roles=[dict(id=111,managed=False)],members={'9':[]},channels=[])
        p=await ss.plan_for(None,g,111,data)
        assert [c.id for c in p.delete]==[2,3,1]
        assert old[-1] in p.protected
        await service.create_channels(g,fresh=True,previous_logs=p.old_logs)
        assert service.settings(111)==(6,7)
        assert g.create_category.call_args.args[0]==ml.LOG_CATEGORY
        assert [x.args[0] for x in g.create_text_channel.call_args_list]==list(ml.LOG_CHANNELS)
        print('PASS',ml.__file__)
if __name__ == '__main__':
    asyncio.run(check())
