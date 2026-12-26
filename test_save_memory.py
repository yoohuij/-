import asyncio, sqlite3, tempfile, tracemalloc, json, zlib
from types import SimpleNamespace as NS
from contextlib import closing
from unittest.mock import AsyncMock
import antiraid, backup_settings

async def check():
    with tempfile.TemporaryDirectory(dir='.') as tmp:
        def database():
            return sqlite3.connect(tmp+'/db')
        async def members(limit):
            for i in range(3000):
                yield NS(id=i,bot=i==1,roles=[],extra=bytearray(2048))
        guild=NS(id=1,name='sample',fetch_channels=AsyncMock(return_value=[]),
                 fetch_roles=AsyncMock(return_value=[]),fetch_members=members)
        feature=antiraid.AntiRaid(NS(),database,lambda i:True)
        with closing(database()) as db, db:
            db.execute('CREATE TABLE events(guild_id INTEGER,n INTEGER,note TEXT)')
            db.executemany('INSERT INTO events VALUES (1,?,?)',((i,'기록'*50) for i in range(25000)))
            db.execute("INSERT INTO events VALUES (2,0,'ignore')")
        tracemalloc.start()
        await feature.save_backup(guild)
        print(antiraid.__file__,tracemalloc.get_traced_memory()[1]/1048576)
        tracemalloc.stop()
        saved,data,_=feature.backup(1)
        assert data['bot_ids']==[1] and len(data['members'])==3000
        archive=data['settings']['__database__']
        if 'format' not in archive:
            assert len(archive['tables']['events']['rows'])==25000
            return
        backup_settings.apply(database,2,data['settings'],{},moving=True)
        with closing(database()) as db, db:
            def rows(target):
                for payload, in db.execute('SELECT payload FROM raid_archive_chunks WHERE target=? ORDER BY seq',(target,)):
                    for line in zlib.decompress(payload).splitlines():
                        table,row=json.loads(line)
                        if table=='events':
                            yield row
            for target in (0,2):
                count=0
                for row in rows(target):
                    assert row==[1,count,'기록'*50]
                    count+=1
                assert count==25000
            db.execute("CREATE TRIGGER fail BEFORE INSERT ON raid_backups BEGIN SELECT RAISE(ABORT,'forced'); END")
        try:
            await feature.save_backup(guild)
        except sqlite3.IntegrityError as exc:
            assert str(exc)=='forced'
        else:
            raise AssertionError()
        assert feature.backup(1)[0]==saved
        backup_settings.apply(database,2,data['settings'],{},moving=True)
        print('rollback and transfer OK')

if __name__=='__main__':
    asyncio.run(check())
