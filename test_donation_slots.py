import asyncio
import sqlite3
import tempfile
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock
import donations
import settings_panel as sp


class Role:
    managed = False
    def __init__(self, rid):
        self.id = rid
    def is_default(self):
        return False
    def __ge__(self, other):
        return False


async def check():
    with tempfile.TemporaryDirectory(dir='.') as folder:
        def db():
            return sqlite3.connect(folder+'/test.db')
        users = [NS(id=n, roles=[], bot=False, add_roles=AsyncMock(), remove_roles=AsyncMock()) for n in (1,2,3)]
        async def members(limit):
            for m in users:
                yield m
        roles = {n:Role(n) for n in (11,22,33)}
        def get_role(rid):
            assert rid is not None
            return roles.get(rid)
        guild = NS(id=7, get_role=get_role, fetch_members=members,
                   me=NS(top_role=99, guild_permissions=NS(manage_roles=True)))
        feature = donations.DonationFeature(NS(get_guild=lambda _:guild), db)
        feature.store.totals = lambda: [(1,300),(2,200),(3,100)]
        with feature.store.connection() as conn:
            conn.execute('SELECT 1')
        store = sp.Store(db)
        panel = object.__new__(sp.PanelFeature)
        panel.ns = {'donation_feature':feature}
        panel.allowed = lambda *_:True
        async def save(**values):
            base = store.read(7)
            draft = dict(base, **values)
            await panel.validate(NS(base=base,draft=draft,changed=lambda:set(values)), NS(guild=guild))
            store.commit(7,base,draft)
        await save(first=11,second=None,third=33)
        await feature.update_rank_roles(7)
        assert users[0].add_roles.await_args.args[0].id == 11
        users[1].add_roles.assert_not_awaited()
        assert users[2].add_roles.await_args.args[0].id == 33
        try:
            await save(second=11)
        except ValueError as exc:
            assert '서로 다르게' in str(exc)
        else:
            raise AssertionError('duplicate accepted')
        await save(first=None,second=22,third=None)
        await feature.update_rank_roles(7)
        assert users[1].add_roles.await_args.args[0].id == 22
        del roles[22]
        try:
            await feature.update_rank_roles(7)
        except ValueError as exc:
            assert '2위' in str(exc) and '22' in str(exc)
        else:
            raise AssertionError('missing role ignored')
        await save(second=None)
        await feature.update_rank_roles(7)
        print('PASS',sp.__file__)


if __name__ == '__main__':
    asyncio.run(check())
