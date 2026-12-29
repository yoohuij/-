"""Personal voice rooms. Only channels recorded after creation are managed."""
import asyncio
from contextlib import closing
import json
import logging
import time
import discord
from personal_voice_store import Preferences

LOG = logging.getLogger(__name__)
QUIET = discord.AllowedMentions.none()
GROUPS = {
    '방 설정': ('이름 변경', '인원 제한'),
    '공개 범위': ('잠금', '잠금 해제', '숨기기', '숨김 해제'),
    '멤버 관리': ('입장 허용', '입장 차단', '내보내기', '방장 위임')
}


class Entry(discord.ui.Modal):
    def __init__(self, service, action, message):
        super().__init__(title=action)
        self.service, self.action, self.message = service, action, message
        name = action == '이름 변경'
        self.field = discord.ui.TextInput(label='방 이름' if name else '최대 인원 (0은 무제한)',
            max_length=100 if name else 2, placeholder='새 이름' if name else '0~99')
        self.add_item(self.field)

    async def on_submit(self, i):
        await self.service.apply(i, self.action, self.field.value.strip(), self.message)


class Pick(discord.ui.View):
    def __init__(self, service, action, message):
        super().__init__(timeout=90)
        select = discord.ui.UserSelect(placeholder=action+' 대상 선택')
        async def chosen(i):
            await service.apply(i, action, select.values[0].id, message)
            self.stop()
        select.callback = chosen
        self.add_item(select)


class Controls(discord.ui.View):
    def __init__(self, service, group='방 설정'):
        super().__init__(timeout=None)
        menu = discord.ui.Select(custom_id='pv:group',placeholder='관리 항목 선택',
            options=[discord.SelectOption(label=k,default=k==group) for k in GROUPS])
        async def switch(i):
            await service.apply(i, '분류', i.data['values'][0], i.message.id)
        menu.callback = switch
        self.add_item(menu)
        for action in GROUPS[group]:
            button = discord.ui.Button(label=action, custom_id='pv:'+action, row=1,
                style=discord.ButtonStyle.primary if group=='방 설정' else discord.ButtonStyle.secondary)
            async def click(i, action=action):
                if not service.authorized(i, i.message.id):
                    return await i.response.send_message('현재 방에 있는 방장만 사용할 수 있어요.', ephemeral=True)
                if action in GROUPS['방 설정']:
                    return await i.response.send_modal(Entry(service,action,i.message.id))
                if action in GROUPS['멤버 관리']:
                    return await i.response.send_message('대상을 선택해 주세요.',view=Pick(service,action,i.message.id),ephemeral=True)
                await service.apply(i,action,None,i.message.id)
            button.callback = click
            self.add_item(button)


