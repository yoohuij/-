pass
import asyncio
import re
from contextlib import contextmanager

import discord
from discord import app_commands


def render(template: str, user_id: int, money: int, rank: int | None = None, *, usermoney: int | None = None) -> str:
    
    value = discord.utils.escape_mentions(template)
    if rank is not None and '{rank}' not in value:
        value = re.sub(r'^(\s*#{0,3}\s*)\d+\.', lambda m: m[1] + str(rank) + '.', value, count=1)
    return (value.replace('{user}', f'<@{user_id}>').replace('{money}', str(money))
            .replace('{moeny}', str(money)).replace('{rank}', str(rank or 1))
            .replace('{usermoney}', str(money if usermoney is None else usermoney)))


RANK_PREFIXES = ('1st', '2nd', '3rd')


def render_ranking(template: str, totals, extra_text=None) -> str:
    if '{exuser}' in template or any('{' + prefix + field + '}' in template for prefix in RANK_PREFIXES for field in ('user', 'money')):
        result = discord.utils.escape_mentions(template)
        for index, prefix in enumerate(RANK_PREFIXES):
            user, money = (f'<@{totals[index][0]}>', str(totals[index][1])) if index < len(totals) else ('없음', '0')
            result = result.replace('{' + prefix + 'user}', user).replace('{' + prefix + 'money}', money)
        extras = ', '.join(f'<@{uid}>' for uid, _ in totals[3:])
        return result.replace('{exuser}', extras if extra_text is None else extra_text)
    
    return '\n\n'.join(render(template, uid, amount, rank) for rank, (uid, amount) in enumerate(totals[:3], 1)) or '아직 후원 기록이 없습니다.'


class DonationStore:
    def __init__(self, database):
        self.database = database

    @contextmanager
    def connection(self):
        db = self.database()
        try:
            with db:
                db.execute('CREATE TABLE IF NOT EXISTS donation_records (interaction_id INTEGER PRIMARY KEY, user_id INTEGER NOT NULL, amount INTEGER NOT NULL CHECK(amount > 0), guild_id INTEGER NOT NULL, recorded_by INTEGER NOT NULL, created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP)')
                db.execute('CREATE TABLE IF NOT EXISTS donation_settings (guild_id INTEGER PRIMARY KEY, notice_channel INTEGER, ranking_channel INTEGER, notice_template TEXT, ranking_template TEXT, ranking_message INTEGER)')
                db.execute('CREATE TABLE IF NOT EXISTS donation_ranking_pages (channel_id INTEGER NOT NULL, page INTEGER NOT NULL, message_id INTEGER NOT NULL, PRIMARY KEY(channel_id,page))')
                db.execute('CREATE TABLE IF NOT EXISTS donation_adjustments (interaction_id INTEGER PRIMARY KEY, user_id INTEGER NOT NULL, amount INTEGER NOT NULL CHECK(amount < 0), recorded_by INTEGER NOT NULL, created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP)')
                db.execute('CREATE TABLE IF NOT EXISTS donation_corrections (interaction_id INTEGER PRIMARY KEY, user_id INTEGER NOT NULL, operation TEXT NOT NULL, recorded_by INTEGER NOT NULL, created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP)')
                db.execute('CREATE TABLE IF NOT EXISTS donation_rank_roles (guild_id INTEGER PRIMARY KEY, first_role INTEGER, second_role INTEGER, third_role INTEGER)')
                db.execute('CREATE TABLE IF NOT EXISTS donation_role_assignments (guild_id INTEGER, user_id INTEGER, role_id INTEGER, PRIMARY KEY(guild_id,user_id,role_id))')
                db.execute('CREATE TABLE IF NOT EXISTS donation_tiers (guild_id INTEGER, amount INTEGER, role_id INTEGER, PRIMARY KEY(guild_id,role_id))')
                db.execute('CREATE TABLE IF NOT EXISTS donation_tier_assignments (guild_id INTEGER, user_id INTEGER, role_id INTEGER, PRIMARY KEY(guild_id,user_id,role_id))')
                db.execute('CREATE TABLE IF NOT EXISTS donation_supporter_role (guild_id INTEGER PRIMARY KEY, role_id INTEGER NOT NULL)')
                db.execute('CREATE TABLE IF NOT EXISTS donation_supporter_assignments (guild_id INTEGER, user_id INTEGER, role_id INTEGER, PRIMARY KEY(guild_id,user_id,role_id))')
                yield db
        finally:
            db.close()

    def settings(self, guild_id):
        with self.connection() as db:
            row = db.execute('SELECT notice_channel, ranking_channel, notice_template, ranking_template, ranking_message FROM donation_settings WHERE guild_id=?', (guild_id,)).fetchone()
        return dict(zip(('notice_channel', 'ranking_channel', 'notice_template', 'ranking_template', 'ranking_message'), row or (None,) * 5))

    def configure(self, guild_id, **values):
        allowed = {'notice_channel', 'ranking_channel', 'notice_template', 'ranking_template', 'ranking_message'}
        if not values or not set(values) <= allowed:
            raise ValueError('Invalid setting')
        with self.connection() as db:
            db.execute('INSERT OR IGNORE INTO donation_settings(guild_id) VALUES (?)', (guild_id,))
            db.execute('UPDATE donation_settings SET ' + ', '.join(f'{key}=?' for key in values) + ' WHERE guild_id=?', (*values.values(), guild_id))

    def record(self, interaction_id, user_id, amount, guild_id, actor):
        with self.connection() as db:
            if amount <= 0 or amount > 10**12:
                raise ValueError('금액은 1원 이상 1조 원 이하로 입력해 주세요.')
            return db.execute('INSERT OR IGNORE INTO donation_records(interaction_id,user_id,amount,guild_id,recorded_by) VALUES (?,?,?,?,?)', (interaction_id, user_id, amount, guild_id, actor)).rowcount == 1

    def totals(self):
        with self.connection() as db:
            return db.execute('SELECT user_id, SUM(amount) AS total FROM (SELECT user_id, amount FROM donation_records UNION ALL SELECT user_id, amount FROM donation_adjustments) GROUP BY user_id HAVING SUM(amount) > 0 ORDER BY total DESC, user_id ASC').fetchall()

    def correct(self, interaction_id, user_id, actor, amount=None):
        with self.connection() as db:
            
            db.execute('BEGIN IMMEDIATE')
            if db.execute('SELECT 1 FROM donation_corrections WHERE interaction_id=?', (interaction_id,)).fetchone():
                return None
            total = db.execute('SELECT COALESCE(SUM(amount), 0) FROM (SELECT amount FROM donation_records WHERE user_id=? UNION ALL SELECT amount FROM donation_adjustments WHERE user_id=?)', (user_id, user_id)).fetchone()[0]
            if amount is None:
                if not db.execute('SELECT 1 FROM donation_records WHERE user_id=?', (user_id,)).fetchone():
                    raise ValueError('해당 유저의 후원 기록이 없습니다.')
                db.execute('DELETE FROM donation_records WHERE user_id=?', (user_id,))
                db.execute('DELETE FROM donation_adjustments WHERE user_id=?', (user_id,))
                remaining = 0
            else:
                if not 1 <= amount <= 10**12:
                    raise ValueError('차감 금액은 1원 이상 1조 원 이하로 입력해 주세요.')
                if amount > total:
                    raise ValueError(f'현재 누적 금액은 {total}원입니다. 그보다 많이 차감할 수 없습니다.')
                db.execute('INSERT INTO donation_adjustments(interaction_id,user_id,amount,recorded_by) VALUES (?,?,?,?)', (interaction_id, user_id, -amount, actor))
                remaining = total - amount
            db.execute('INSERT INTO donation_corrections(interaction_id,user_id,operation,recorded_by) VALUES (?,?,?,?)', (interaction_id, user_id, 'delete' if amount is None else 'deduct', actor))
            return remaining

    def ranking_guilds(self):
        with self.connection() as db:
            return [r[0] for r in db.execute('SELECT guild_id FROM donation_settings WHERE ranking_channel IS NOT NULL AND ranking_template IS NOT NULL')]


