from personal_voice_store import Preferences, expiry, KST
from datetime import datetime
from contextlib import closing
import tempfile,sqlite3

def stamp(y,m,d):
    return int(datetime(y,m,d,13,5,tzinfo=KST).timestamp())

def test_expiry():
    assert expiry(stamp(2024,1,31))==stamp(2024,2,29)
    assert expiry(stamp(2026,1,31))==stamp(2026,2,28)
    assert expiry(stamp(2026,12,31))==stamp(2027,1,31)
    with tempfile.TemporaryDirectory(dir='.') as tmp:
        def connect():
            return sqlite3.connect(tmp+'/test.db')
        store=Preferences(connect)
        t=stamp(2026,1,31)
        end=expiry(t)
        for i in range(200):
            store.save(1,i,'방',3,t)
        store.save(2,1,'다른 서버',4,t+86400)
        store.save(1,2,'갱신',2,end-1)
        assert store.prune(end,[])==0
        assert store.prune(end+1,[(1,3)])==198
        assert store.load(1,1,end+1) is None
        assert store.load(2,1,end+1)==('다른 서버',4)
        assert store.load(1,2,end+1)==('갱신',2)
        assert store.load(1,3,end+1)==('방',3)
        assert store.prune(end+2,[])==0
        with closing(connect()) as db:
            assert db.execute('select count(*) from personal_voice_preferences').fetchone()==(3,)
    print('retention PASS')
if __name__=='__main__':
    test_expiry()
