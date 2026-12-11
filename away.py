import asyncio
import logging
import time
from dataclasses import dataclass

import discord
from discord import app_commands
from discord.ext import tasks
from activity import format_activity_time

LOG = logging.getLogger(__name__)
END_TEXT = '외활이 끝났습니다! 다시 서버로 돌아오세요!'
START_TEXT = '외활이 허락되었습니다! 지금부터 시간이 지나갑니다.'
ACTIVITY_TO_AWAY_RATIO = 5


@dataclass(frozen=True)
class TimeBalance:
    activity_seconds: float
    usable_seconds: float
    away_credit_seconds: float
    ratio: float = ACTIVITY_TO_AWAY_RATIO

    @property
    def away_seconds(self):
        return self.usable_seconds / self.ratio + self.away_credit_seconds

    @property
    def available_hours(self):
        return int(self.available_seconds // 3600)

    @property
    def available_seconds(self):
        return max(0, self.away_seconds)


class AwayStore:
    def __init__(self, db):
        self.db = db
        with db:
            db.executescript('''
                CREATE TABLE IF NOT EXISTS away_settings (
                    guild_id INTEGER PRIMARY KEY, channel_id INTEGER NOT NULL);
                CREATE TABLE IF NOT EXISTS away_hour_adjustments (
                    guild_id INTEGER NOT NULL, user_id INTEGER NOT NULL, hours INTEGER NOT NULL,
                    PRIMARY KEY(guild_id,user_id));
                CREATE TABLE IF NOT EXISTS away_time_adjustments (
                    guild_id INTEGER NOT NULL, user_id INTEGER NOT NULL, seconds REAL NOT NULL,
                    PRIMARY KEY(guild_id,user_id));
                CREATE TABLE IF NOT EXISTS usable_activity_adjustments (
                    guild_id INTEGER NOT NULL, user_id INTEGER NOT NULL, seconds REAL NOT NULL,
                    PRIMARY KEY(guild_id,user_id));
                CREATE TABLE IF NOT EXISTS away_requests (
                    id INTEGER PRIMARY KEY, guild_id INTEGER NOT NULL,
                    user_id INTEGER NOT NULL, hours INTEGER NOT NULL CHECK(hours>0),
                    activity_seconds REAL NOT NULL, channel_id INTEGER NOT NULL,
                    status TEXT NOT NULL DEFAULT 'pending', message_id INTEGER,
                    reviewer_id INTEGER, started REAL, ends REAL,
                    start_dm TEXT NOT NULL DEFAULT 'pending',
                    end_dm TEXT NOT NULL DEFAULT 'pending', end_message INTEGER,
                    dirty INTEGER NOT NULL DEFAULT 1, last_call REAL NOT NULL DEFAULT 0,
                    credit_hours_used INTEGER NOT NULL DEFAULT 0,
                    credit_seconds_used REAL NOT NULL DEFAULT 0);
                CREATE UNIQUE INDEX IF NOT EXISTS away_one_open ON away_requests(guild_id,user_id)
                    WHERE status IN ('pending','active');
            ''')
        self._migrate_credit_usage()
        with self.db:
            self.db.execute('CREATE TABLE IF NOT EXISTS away_ratios (guild_id INTEGER PRIMARY KEY, activity_seconds INTEGER NOT NULL DEFAULT 18000 CHECK(activity_seconds>0), away_seconds INTEGER NOT NULL DEFAULT 3600 CHECK(away_seconds>0))')
            columns = {row[1] for row in self.db.execute('PRAGMA table_info(away_requests)')}
            if 'activity_seconds_used' not in columns:
                self.db.execute('ALTER TABLE away_requests ADD COLUMN activity_seconds_used REAL NOT NULL DEFAULT 0')
                self.db.execute("UPDATE away_requests SET activity_seconds_used=MAX(0,hours*3600-credit_hours_used*3600-credit_seconds_used)*5 WHERE status IN ('active','ended')")

    def _migrate_credit_usage(self):
        with self.db:
            self.db.execute('BEGIN IMMEDIATE')
            columns = {row[1] for row in self.db.execute('PRAGMA table_info(away_requests)')}
            if 'credit_seconds_used' not in columns:
                self.db.execute(
                    'ALTER TABLE away_requests ADD COLUMN credit_seconds_used REAL NOT NULL DEFAULT 0'
                )
            if 'credit_hours_used' in columns:
                return
            self.db.execute(
                'ALTER TABLE away_requests ADD COLUMN credit_hours_used INTEGER NOT NULL DEFAULT 0'
            )
                                                                                        
                                                                                            
            self.db.execute('''
                WITH past_usage AS (
                    SELECT r.id, MIN(r.hours, MAX(0, COALESCE(a.hours, 0) + r.hours -
                        SUM(r.hours) OVER (PARTITION BY r.guild_id, r.user_id ORDER BY r.id))) AS credits
                    FROM away_requests AS r
                    LEFT JOIN away_hour_adjustments AS a USING (guild_id, user_id)
                    WHERE r.status IN ('active', 'ended')
                )
                UPDATE away_requests
                SET credit_hours_used = (SELECT credits FROM past_usage WHERE past_usage.id=away_requests.id)
                WHERE status IN ('active', 'ended')
            ''')

    def rows(self, sql, args=()):
        cur = self.db.execute(sql, args)
        names = [col[0] for col in cur.description]
        return [dict(zip(names, row)) for row in cur.fetchall()]

    def get(self, request_id):
        rows = self.rows('SELECT * FROM away_requests WHERE id=?', (request_id,))
        return rows[0] if rows else None

    def update(self, request_id, **values):
        allowed = {'message_id','start_dm','end_dm','end_message','dirty','last_call'}
        if not values or not set(values) <= allowed:
            raise ValueError('Invalid update')
        with self.db:
            self.db.execute('UPDATE away_requests SET '+','.join(f'{k}=?' for k in values)+' WHERE id=?',
                            (*values.values(),request_id))

    def channel(self, guild_id):
        row = self.db.execute('SELECT channel_id FROM away_settings WHERE guild_id=?',(guild_id,)).fetchone()
        return row[0] if row else None

    def configure(self, guild_id, channel_id):
        with self.db:
            self.db.execute('INSERT OR REPLACE INTO away_settings VALUES (?,?)',(guild_id,channel_id))

    def available(self, guild_id, user_id):
        balance = self.balance(guild_id, user_id)
        return balance.available_hours, balance.activity_seconds

    def ratio(self, guild_id):
        row = self.db.execute('SELECT activity_seconds,away_seconds FROM away_ratios WHERE guild_id=?', (guild_id,)).fetchone()
        return row[0] / row[1] if row else ACTIVITY_TO_AWAY_RATIO

    def balance(self, guild_id, user_id):
        key = guild_id, user_id
        row = self.db.execute('SELECT active_seconds FROM activity_totals WHERE guild_id=? AND user_id=?',
                              key).fetchone()
        seconds = row[0] if row else 0
        used, credits_used = self.db.execute(
            """SELECT COALESCE(SUM(activity_seconds_used),0),
                      COALESCE(SUM(credit_hours_used * 3600 + credit_seconds_used),0)
               FROM away_requests WHERE guild_id=? AND user_id=? AND status IN ('active','ended')""",
            key,
        ).fetchone()
        credits = self.db.execute(
            'SELECT hours FROM away_hour_adjustments WHERE guild_id=? AND user_id=?',
            key,
        ).fetchone()
        time_adjustment = self.db.execute(
            'SELECT seconds FROM away_time_adjustments WHERE guild_id=? AND user_id=?', key,
        ).fetchone()
        activity_adjustment = self.db.execute(
            'SELECT seconds FROM usable_activity_adjustments WHERE guild_id=? AND user_id=?',
            key,
        ).fetchone()
        usable = seconds - used
        return TimeBalance(seconds, usable + (activity_adjustment[0] if activity_adjustment else 0),
                           (credits[0] * 3600 if credits else 0)
                           + (time_adjustment[0] if time_adjustment else 0) - credits_used, self.ratio(guild_id))

    def adjust_away_seconds(self, guild_id, user_id, seconds):
        if not seconds:
            raise ValueError('수치에 0이 아닌 정수를 입력해 주세요.')
        with self.db:
            self.db.execute('BEGIN IMMEDIATE')
            balance = self.balance(guild_id, user_id)
            available = max(0, balance.available_seconds + seconds)
            if seconds < 0 and balance.available_seconds == 0:
                return 0
            self.db.execute(
                '''INSERT INTO away_time_adjustments (guild_id, user_id, seconds) VALUES (?, ?, ?)
                   ON CONFLICT(guild_id,user_id) DO UPDATE SET seconds=seconds+excluded.seconds''',
                (guild_id, user_id, available - balance.away_seconds),
            )
        return available

    def adjust_activity_seconds(self, guild_id, user_id, seconds):
        if not seconds:
            raise ValueError('수치에 0이 아닌 정수를 입력해 주세요.')
        with self.db:
            self.db.execute('BEGIN IMMEDIATE')
            balance = self.balance(guild_id, user_id)
            usable = max(0, balance.usable_seconds) + seconds
            if usable < 0:
                raise ValueError('사용 가능 활동시간을 초과하여 감소시킬 수 없습니다.')
            self.db.execute(
                '''INSERT INTO usable_activity_adjustments (guild_id, user_id, seconds) VALUES (?, ?, ?)
                   ON CONFLICT(guild_id,user_id) DO UPDATE SET seconds=seconds+excluded.seconds''',
                (guild_id, user_id, usable - balance.usable_seconds),
            )
            return self.balance(guild_id, user_id)

    def request(self, request_id, guild_id, user_id, hours):
        if not isinstance(hours,int) or not 1 <= hours <= 8760:
            raise ValueError('시간은 1~8760 사이의 정수로 입력해 주세요.')
        with self.db:
            self.db.execute('BEGIN IMMEDIATE')
            existing = self.get(request_id)
            if existing:
                return existing
            if self.db.execute("SELECT 1 FROM away_requests WHERE guild_id=? AND user_id=? AND status IN ('pending','active')",
                               (guild_id,user_id)).fetchone():
                raise ValueError('이미 대기 중이거나 진행 중인 외활이 있습니다.')
            channel = self.channel(guild_id)
            if channel is None:
                raise ValueError('아직 외활요청방이 지정되지 않았습니다.')
            available, seconds = self.available(guild_id,user_id)
            if hours > available:
                raise ValueError(f'활동시간이 부족하여 자동 거절되었습니다. 외활 가능 시간: {available}시간')
            self.db.execute('INSERT INTO away_requests(id,guild_id,user_id,hours,activity_seconds,channel_id) VALUES (?,?,?,?,?,?)',
                            (request_id,guild_id,user_id,hours,seconds,channel))
        return self.get(request_id)

    def decide(self, request_id, reviewer_id, approve, now):
        with self.db:
            self.db.execute('BEGIN IMMEDIATE')
            row = self.get(request_id)
            if row is None or row['status'] != 'pending':
                raise ValueError('이미 처리되었거나 없는 요청입니다.')
            credits = 0
            activity_cost = 0
            if approve:
                balance = self.balance(row['guild_id'], row['user_id'])
                if row['hours'] > balance.available_hours:
                    raise ValueError('현재 외활 가능 시간이 부족합니다. 거절 처리해 주세요.')
                credits = min(row['hours'] * 3600, max(0, balance.away_credit_seconds))
                activity_cost = (row['hours'] * 3600 - credits) * balance.ratio
            self.db.execute('UPDATE away_requests SET status=?,reviewer_id=?,started=?,ends=?,credit_seconds_used=?,activity_seconds_used=?,dirty=1 WHERE id=?',
                            ('active' if approve else 'rejected',reviewer_id,
                             now if approve else None,now+row['hours']*3600 if approve else None,credits,activity_cost,request_id))
        return self.get(request_id)

    def latest_request(self, guild_id, user_id):
        rows = self.rows(
            """SELECT id, hours, status, ends FROM away_requests
               WHERE guild_id=? AND user_id=? ORDER BY id DESC LIMIT 1""",
            (guild_id, user_id),
        )
        return rows[0] if rows else None

    def expire(self, now):
        with self.db:
            self.db.execute("UPDATE away_requests SET status='ended',dirty=1 WHERE status='active' AND ends<=?",(now,))


def request_embed(row):
    status = row['status']
    title = {'pending':'외활 요청','active':'외활 수락','rejected':'외활 거절','ended':'외활 종료'}[status]
    color = 0xF1C40F if status == 'pending' else 0x2ECC71 if status == 'active' else 0xE74C3C
    embed = discord.Embed(title=title,colour=color)
    embed.add_field(name='유저',value=f"<@{row['user_id']}>",inline=False)
    embed.add_field(name='외활 요청시간',value=f"{row['hours']}시간",inline=False)
    embed.add_field(name='활동 시간',value=f"{int(row['activity_seconds']//3600)}시간",inline=False)
    if row['ends']:
        embed.add_field(name='외활 종료 예정',value=f"<t:{int(row['ends'])}:F>",inline=False)
    notes = [f"요청 번호: {row['id']}"]
    if row['start_dm'] == 'blocked':
        notes.append('시작 DM 차단됨 — DM 허용 후 관리자에게 알려 주세요.')
    if row['end_dm'] == 'blocked':
        notes.append('종료 DM 차단됨 — 부르기로 다시 전송할 수 있습니다.')
    embed.set_footer(text=' | '.join(notes))
    return embed


class ReviewView(discord.ui.View):
    def __init__(self, feature):
        super().__init__(timeout=None)
        self.feature = feature

    @discord.ui.button(label='수락',style=discord.ButtonStyle.success,custom_id='gojo:away:approve:v1')
    async def approve(self, interaction, button):
        await self.feature.review(interaction, True)

    @discord.ui.button(label='거절',style=discord.ButtonStyle.danger,custom_id='gojo:away:reject:v1')
    async def reject(self, interaction, button):
        await self.feature.review(interaction, False)


class RecallView(discord.ui.View):
    def __init__(self, feature):
        super().__init__(timeout=None)
        self.feature = feature

    @discord.ui.button(label='부르기',style=discord.ButtonStyle.primary,custom_id='gojo:away:recall:v1')
    async def recall(self, interaction, button):
        await self.feature.recall(interaction)


class AwayFeature:
    def __init__(self, bot):
        self.bot = bot
        self.store = AwayStore(bot.activity_tracker.store.db)
        self.lock = asyncio.Lock()
        bot.add_view(ReviewView(self))
        bot.add_view(RecallView(self))

    def manager(self, interaction):
        return interaction.guild_id is not None and (
            self.bot.away_manager(interaction)
        )

    async def authorize(self, interaction):
        if self.manager(interaction):
            return True
        await interaction.response.send_message(
            '서버장·총관리자·단속팀장·단속팀 또는 소유자만 처리할 수 있습니다.',
            ephemeral=True,
        )
        return False

    async def dm(self, row, text):
        user = self.bot.get_user(row['user_id']) or await self.bot.fetch_user(row['user_id'])
        await user.send(f"<@{row['user_id']}>\n{text}",
                        allowed_mentions=discord.AllowedMentions(users=[discord.Object(id=row['user_id'])]))

    async def request(self, interaction, hours):
        await interaction.response.defer(ephemeral=True)
        async with self.lock:
            await self.bot.activity_tracker.reconcile()
            try:
                row = self.store.request(interaction.id,interaction.guild_id,interaction.user.id,hours)
            except ValueError as error:
                await interaction.followup.send(embed=discord.Embed(description=str(error),colour=0xE74C3C),ephemeral=True)
                return
            try:
                await self.deliver(row)
                text = '외활 요청을 보냈습니다. 승인되면 DM으로 알려드릴게요.'
            except discord.HTTPException:
                LOG.exception('외활 요청 게시 실패: %s', row['id'])
                text = '요청은 저장했지만 요청방에 보내지 못했습니다. 채널 권한을 확인하면 자동 재시도합니다.'
        await interaction.followup.send(text,ephemeral=True)

    async def review(self, interaction, approve):
        if not await self.authorize(interaction):
            return
        await interaction.response.defer(ephemeral=True)
        async with self.lock:
            rows = self.store.rows('SELECT * FROM away_requests WHERE message_id=? AND guild_id=?',
                                   (interaction.message.id,interaction.guild_id))
            try:
                if not rows:
                    raise ValueError('요청을 찾을 수 없습니다.')
                await self.bot.activity_tracker.reconcile()
                row = self.store.decide(rows[0]['id'],interaction.user.id,approve,time.time())
            except ValueError as error:
                await interaction.followup.send(str(error),ephemeral=True)
                return
            try:
                await self.deliver(row)
                result = '수락했습니다. 승인 시점부터 시간이 계산됩니다.' if approve else '거절했습니다.'
                if self.store.get(row['id'])['start_dm'] == 'blocked':
                    result += ' 유저가 DM을 차단하여 시작 안내를 보내지 못했습니다.'
            except discord.HTTPException:
                LOG.exception('외활 처리 알림 실패: %s',row['id'])
                result = '처리는 저장됐지만 일부 알림 전송에 실패했습니다. 자동 재시도합니다.'
        await interaction.followup.send(result,ephemeral=True)

    async def deliver(self, row):
        rid = row['id']
                                                                                       
        if row['status'] == 'active' and row['start_dm'] == 'pending':
            try:
                await self.dm(row,START_TEXT)
                self.store.update(rid,start_dm='sent',dirty=1)
            except (discord.Forbidden,discord.NotFound):
                self.store.update(rid,start_dm='blocked',dirty=1)
            except discord.HTTPException:
                LOG.warning('시작 DM 전송 실패, 재시도 예정: %s', rid)
        if row['status'] == 'ended' and row['end_dm'] == 'pending':
            try:
                await self.dm(row,END_TEXT)
                self.store.update(rid,end_dm='sent',dirty=1)
            except (discord.Forbidden,discord.NotFound):
                self.store.update(rid,end_dm='blocked',dirty=1)
            except discord.HTTPException:
                LOG.warning('종료 DM 전송 실패, 재시도 예정: %s', rid)
        row = self.store.get(rid)
        channel = self.bot.get_channel(row['channel_id']) or await self.bot.fetch_channel(row['channel_id'])
        if channel.guild.id != row['guild_id']:
            raise RuntimeError('Request channel guild mismatch')
        if row['dirty']:
            view = ReviewView(self) if row['status'] == 'pending' else None
            if row['message_id']:
                try:
                    await channel.get_partial_message(row['message_id']).edit(embed=request_embed(row),view=view)
                except discord.NotFound:
                    self.store.update(rid,message_id=None)
                    row['message_id'] = None
            if not row['message_id']:
                msg = await channel.send(embed=request_embed(row),view=view,allowed_mentions=discord.AllowedMentions.none())
                self.store.update(rid,message_id=msg.id)
            self.store.update(rid,dirty=0)
        if row['status'] == 'ended' and row['end_message'] is None:
            embed = discord.Embed(title='외활 종료',description=f"<@{row['user_id']}>\n\n외활이 종료되었습니다!",colour=0xE74C3C)
            if row['end_dm'] == 'blocked':
                embed.set_footer(text='종료 DM 전송 실패: DM 허용 후 부르기를 눌러 주세요.')
            msg = await channel.send(embed=embed,view=RecallView(self),allowed_mentions=discord.AllowedMentions.none())
            self.store.update(rid,end_message=msg.id)

    async def recall(self, interaction):
        if not await self.authorize(interaction):
            return
        await interaction.response.defer(ephemeral=True)
        async with self.lock:
            rows = self.store.rows("SELECT * FROM away_requests WHERE end_message=? AND guild_id=? AND status='ended'",
                                   (interaction.message.id,interaction.guild_id))
            if not rows:
                await interaction.followup.send('종료된 요청을 찾을 수 없습니다.',ephemeral=True)
                return
            row = rows[0]
            if time.time()-row['last_call'] < 60:
                await interaction.followup.send('부르기는 1분에 한 번 사용할 수 있습니다.',ephemeral=True)
                return
            self.store.update(row['id'],last_call=time.time())
            try:
                await self.dm(row,END_TEXT)
                self.store.update(row['id'],end_dm='sent',dirty=1)
                result = '유저를 멘션하여 종료 DM을 다시 보냈습니다.'
            except discord.HTTPException:
                result = 'DM 전송에 실패했습니다. 유저의 DM 허용 여부를 확인해 주세요.'
            await interaction.followup.send(result,ephemeral=True)

    @tasks.loop(seconds=30)
    async def worker(self):
        async with self.lock:
            self.store.expire(time.time())
            rows = self.store.rows("""SELECT * FROM away_requests WHERE dirty=1
                OR (status='active' AND start_dm='pending')
                OR (status='ended' AND (end_dm='pending' OR end_message IS NULL))""")
            for row in rows:
                try:
                    await self.deliver(row)
                except Exception:
                    LOG.exception('외활 알림 재시도 실패: %s',row['id'])

    @worker.before_loop
    async def before_worker(self):
        await self.bot.wait_until_ready()

    def start(self):
        if not self.worker.is_running():
            self.worker.start()

    def close(self):
        self.worker.cancel()


def register(bot):
    @bot.tree.command(name='외활요청',description='활동시간 5시간당 외활 1시간을 요청합니다.')
    @app_commands.guild_only()
    @app_commands.describe(외활시간='요청할 외활 시간 (정수 시간)')
    async def request(interaction: discord.Interaction, 외활시간: app_commands.Range[int,1,8760]):
        if not await bot.away_authorize(interaction, public=True):
            return
        await bot.away.request(interaction,외활시간)

    @bot.tree.command(name='외활확인', description='최근 외활 신청 시간, 현재 상태와 외활권 보유 여부를 확인합니다.')
    @app_commands.guild_only()
    @app_commands.describe(유저='확인할 서버원. 생략하면 본인을 확인합니다.')
    async def check_status(interaction: discord.Interaction, 유저: discord.Member | None = None):
        if not await bot.away_authorize(interaction, review=True):
            return
        member = 유저 if 유저 is not None else interaction.user
        request = bot.away.store.latest_request(interaction.guild_id, member.id)
        approved = False
        requested = '신청 내역 없음'
        state = '신청 내역 없음'
        if request is not None:
            requested_at = discord.utils.snowflake_time(request['id'])
            requested = f"{request['hours']}시간 · {discord.utils.format_dt(requested_at, 'F')}"
            status = request['status']
            if status == 'active':
                remaining = request['ends'] - time.time()
                approved = remaining > 0
                state = f'진행 중 · {format_activity_time(remaining)} 남음' if approved else '외활 종료'
            else:
                state = {'pending': '승인 대기', 'rejected': '신청 거절', 'ended': '외활 종료'}[status]
        permit = bot.profile_store.permit(interaction.guild_id, member.id)
        embed = discord.Embed(colour=0x2ECC71 if approved else 0xE74C3C)
        embed.set_author(name=member.display_name, icon_url=member.display_avatar.url)
        embed.add_field(name='외활여부', value='O' if approved else 'X', inline=False)
        embed.add_field(name='외활신청시간', value=requested, inline=False)
        embed.add_field(name='현재 상태', value=state, inline=False)
        embed.add_field(name='외활권여부', value='O' if permit else 'X', inline=False)
        await interaction.response.send_message(
            embed=embed, ephemeral=True, allowed_mentions=discord.AllowedMentions.none(),
        )