class DonationList(discord.ui.View):
    def __init__(self, owner_id, totals):
        super().__init__(timeout=900)
        self.owner_id, self.totals, self.page = owner_id, totals, 0
        self.update_buttons()

    def update_buttons(self):
        self.previous.disabled = self.page == 0
        self.next.disabled = (self.page + 1) * 20 >= len(self.totals)

    def embed(self):
        start = self.page * 20
        lines = [f'{i}. <@{uid}> - {money}원' for i, (uid, money) in enumerate(self.totals[start:start + 20], start + 1)]
        embed = discord.Embed(title='후원 목록', description='\n'.join(lines) or '등록된 후원 기록이 없습니다.', colour=discord.Colour.gold())
        embed.set_footer(text=f'총 {len(self.totals)}명 · {self.page + 1}/{max(1, (len(self.totals) + 19) // 20)}페이지 · 봇 전체 누적 금액')
        return embed

    async def interaction_check(self, interaction):
        if interaction.user.id == self.owner_id:
            return True
        await interaction.response.send_message('조회한 사람만 페이지를 넘길 수 있습니다.', ephemeral=True)
        return False

    @discord.ui.button(label='이전', style=discord.ButtonStyle.secondary)
    async def previous(self, interaction, button):
        self.page = max(0, self.page - 1)
        self.update_buttons()
        await interaction.response.edit_message(embed=self.embed(), view=self)

    @discord.ui.button(label='다음', style=discord.ButtonStyle.secondary)
    async def next(self, interaction, button):
        self.page = min(max(0, (len(self.totals) - 1) // 20), self.page + 1)
        self.update_buttons()
        await interaction.response.edit_message(embed=self.embed(), view=self)


class DonationFeature:
    def __init__(self, bot, database):
        self.bot = bot
        self.store = DonationStore(database)
        self.lock = asyncio.Lock()
        self.administrator_check = None

    def role_guilds(self):
        with self.store.connection() as db:
            return [r[0] for r in db.execute('SELECT guild_id FROM donation_rank_roles UNION SELECT guild_id FROM donation_tiers UNION SELECT guild_id FROM donation_tier_assignments UNION SELECT guild_id FROM donation_supporter_role UNION SELECT guild_id FROM donation_supporter_assignments')]

    def supporter_role_ids(self, guild_id):
        with self.store.connection() as db:
            return {r[0] for r in db.execute('SELECT role_id FROM donation_supporter_role WHERE guild_id=? UNION SELECT role_id FROM donation_supporter_assignments WHERE guild_id=?', (guild_id,guild_id))}

    async def update_supporter_role(self, guild_id):
        await self.update_tier_roles(guild_id, common=True)

    async def update_rank_roles(self, guild_id):
        errors = []
        for updater in (self._update_rank_roles, self.update_tier_roles, self.update_supporter_role):
            try:
                await updater(guild_id)
            except (ValueError, discord.HTTPException) as error:
                label = {'_update_rank_roles': '순위', 'update_tier_roles': '금액별',
                         'update_supporter_role': '기본 후원자'}[updater.__name__]
                errors.append(f'{label} · {error}')
        if errors:
            raise ValueError('후원 역할 갱신 실패: ' + ', '.join(errors))

    async def update_tier_roles(self, guild_id, *, common=False):
        assignment_table = 'donation_supporter_assignments' if common else 'donation_tier_assignments'
        with self.store.connection() as db:
            tiers = db.execute('SELECT 1,role_id FROM donation_supporter_role WHERE guild_id=?' if common else 'SELECT amount,role_id FROM donation_tiers WHERE guild_id=? ORDER BY amount', (guild_id,)).fetchall()
            tracked = set(db.execute(f'SELECT user_id,role_id FROM {assignment_table} WHERE guild_id=?', (guild_id,)))
        tiers = [(amount, rid) for amount, rid in tiers if rid is not None]
        if not tiers and not tracked:
            return
        guild = self.bot.get_guild(guild_id)
        if guild is None or guild.me is None or not guild.me.guild_permissions.manage_roles:
            raise ValueError('봇 역할 관리 권한을 확인해 주세요.')
        configured = {rid for _,rid in tiers}
        roles = {rid:guild.get_role(rid) for rid in configured}
        if any(r is None or r.is_default() or r.managed or r >= guild.me.top_role for r in roles.values()):
            raise ValueError('후원 역할을 다시 지정해 주세요.')
        totals = dict(self.store.totals())
        members = [m async for m in guild.fetch_members(limit=None)]
        failed = False
        present = {m.id for m in members}
        for member in members:
            held = {r.id for r in member.roles}
            wanted = {rid for amount,rid in tiers if totals.get(member.id,0) >= amount} if not member.bot else set()
            old = (held & configured) | {rid for uid,rid in tracked if uid == member.id}
            for rid in old - wanted:
                role = guild.get_role(rid)
                try:
                    if role is not None and rid in held:
                        await member.remove_roles(role, reason='누적 후원 단계 변경')
                    with self.store.connection() as db:
                        db.execute(f'DELETE FROM {assignment_table} WHERE guild_id=? AND user_id=? AND role_id=?', (guild_id,member.id,rid))
                except discord.HTTPException:
                    failed = True
            for rid in wanted:
                with self.store.connection() as db:
                    db.execute(f'INSERT OR IGNORE INTO {assignment_table} VALUES (?,?,?)', (guild_id,member.id,rid))
                try:
                    if rid not in held:
                        guard = getattr(self.bot, 'antiraid_feature', None)
                        if guard and not guard.automatic_role_allowed(member.id, roles[rid]):
                            continue
                        await member.add_roles(roles[rid], reason='누적 후원 기준 달성')
                except discord.HTTPException:
                    failed = True
        with self.store.connection() as db:
            for uid,rid in tracked:
                if uid not in present:
                    db.execute(f'DELETE FROM {assignment_table} WHERE guild_id=? AND user_id=? AND role_id=?', (guild_id,uid,rid))
        if failed:
            raise ValueError('일부 후원 역할을 적용하지 못했습니다.')

    async def _update_rank_roles(self, guild_id):
        with self.store.connection() as db:
            config = db.execute('SELECT first_role,second_role,third_role FROM donation_rank_roles WHERE guild_id=?', (guild_id,)).fetchone()
            tracked = set(db.execute('SELECT user_id,role_id FROM donation_role_assignments WHERE guild_id=?', (guild_id,)))
        if not config or (not any(config) and not tracked):
            return
        guild = self.bot.get_guild(guild_id)
        if guild is None or guild.me is None or not guild.me.guild_permissions.manage_roles:
            raise ValueError('봇 역할 관리 권한을 확인해 주세요.')
        for rank, rid in enumerate(config, 1):
            if rid is None:
                continue
            role = guild.get_role(rid)
            if role is None:
                raise ValueError(f'{rank}위 역할을 찾을 수 없습니다 (ID {rid}).')
            if role.is_default() or role.managed or role >= guild.me.top_role:
                raise ValueError(f'{rank}위 역할을 관리할 수 없습니다 (ID {rid}). 역할 순서와 연동 여부를 확인하세요.')

        # Keep the original rank index even when a slot is unassigned.
        desired = {uid: config[index] for index, (uid, _) in enumerate(self.store.totals()[:3])
                   if config[index] is not None}
        members = [m async for m in guild.fetch_members(limit=None)]
        present = {m.id for m in members}
        failed = False
        for member in members:
            held = {r.id for r in member.roles}
            wanted = desired.get(member.id) if not member.bot else None
            old = (held & set(config)) | {rid for uid,rid in tracked if uid == member.id}
            removal_failed = False
            for rid in old - {wanted}:
                role = guild.get_role(rid)
                try:
                    if role is not None and rid in held:
                        await member.remove_roles(role, reason='후원 순위 변경')
                    with self.store.connection() as db:
                        db.execute('DELETE FROM donation_role_assignments WHERE guild_id=? AND user_id=? AND role_id=?', (guild_id,member.id,rid))
                except discord.HTTPException:
                    failed = removal_failed = True
            if wanted is not None and not removal_failed:
                
                with self.store.connection() as db:
                    db.execute('INSERT OR IGNORE INTO donation_role_assignments VALUES (?,?,?)', (guild_id,member.id,wanted))
                try:
                    if wanted not in held:
                        guard = getattr(self.bot, 'antiraid_feature', None)
                        if guard and not guard.automatic_role_allowed(member.id, guild.get_role(wanted)):
                            continue
                        await member.add_roles(guild.get_role(wanted), reason='후원 상위 3위 역할 지급')
                except discord.HTTPException:
                    failed = True
        with self.store.connection() as db:
            for uid,rid in tracked:
                if uid not in present:
                    db.execute('DELETE FROM donation_role_assignments WHERE guild_id=? AND user_id=? AND role_id=?', (guild_id,uid,rid))
        if failed:
            raise ValueError('일부 역할 적용 실패: 역할 권한 확인 후 /랭크역할을 다시 실행해 주세요.')

    async def sync_all_rank_roles(self):
        problems = []
        for guild_id in self.role_guilds():
            try:
                await self.update_rank_roles(guild_id)
            except (ValueError, discord.HTTPException):
                problems.append(f'후원 역할 갱신 실패 (서버 {guild_id}): 해당 /랭크역할·/후원역할·/후원자역할 설정으로 재시도해 주세요.')
        return problems

    async def manager_check(self, interaction):
        if interaction.guild and (
            interaction.user.id == self.bot.application_owner_id
            or (self.administrator_check is not None
                and self.administrator_check(interaction.guild.id, interaction.user.id))
        ):
            return True
        await interaction.response.send_message('봇 소유자 또는 설정패널에서 등록된 관리자만 사용할 수 있습니다.', ephemeral=True)
        return False

    async def owner_check(self, interaction):
        if interaction.guild and interaction.user.id == self.bot.application_owner_id:
            return True
        await interaction.response.send_message('서버에서 봇 소유자만 후원 설정·기록을 변경할 수 있습니다.', ephemeral=True)
        return False

    async def channel(self, channel_id):
        if not channel_id:
            raise ValueError('먼저 해당 후원 채널을 등록해 주세요.')
        channel = self.bot.get_channel(channel_id) or await self.bot.fetch_channel(channel_id)
        if not isinstance(channel, discord.TextChannel):
            raise ValueError('등록된 텍스트 채널을 찾을 수 없습니다.')
        return channel

    async def update_ranking(self, guild_id):
        config = self.store.settings(guild_id)
        channel = await self.channel(config['ranking_channel'])
        template = config['ranking_template']
        if not template:
            raise ValueError('먼저 `/설정패널`의 후원 메뉴에서 양식을 등록해 주세요.')
        totals = self.store.totals()
        content = render_ranking(template, totals)
        chunks = []
        while len(content) > 2000:
            boundary = max(content.rfind('\n', 0, 1950), content.rfind(' ', 0, 1950))
            boundary = boundary + 1 if boundary >= 0 else 1950
            
            start = content.rfind('<', 0, boundary)
            if start >= 0 and content.find('>', start) >= boundary:
                boundary = start or content.find('>', start) + 1
            chunks.append(content[:boundary])
            content = content[boundary:]
        chunks.append(content or '\u200b')
        with self.store.connection() as db:
            pages = dict(db.execute('SELECT page,message_id FROM donation_ranking_pages WHERE channel_id=?', (channel.id,)))
        for page, chunk in enumerate(chunks):
            message_id = config['ranking_message'] if page == 0 else pages.get(page)
            message = None
            if message_id:
                try:
                    message = await channel.fetch_message(message_id)
                    await message.edit(content=chunk, attachments=[], allowed_mentions=discord.AllowedMentions.none())
                except discord.NotFound:
                    message = None
            if message is None:
                message = await channel.send(chunk, allowed_mentions=discord.AllowedMentions.none())
                if page == 0:
                    self.store.configure(guild_id, ranking_message=message.id)
                else:
                    with self.store.connection() as db:
                        db.execute('INSERT OR REPLACE INTO donation_ranking_pages VALUES (?,?,?)', (channel.id, page, message.id))
        for page, message_id in pages.items():
            if page >= len(chunks):
                try:
                    message = await channel.fetch_message(message_id)
                    await message.delete()
                except discord.NotFound:
                    pass
                with self.store.connection() as db:
                    db.execute('DELETE FROM donation_ranking_pages WHERE channel_id=? AND page=?', (channel.id, page))


class DonationTemplateModal(discord.ui.Modal):
    def __init__(self, feature, ranking):
        super().__init__(title='후원 랭킹 양식 등록' if ranking else '후원 기록 공지 등록')
        self.feature, self.ranking = feature, ranking
        self.body = discord.ui.TextInput(label='출력 양식', style=discord.TextStyle.paragraph,
            placeholder='1~3위: {1stuser}, {1stmoney}, {2nduser}, {2ndmoney}, {3rduser}, {3rdmoney} / 나머지 후원자: {exuser}' if ranking else '🎉 {user}님 {money}원 후원 감사합니다! 누적 후원: {usermoney}원 🎉',
            max_length=1500)
        self.add_item(self.body)

    async def on_submit(self, interaction):
        if not await self.feature.manager_check(interaction):
            return
        template = self.body.value.strip()
        if self.ranking:
            if not all('{' + prefix + field + '}' in template for prefix in RANK_PREFIXES for field in ('user', 'money')):
                await interaction.response.send_message('1·2·3위의 태그를 모두 넣어 주세요: {1stuser}, {1stmoney}, {2nduser}, {2ndmoney}, {3rduser}, {3rdmoney}', ephemeral=True)
                return
            if len(render_ranking(template, [(10**20, 10**18)] * 3)) > 2000:
                await interaction.response.send_message('치환 후 메시지가 너무 깁니다. 양식을 줄여 주세요.', ephemeral=True)
                return
        elif '{user}' not in template or not any(t in template for t in ('{money}', '{moeny}', '{usermoney}')):
            await interaction.response.send_message('양식에 {user}와 {money}(이번 금액) 또는 {usermoney}(누적 금액)를 넣어 주세요. {moeny}도 이번 금액으로 인식합니다.', ephemeral=True)
            return
        await interaction.response.defer(ephemeral=True)
        async with self.feature.lock:
            key = 'ranking_template' if self.ranking else 'notice_template'
            self.feature.store.configure(interaction.guild.id, **{key: template})
            if self.ranking:
                try:
                    await self.feature.update_ranking(interaction.guild.id)
                except (ValueError, discord.HTTPException) as error:
                    await interaction.followup.send(f'양식은 저장했지만 랭킹을 게시하지 못했습니다. 채널 설정·권한을 확인하고 다시 실행해 주세요. ({type(error).__name__})', ephemeral=True)
                    return
        await interaction.followup.send('랭킹 양식을 저장하고 상위 3명 메시지를 갱신했습니다.' if self.ranking else '후원 공지 양식을 저장했습니다.', ephemeral=True)


def install(bot, database, administrator_check=None):
    feature = DonationFeature(bot, database)
    feature.administrator_check = administrator_check

    @bot.tree.command(name='후원자역할', description='·')
    @app_commands.guild_only()
    async def supporter_role(interaction: discord.Interaction, 역할: discord.Role):
        if not await feature.owner_check(interaction):
            return
        me = interaction.guild.me
        if (me is None or not me.guild_permissions.manage_roles or 역할.guild.id != interaction.guild.id
            or 역할.is_default() or 역할.managed or 역할 >= me.top_role):
            await interaction.response.send_message('봇 역할 아래의 일반 역할을 지정해 주세요. 봇에 역할 관리 권한이 필요합니다.', ephemeral=True)
            return
        await interaction.response.defer(ephemeral=True)
        async with feature.lock:
            with feature.store.connection() as db:
                rank = db.execute('SELECT first_role,second_role,third_role FROM donation_rank_roles WHERE guild_id=?', (interaction.guild.id,)).fetchone() or ()
                occupied = set(rank) | {r[0] for r in db.execute('SELECT role_id FROM donation_role_assignments WHERE guild_id=? UNION SELECT role_id FROM donation_tiers WHERE guild_id=? UNION SELECT role_id FROM donation_tier_assignments WHERE guild_id=?', (interaction.guild.id,)*3)}
                if 역할.id in occupied:
                    await interaction.followup.send('공통 후원자 역할은 랭킹·금액별 후원 역할과 다르게 지정해 주세요.', ephemeral=True)
                    return
                db.execute('INSERT INTO donation_supporter_role VALUES (?,?) ON CONFLICT(guild_id) DO UPDATE SET role_id=excluded.role_id', (interaction.guild.id,역할.id))
            try:
                await feature.update_supporter_role(interaction.guild.id)
            except (ValueError,discord.HTTPException):
                await interaction.followup.send('설정은 저장했지만 일부 지급·회수에 실패했습니다. 권한 확인 후 /후원자역할을 다시 실행해 주세요.', ephemeral=True)
                return
        await interaction.followup.send(f'누적 후원액이 1원 이상인 모든 후원자에게 {역할.mention} 역할을 적용했습니다. 이후 기록 변경에도 자동 반영됩니다.', ephemeral=True, allowed_mentions=discord.AllowedMentions.none())

    @bot.tree.command(name='후원역할', description='·')
    @app_commands.guild_only()
    async def tier_roles(interaction: discord.Interaction,
        첫번째역할금액: app_commands.Range[int, 1, 100_000_000], 첫번째역할: discord.Role,
        두번째역할금액: app_commands.Range[int, 1, 100_000_000] | None = None, 두번째역할: discord.Role | None = None,
        세번째역할금액: app_commands.Range[int, 1, 100_000_000] | None = None, 세번째역할: discord.Role | None = None,
        네번째역할금액: app_commands.Range[int, 1, 100_000_000] | None = None, 네번째역할: discord.Role | None = None,
        다섯번째역할금액: app_commands.Range[int, 1, 100_000_000] | None = None, 다섯번째역할: discord.Role | None = None):
        if not await feature.owner_check(interaction):
            return
        pairs = [(첫번째역할금액,첫번째역할),(두번째역할금액,두번째역할),(세번째역할금액,세번째역할),(네번째역할금액,네번째역할),(다섯번째역할금액,다섯번째역할)]
        if any((amount is None) != (role is None) for amount,role in pairs):
            await interaction.response.send_message('각 단계의 금액과 역할을 함께 선택해 주세요. 금액 단위는 만 원입니다.', ephemeral=True)
            return
        pairs = [(amount,role) for amount,role in pairs if amount is not None]
        me = interaction.guild.me
        amounts = [a for a,_ in pairs]
        if (any(not 1 <= a <= 100_000_000 for a in amounts) or amounts != sorted(set(amounts))
            or len({r.id for _,r in pairs}) != len(pairs) or me is None or not me.guild_permissions.manage_roles
            or any(r.guild.id != interaction.guild.id or r.is_default() or r.managed or r >= me.top_role for _,r in pairs)):
            await interaction.response.send_message('금액은 1 이상 오름차순, 역할은 서로 다르게 지정해 주세요. 봇 역할 아래의 일반 역할과 역할 관리 권한이 필요합니다.', ephemeral=True)
            return
        await interaction.response.defer(ephemeral=True)
        async with feature.lock:
            with feature.store.connection() as db:
                rank = db.execute('SELECT first_role,second_role,third_role FROM donation_rank_roles WHERE guild_id=?', (interaction.guild.id,)).fetchone() or ()
                rank_ids = set(rank) | {r[0] for r in db.execute('SELECT role_id FROM donation_role_assignments WHERE guild_id=?', (interaction.guild.id,))}
                if (rank_ids | feature.supporter_role_ids(interaction.guild.id)) & {r.id for _,r in pairs}:
                    await interaction.followup.send('랭킹·공통·금액별 후원 역할은 서로 다른 역할을 사용해 주세요.', ephemeral=True)
                    return
                db.execute('DELETE FROM donation_tiers WHERE guild_id=?', (interaction.guild.id,))
                db.executemany('INSERT INTO donation_tiers VALUES (?,?,?)', [(interaction.guild.id,amount*10_000,role.id) for amount,role in pairs])
            try:
                await feature.update_tier_roles(interaction.guild.id)
            except (ValueError,discord.HTTPException):
                await interaction.followup.send('설정은 저장했지만 일부 역할을 적용하지 못했습니다. 권한 확인 후 /후원역할을 같은 설정으로 다시 실행해 주세요.', ephemeral=True)
                return
        lines = [f'{amount}만 원 이상: {role.mention}' for amount,role in pairs]
        await interaction.followup.send('후원 역할 설정을 교체했습니다. 봇 전체 누적 금액으로 달성한 역할을 모두 지급합니다.\n'+'\n'.join(lines), ephemeral=True, allowed_mentions=discord.AllowedMentions.none())

    @bot.tree.command(name='랭크역할', description='후원 1·2·3위 전용 역할을 지정합니다.')
    @app_commands.guild_only()
    @app_commands.rename(first='1위역할', second='2위역할', third='3위역할')
    async def rank_roles(interaction: discord.Interaction, first: discord.Role, second: discord.Role, third: discord.Role):
        if not await feature.owner_check(interaction):
            return
        roles = (first,second,third)
        me = interaction.guild.me
        if (len({r.id for r in roles}) != 3 or me is None or not me.guild_permissions.manage_roles
            or any(r.guild.id != interaction.guild.id or r.is_default() or r.managed or r >= me.top_role for r in roles)):
            await interaction.response.send_message('서로 다른 일반 역할 3개를 선택해 주세요. 봇에 역할 관리 권한이 필요하며, 선택한 역할은 봇 역할보다 아래여야 합니다.', ephemeral=True)
            return
        await interaction.response.defer(ephemeral=True)
        async with feature.lock:
            with feature.store.connection() as db:
                tier_ids = {r[0] for r in db.execute('SELECT role_id FROM donation_tiers WHERE guild_id=? UNION SELECT role_id FROM donation_tier_assignments WHERE guild_id=?', (interaction.guild.id,interaction.guild.id))}
                if (tier_ids | feature.supporter_role_ids(interaction.guild.id)) & {r.id for r in roles}:
                    await interaction.followup.send('금액별·공통·랭킹 역할은 서로 다른 역할을 사용해 주세요.', ephemeral=True)
                    return
                db.execute('INSERT INTO donation_rank_roles VALUES (?,?,?,?) ON CONFLICT(guild_id) DO UPDATE SET first_role=excluded.first_role,second_role=excluded.second_role,third_role=excluded.third_role', (interaction.guild.id,first.id,second.id,third.id))
            try:
                await feature.update_rank_roles(interaction.guild.id)
            except (ValueError, discord.HTTPException):
                await interaction.followup.send('설정은 저장했지만 일부 역할을 적용하지 못했습니다. 봇 역할 순서·권한을 확인하고 /랭크역할을 다시 실행해 주세요.', ephemeral=True)
                return
        await interaction.followup.send('후원 1·2·3위 전용 역할을 저장하고 적용했습니다. 후원 기록·차감·삭제 시 자동 갱신됩니다.', ephemeral=True)

    async def register_channel(interaction, channel, ranking):
        if not await feature.owner_check(interaction):
            return
        perms = channel.permissions_for(interaction.guild.me)
        if not perms.view_channel or not perms.send_messages or (ranking and not perms.read_message_history):
            await interaction.response.send_message('봇의 채널 보기·메시지 보내기 권한을 확인해 주세요. 랭킹방에는 메시지 기록 보기 권한도 필요합니다.', ephemeral=True)
            return
        await interaction.response.defer(ephemeral=True)
        async with feature.lock:
            if ranking:
                config = feature.store.settings(interaction.guild.id)
                feature.store.configure(interaction.guild.id, ranking_channel=channel.id,
                    ranking_message=config['ranking_message'] if config['ranking_channel'] == channel.id else None)
            else:
                feature.store.configure(interaction.guild.id, notice_channel=channel.id)
        await interaction.followup.send(f'{channel.mention}을 후원 {"랭킹" if ranking else "공지"}방으로 등록했습니다.', ephemeral=True)

    @bot.tree.command(name='후원공지방등록', description='후원 기록 공지를 보낼 채널을 지정합니다.')
    @app_commands.guild_only()
    async def notice_channel(interaction: discord.Interaction, 방: discord.TextChannel):
        await register_channel(interaction, 방, False)

    @bot.tree.command(name='후원랭킹방등록', description='후원 상위 3명 랭킹을 게시할 채널을 지정합니다.')
    @app_commands.guild_only()
    async def ranking_channel(interaction: discord.Interaction, 방: discord.TextChannel):
        await register_channel(interaction, 방, True)

    @bot.tree.command(name='후원기록공지등록', description='후원 공지 양식: {user} 유저, {money} 이번 금액, {usermoney} 누적 금액')
    @app_commands.guild_only()
    async def notice_template(interaction: discord.Interaction):
        if await feature.manager_check(interaction):
            await interaction.response.send_modal(DonationTemplateModal(feature, False))

    @bot.tree.command(name='후원랭킹메시지', description='1·2·3위 태그를 사용한 랭킹 전체 양식을 등록하고 게시합니다.')
    @app_commands.guild_only()
    async def ranking_template(interaction: discord.Interaction):
        if await feature.manager_check(interaction):
            await interaction.response.send_modal(DonationTemplateModal(feature, True))

    @bot.tree.command(name='후원기록', description='후원 금액을 누적 저장하고 후원 공지와 랭킹을 갱신합니다.')
    @app_commands.guild_only()
    async def record(interaction: discord.Interaction, 유저: discord.User, 금액: app_commands.Range[int, 1, 10**12]):
        if not await feature.manager_check(interaction):
            return
        if 유저.bot:
            await interaction.response.send_message('봇 계정에는 후원을 기록할 수 없습니다.', ephemeral=True)
            return
        await interaction.response.defer(ephemeral=True)
        async with feature.lock:
            config = feature.store.settings(interaction.guild.id)
            send_notice = 금액 >= 10_000
            if send_notice and not config['notice_template']:
                await interaction.followup.send('먼저 `/설정패널`의 후원 메뉴에서 공지 양식을 등록해 주세요.', ephemeral=True)
                return
            if send_notice:
                try:
                    channel = await feature.channel(config['notice_channel'])
                    perms = channel.permissions_for(interaction.guild.me)
                    if not perms.view_channel or not perms.send_messages:
                        raise ValueError('후원 공지방 권한이 없습니다.')
                except (ValueError, discord.HTTPException):
                    await interaction.followup.send('후원 공지방 등록과 봇 권한을 확인해 주세요. 기록은 저장되지 않았습니다.', ephemeral=True)
                    return
            if not feature.store.record(interaction.id, 유저.id, 금액, interaction.guild.id, interaction.user.id):
                await interaction.followup.send('이미 처리한 후원 요청입니다. 중복 합산하지 않았습니다.', ephemeral=True)
                return
            problems = await feature.sync_all_rank_roles()
            if send_notice:
                try:
                    total = dict(feature.store.totals()).get(유저.id, 0)
                    content = render(config['notice_template'], 유저.id, 금액, usermoney=total)
                    ping_everyone = 금액 >= 30_000
                    if ping_everyone:
                        content = '|| @everyone ||\n' + content
                    await channel.send(content,
                        allowed_mentions=discord.AllowedMentions(users=[유저], roles=False, everyone=ping_everyone))
                except discord.HTTPException:
                    problems.append('후원 공지 전송 실패')
            for guild_id in feature.store.ranking_guilds():
                try:
                    await feature.update_ranking(guild_id)
                except (ValueError, discord.HTTPException):
                    problems.append(f'랭킹 갱신 실패 (서버 {guild_id})')
            result = f'{유저.mention}님의 {금액}원 후원을 저장했습니다.'
            if not send_notice:
                result += '\n이번 후원은 1만 원 미만이므로 기록방 공지는 생략했습니다.'
            if problems:
                result += '\n' + '\n'.join(problems[:10]) + '\n기록은 이미 반영되었습니다. 같은 후원을 다시 기록하면 중복 합산됩니다. 랭킹은 `/설정패널`의 후원 메뉴에서 저장값 다시 반영으로 갱신할 수 있습니다.'
            await interaction.followup.send(result, ephemeral=True, allowed_mentions=discord.AllowedMentions.none())

    @bot.tree.command(name='후원목록', description='봇 전체 누적 후원금액 순으로 20명씩 확인합니다.')
    @app_commands.guild_only()
    async def donation_list(interaction: discord.Interaction):
        view = DonationList(interaction.user.id, feature.store.totals())
        await interaction.response.send_message(embed=view.embed(), view=view, ephemeral=True, allowed_mentions=discord.AllowedMentions.none())

    async def correct_record(interaction, user, amount=None):
        if not await feature.manager_check(interaction):
            return
        await interaction.response.defer(ephemeral=True)
        async with feature.lock:
            try:
                remaining = feature.store.correct(interaction.id, user.id, interaction.user.id, amount)
            except ValueError as error:
                await interaction.followup.send(str(error), ephemeral=True)
                return
            if remaining is None:
                await interaction.followup.send('이미 처리한 요청입니다. 중복 처리하지 않았습니다.', ephemeral=True)
                return
            result = (f'{user.mention}님의 봇 전체 후원 기록을 삭제했습니다.' if amount is None
                      else f'{user.mention}님의 후원금액에서 {amount}원을 차감했습니다. 남은 누적 금액: {remaining}원')
            failures = 0
            for guild_id in feature.store.ranking_guilds():
                try:
                    await feature.update_ranking(guild_id)
                except (ValueError, discord.HTTPException):
                    failures += 1
            if failures:
                result += f'\n기록은 반영되었지만 {failures}개 서버의 랭킹 갱신에 실패했습니다. 같은 요청을 새로 실행하지 말고 `/설정패널`의 후원 메뉴에서 저장값 다시 반영으로 갱신해 주세요.'
            role_problems = await feature.sync_all_rank_roles()
            if role_problems:
                result += '\n' + '\n'.join(role_problems[:10])
            await interaction.followup.send(result, ephemeral=True, allowed_mentions=discord.AllowedMentions.none())

    @bot.tree.command(name='후원기록차감', description='봇 소유자·등록 관리자: 지정한 유저의 전체 누적 후원금액을 차감합니다.')
    @app_commands.guild_only()
    async def deduct_record(interaction: discord.Interaction, 유저: discord.User, 금액: app_commands.Range[int, 1, 10**12]):
        await correct_record(interaction, 유저, 금액)

    @bot.tree.command(name='후원기록삭제', description='봇 소유자·등록 관리자: 지정한 유저의 봇 전체 후원 기록을 삭제합니다.')
    @app_commands.guild_only()
    async def delete_record(interaction: discord.Interaction, 유저: discord.User):
        await correct_record(interaction, 유저)

    return feature