class VoiceRooms:
    def __init__(self, bot, database):
        self.bot, self.database = bot, database
        self.prefs = Preferences(database)
        with closing(database()) as db, db:
            db.execute("""CREATE TABLE IF NOT EXISTS personal_voice_settings(
                guild_id INTEGER PRIMARY KEY, lobby INTEGER, category_id INTEGER, cap INTEGER)""")
            db.execute("CREATE TABLE IF NOT EXISTS personal_voice_enabled(guild_id INTEGER PRIMARY KEY)")
            db.execute("""CREATE TABLE IF NOT EXISTS personal_voice_rooms(
                channel_id INTEGER PRIMARY KEY, guild_id INTEGER, state TEXT NOT NULL)""")
            self.rooms = {cid:json.loads(raw) for cid,raw in db.execute('SELECT channel_id,state FROM personal_voice_rooms')}
        self.pending = set()
        self.queue = asyncio.Queue()
        self.locks = {}
        self.tasks = []
        self.views = {}

    def register(self):
        for group in GROUPS:
            view = Controls(self,group)
            self.views[group] = view
            self.bot.add_view(view)

    def config(self, gid):
        with closing(self.database()) as db:
            return db.execute("""SELECT lobby,category_id,coalesce(cap,0) FROM personal_voice_settings
                JOIN personal_voice_enabled USING(guild_id) WHERE guild_id=?""",(gid,)).fetchone()

    def put(self,cid,state):
        with closing(self.database()) as db, db:
            db.execute("INSERT OR REPLACE INTO personal_voice_rooms VALUES (?,?,?)",
                       (cid,state['guild'],json.dumps(state)))
        self.rooms[cid] = state

    def forget(self,cid):
        with closing(self.database()) as db, db:
            db.execute("DELETE FROM personal_voice_rooms WHERE channel_id=?",(cid,))
        self.rooms.pop(cid,None)
        self.locks.pop(cid,None)

    def authorized(self,i,mid):
        state = self.rooms.get(i.channel_id)
        return (state and state['guild']==i.guild_id and state['owner']==i.user.id
                and mid==state['message'] and i.user.voice and i.user.voice.channel==i.channel)

    def embed(self,c,s):
        e=discord.Embed(title='🔊 개인 음성방',colour=0x547CF0)
        e.description=f"**{discord.utils.escape_markdown(c.name)}**\n방장 <@{s['owner']}>"
        e.add_field(name='인원 제한',value=str(c.user_limit or '무제한'))
        e.add_field(name='입장',value='잠김' if s['locked'] else '열림')
        e.add_field(name='표시',value='숨김' if s['hidden'] else '공개')
        e.set_footer(text='방장 전용 · 변경 사항은 바로 적용됩니다')
        return e

    async def render(self,c,s):
        opts=dict(embed=self.embed(c,s),view=self.views[s['group']],allowed_mentions=QUIET)
        if s['message']:
            try:
                await c.get_partial_message(s['message']).edit(**opts)
                return
            except discord.NotFound as exc:
                if exc.code!=10008:
                    raise
        msg=await c.send(**opts)
        s['message']=msg.id
        self.put(c.id,s)

    def permissions(self,guild,category,s):
        ow={target:discord.PermissionOverwrite.from_pair(*rule.pair())
            for target,rule in category.overwrites.items()}
        ow.setdefault(guild.default_role,discord.PermissionOverwrite())
        for rule in ow.values():
            if s['locked']:
                rule.connect=False
            if s['hidden']:
                rule.view_channel=False
        for uid in s['allow']:
            member=guild.get_member(uid)
            if member and category.permissions_for(member).view_channel and category.permissions_for(member).connect:
                ow.setdefault(member,discord.PermissionOverwrite()).update(view_channel=True,connect=True)
        for uid in s['deny']:
            member=guild.get_member(uid)
            if member:
                ow.setdefault(member,discord.PermissionOverwrite()).connect=False
        owner=guild.get_member(s['owner'])
        if not owner:
            raise ValueError('방장을 확인할 수 없습니다.')
        ow.setdefault(owner,discord.PermissionOverwrite()).update(view_channel=True,connect=True)
        ow.setdefault(guild.me,discord.PermissionOverwrite()).update(view_channel=True,connect=True,send_messages=True,
            embed_links=True,read_message_history=True,manage_channels=True,move_members=True)
        return ow

    async def apply(self,i,action,value,mid):
        await i.response.defer(ephemeral=True,thinking=True)
        try:
            if not self.authorized(i,mid):
                raise ValueError('현재 방장만 사용할 수 있어요.')
            async with self.locks.setdefault(i.channel_id,asyncio.Lock()):
                if not self.authorized(i,mid):
                    raise ValueError('방장 또는 방 정보가 변경됐어요.')
                await self.change(i.channel,action,value)
            result='바로 적용했어요.'
        except ValueError as exc:
            result=str(exc)
        except Exception:
            LOG.exception('개인 음성방 변경 오류 %s',i.channel_id)
            result='처리 중 오류가 발생했어요. 현재 방 상태와 봇 권한을 확인해 주세요.'
        await i.edit_original_response(content=result,allowed_mentions=QUIET)

    async def change(self,c,action,value):
        s=dict(self.rooms[c.id])
        g=c.guild
        target=None
        if action=='분류':
            if value not in GROUPS:
                raise ValueError('알 수 없는 항목입니다.')
            s['group']=value
        elif action in GROUPS['방 설정']:
            opts={}
            if action=='이름 변경':
                if not 1<=len(value)<=100:
                    raise ValueError('방 이름을 1~100자로 입력해 주세요.')
                opts['name']=value
            else:
                if not value.isascii() or not value.isdecimal() or not 0<=int(value)<=99:
                    raise ValueError('인원은 0~99 사이의 정수로 입력해 주세요.')
                opts['user_limit']=int(value)
            c=await c.edit(**opts,reason='개인 음성방 설정') or c
            if 'name' in opts:
                s['name']=c.name
            s['cap']=c.user_limit
            self.remember(s)
        else:
            if not c.category:
                raise ValueError('방 카테고리를 확인해 주세요.')
            if action in GROUPS['공개 범위']:
                s['locked' if action.startswith('잠금') else 'hidden']=action in ('잠금','숨기기')
            else:
                target=g.get_member(value)
                if not target or target.bot or value==s['owner']:
                    raise ValueError('다른 서버 멤버를 선택해 주세요.')
                if action in ('방장 위임','내보내기') and target not in c.members:
                    raise ValueError('같은 방의 멤버를 선택해 주세요.')
                if action in ('입장 차단','내보내기') and target.guild_permissions.administrator:
                    raise ValueError('관리자는 차단하거나 내보낼 수 없습니다.')
                if action=='내보내기':
                    return await target.move_to(None,reason='개인 음성방 내보내기')
                if action=='입장 허용':
                    p=c.category.permissions_for(target)
                    if not p.view_channel or not p.connect:
                        raise ValueError('카테고리에서 입장이 제한된 멤버입니다.')
                for key in ('allow','deny'):
                    s[key]=[uid for uid in s[key] if uid!=value]
                if action=='방장 위임':
                    s['owner']=value
                else:
                    s['allow' if action=='입장 허용' else 'deny'].append(value)
            c=await c.edit(overwrites=self.permissions(g,c.category,s),reason='개인 음성방 권한') or c
        self.put(c.id,s)
        await self.render(c,s)
        if action=='입장 차단' and target.voice and target.voice.channel==c:
            await target.move_to(None,reason='개인 음성방 입장 차단')

    def remember(self,s):
        self.prefs.save(s['guild'],s['owner'],s['name'],s['cap'],int(time.time()))

    def enqueue(self,member,lobby):
        key=(member.guild.id,member.id)
        if key not in self.pending:
            self.pending.add(key)
            self.queue.put_nowait((*key,lobby.id))

    async def event(self,member,before,after):
        if before.channel==after.channel:
            return
        if after.channel and not member.bot:
            config=self.config(member.guild.id)
            if config and config[0]==after.channel.id:
                self.enqueue(member,after.channel)
        if before.channel and before.channel.id in self.rooms:
            await self.reconcile(before.channel)

    async def worker(self):
        loop=asyncio.get_running_loop()
        last=-1
        while True:
            gid,uid,lid=await self.queue.get()
            try:
                while (delay:=last+.35-loop.time())>0:
                    await asyncio.sleep(delay)
                guild=self.bot.get_guild(gid)
                member=guild.get_member(uid) if guild else None
                config=self.config(gid)
                if not member or not member.voice or not member.voice.channel or member.voice.channel.id!=lid:
                    continue
                if not config or config[0]!=lid:
                    continue
                cat=guild.get_channel(config[1])
                if not isinstance(cat,discord.CategoryChannel):
                    continue
                access=cat.permissions_for(member)
                if not access.view_channel or not access.connect:
                    continue
                last=loop.time()
                await self.create(member,cat,config[2],lid)
            except Exception:
                LOG.exception('개인 음성방 생성 실패 서버=%s 유저=%s',gid,uid)
            finally:
                self.pending.discard((gid,uid))
                self.queue.task_done()

    async def create(self,member,cat,cap,lid):
        g=member.guild
        for cid,state in list(self.rooms.items()):
            if (state['guild'],state['owner'])==(g.id,member.id):
                existing=g.get_channel(cid)
                if existing:
                    await member.move_to(existing,reason='기존 개인 음성방 사용')
                    return
        name,limit=self.prefs.load(g.id,member.id,int(time.time())) or (None,cap)
        s=dict(guild=g.id,owner=member.id,name=name,cap=limit,locked=False,hidden=False,
               allow=[],deny=[],group='방 설정',message=None)
        c=await g.create_voice_channel(name or member.display_name+'님의 방',category=cat,
            user_limit=limit,overwrites=self.permissions(g,cat,s),reason='개인 음성방 생성')
        async with self.locks.setdefault(c.id,asyncio.Lock()):
            self.put(c.id,s)
            try:
                if not member.voice or not member.voice.channel or member.voice.channel.id!=lid:
                    await c.delete(reason='생성 대기 중 이탈')
                    self.forget(c.id)
                    return
                await member.move_to(c,reason='개인 음성방 입장')
                self.remember(s)
                await self.render(c,s)
            except Exception:
                LOG.exception('개인 음성방 입장 또는 패널 실패 %s',c.id)
                await asyncio.sleep(1)
                if not c.members:
                    await c.delete(reason='빈 개인 음성방 정리')
                    self.forget(c.id)
                raise

    async def reconcile(self,c,refresh=False):
        if c.id not in self.rooms:
            return
        async with self.locks.setdefault(c.id,asyncio.Lock()):
            s=self.rooms.get(c.id)
            if not s or s['guild']!=c.guild.id:
                return
            try:
                if not c.members:
                    await asyncio.sleep(.7)
                    c=c.guild.get_channel(c.id) or c
                if not c.members:
                    await c.delete(reason='빈 개인 음성방 정리')
                    self.forget(c.id)
                    return
                members=[m for m in c.members if not m.bot]
                if members and all(m.id!=s['owner'] for m in members):
                    await self.change(c,'방장 위임',members[0].id)
                elif refresh or not s['message']:
                    await self.render(c,s)
            except discord.NotFound as exc:
                if exc.code==10003:
                    self.forget(c.id)
                else:
                    raise

    async def maintain(self):
        while True:
            await self.bot.wait_until_ready()
            for cid,s in list(self.rooms.items()):
                g=self.bot.get_guild(s['guild'])
                if not g or g.unavailable:
                    continue
                try:
                    c=g.get_channel(cid)
                    if c is None:
                        try:
                            await g.fetch_channel(cid)
                        except discord.NotFound:
                            self.forget(cid)
                        continue
                    if isinstance(c,discord.VoiceChannel):
                        await self.reconcile(c)
                except Exception:
                    LOG.exception('개인 음성방 정리 실패 %s',cid)
            await asyncio.sleep(300)

    async def shutdown(self):
        for task in self.tasks:
            task.cancel()
        await asyncio.gather(*self.tasks,return_exceptions=True)
        self.tasks.clear()

    async def ready(self):
        if not self.tasks:
            self.tasks=[asyncio.create_task(self.worker()),
                        asyncio.create_task(self.maintain()),
                        asyncio.create_task(self.prefs.cleanup_loop(
                            lambda: [(s['guild'],s['owner']) for s in self.rooms.values()]))]
        for guild in self.bot.guilds:
            config=self.config(guild.id)
            lobby=guild.get_channel(config[0]) if config and config[0] else None
            if isinstance(lobby,discord.VoiceChannel):
                for m in lobby.members:
                    if not m.bot:
                        self.enqueue(m,lobby)
