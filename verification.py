import asyncio
import logging
from contextlib import closing

import discord
from discord import app_commands


LOG = logging.getLogger(__name__)
ROLE_KEYS = ('member_role', 'family_role', 'newface_role', 'adult_role', 'minor_role', 'male_role', 'female_role')


class Verification:
    def __init__(self, bot, panel_feature):
        self.bot, self.panel_feature = bot, panel_feature
        self.database = panel_feature.ns['database']
        self.locks = {}
        with closing(self.database()) as db, db:
            db.execute('CREATE TABLE IF NOT EXISTS verification_completions (guild_id INTEGER NOT NULL, user_id INTEGER NOT NULL, completed_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP, welcome_status TEXT NOT NULL, welcome_message INTEGER, PRIMARY KEY(guild_id,user_id))')

    def settings(self, guild_id):
        with closing(self.database()) as db:
            cursor = db.execute('SELECT * FROM verification_settings WHERE guild_id=?', (guild_id,))
            row = cursor.fetchone()
            return dict(zip([c[0] for c in cursor.description], row)) if row else {}

    def allowed(self, interaction):
        return interaction.guild is not None and not interaction.user.bot and not self.panel_feature.ns['is_suspended'](interaction.user.id)

    def check_roles(self, member, config):
        configured = {config[key] for key in ROLE_KEYS if config.get(key)}
        if configured.intersection(role.id for role in member.roles):
            raise ValueError('이미 인증 관련 역할을 보유하고 있어 인증을 사용할 수 없습니다. 변경이 필요하면 관리자에게 요청해 주세요.')

    async def complete(self, interaction, age, gender):
        if age not in ('adult', 'minor') or gender not in ('male', 'female'):
            raise ValueError('나이와 성별을 각각 선택해 주세요.')
        if not self.allowed(interaction):
            raise ValueError('현재 인증을 사용할 수 없습니다.')
        guild = interaction.guild
        lock = self.locks.setdefault((guild.id, interaction.user.id), asyncio.Lock())
        async with lock:
            config = self.settings(guild.id)
            if not all(config.get(key) for key in ROLE_KEYS) or not config.get('welcome_channel') or not config.get('welcome'):
                raise ValueError('인증 설정이 완료되지 않았습니다. 관리자에게 역할·메인채팅방·환영 메시지 설정을 요청해 주세요.')
            if len({config[key] for key in ROLE_KEYS}) != len(ROLE_KEYS):
                raise ValueError('인증 역할 7개는 서로 다르게 지정해야 합니다. 관리자에게 설정 확인을 요청해 주세요.')
            channel = guild.get_channel(config['welcome_channel'])
            if not isinstance(channel, discord.TextChannel):
                raise ValueError('지정된 메인채팅방을 찾지 못했습니다. 관리자에게 확인해 주세요.')
            permissions = channel.permissions_for(guild.me)
            if not permissions.view_channel or not permissions.send_messages:
                raise ValueError('봇이 메인채팅방에 환영 메시지를 보낼 권한이 없습니다.')
            roles = {role.id: role for role in await guild.fetch_roles()}
            member = await guild.fetch_member(interaction.user.id)
            self.check_roles(member, config)
            me = await guild.fetch_member(self.bot.user.id)
            if not me.guild_permissions.manage_roles:
                raise ValueError('봇의 역할 관리 권한이 필요합니다.')
            selected = [config[key] for key in ('member_role', 'family_role', 'newface_role', f'{age}_role', f'{gender}_role')]
            opposite = [config['minor_role' if age == 'adult' else 'adult_role'], config['female_role' if gender == 'male' else 'male_role']]
            held = {role.id for role in member.roles}
            remove_ids = [role_id for role_id in opposite if role_id in held]
            for role_id in set(selected + remove_ids):
                role = roles.get(role_id)
                if role is None or role.is_default() or role.managed or role >= me.top_role:
                    raise ValueError('지정한 인증 역할을 봇이 관리할 수 없습니다. 봇의 역할 순서와 인증 설정을 확인해 주세요.')
            if not self.allowed(interaction) or config != self.settings(guild.id):
                raise ValueError('인증 권한 또는 설정이 변경됐습니다. 다시 전송해 주세요.')
            if remove_ids:
                await member.remove_roles(*(roles[rid] for rid in remove_ids), reason='인증: 나이·성별 선택 변경', atomic=True)
            missing = [roles[rid] for rid in selected if rid not in held]
            if missing:
                await member.add_roles(*missing, reason='인증 완료: 공통·나이·성별 역할 지급', atomic=True)
            with closing(self.database()) as db, db:
                first = db.execute("INSERT OR IGNORE INTO verification_completions(guild_id,user_id,welcome_status) VALUES (?,?,'sending')", (guild.id, member.id)).rowcount == 1
            if not first:
                return '인증 역할 5개를 확인·반영했습니다. 이미 인증한 유저이므로 환영 메시지는 다시 보내지 않습니다.'
            from settings_panel import render_verification_welcome
            try:
                message = await channel.send(render_verification_welcome(config['welcome'], member.id), allowed_mentions=discord.AllowedMentions(users=[discord.Object(id=member.id)], roles=False, everyone=False, replied_user=False))
            except discord.HTTPException:
                with closing(self.database()) as db, db:
                    db.execute("UPDATE verification_completions SET welcome_status='failed' WHERE guild_id=? AND user_id=?", (guild.id, member.id))
                LOG.exception('인증 완료 후 환영 메시지 전송 실패')
                return '인증 역할 5개는 부여됐지만 환영 메시지 전송에 실패했습니다. 관리자에게 확인해 주세요.'
            with closing(self.database()) as db, db:
                db.execute("UPDATE verification_completions SET welcome_status='sent',welcome_message=? WHERE guild_id=? AND user_id=?", (message.id, guild.id, member.id))
            return '인증이 완료됐습니다. 역할 5개를 부여하고 메인채팅방에 환영 메시지를 보냈습니다.'


class VerificationPanel(discord.ui.LayoutView):
    def __init__(self, feature, interaction):
        super().__init__(timeout=600)
        self.feature = feature
        self.user_id, self.guild_id = interaction.user.id, interaction.guild_id
        self.age = self.gender = None
        self.closed = self.busy = False
        self.message = None
        self.lock = asyncio.Lock()
        self.build()

    async def interaction_check(self, interaction):
        if self.closed or self.busy or interaction.user.id != self.user_id or interaction.guild_id != self.guild_id or not self.feature.allowed(interaction):
            await interaction.response.send_message('본인의 사용 가능한 인증 패널만 조작할 수 있습니다.', ephemeral=True)
            return False
        return True

    def build(self, result=None):
        self.clear_items()
        box = discord.ui.Container(accent_colour=discord.Colour.blurple())
        box.add_item(discord.ui.TextDisplay('## 인증'))
        if result:
            box.add_item(discord.ui.TextDisplay(result))
        if not self.closed:
            for key, title, choices in (('age', '1. 나이', [('adult', '성인'), ('minor', '미자')]), ('gender', '2. 성별', [('male', '남성'), ('female', '여자')])):
                box.add_item(discord.ui.TextDisplay(f'**{title}**'))
                select = discord.ui.Select(placeholder='선택하세요', options=[discord.SelectOption(label=label, value=value, default=getattr(self, key) == value) for value, label in choices], disabled=self.busy)
                async def select_value(interaction, field=key, item=select):
                    async with self.lock:
                        if not await self.interaction_check(interaction):
                            return
                        setattr(self, field, item.values[0])
                        self.build()
                        await interaction.response.edit_message(view=self, allowed_mentions=discord.AllowedMentions.none())
                select.callback = select_value
                box.add_item(discord.ui.ActionRow(select))
            cancel = discord.ui.Button(label='취소', disabled=self.busy)
            cancel.callback = self.cancel
            submit = discord.ui.Button(label='전송', style=discord.ButtonStyle.primary, disabled=self.busy or not (self.age and self.gender))
            submit.callback = self.submit
            box.add_item(discord.ui.ActionRow(cancel, submit))
        self.add_item(box)

    async def cancel(self, interaction):
        async with self.lock:
            if not await self.interaction_check(interaction):
                return
            self.closed = True
            self.build('취소했습니다. 역할은 변경하지 않았습니다.')
            await interaction.response.edit_message(view=self)
            self.stop()

    async def submit(self, interaction):
        async with self.lock:
            if not await self.interaction_check(interaction):
                return
            if not self.age or not self.gender:
                await interaction.response.send_message('나이와 성별을 모두 선택해 주세요.', ephemeral=True)
                return
            self.busy = True
            await interaction.response.defer(ephemeral=True)
            try:
                async with asyncio.timeout(120):
                    result = await self.feature.complete(interaction, self.age, self.gender)
                self.closed = True
            except ValueError as exc:
                result = str(exc)
            except (discord.HTTPException, TimeoutError):
                result = '인증 처리를 완료하지 못했습니다. 일부 역할은 반영됐을 수 있으니 관리자에게 확인해 주세요.'
                LOG.exception('인증 역할 처리 실패')
            except Exception:
                result = '인증 처리 중 오류가 발생했습니다. 관리자에게 확인해 주세요.'
                LOG.exception('인증 처리 실패')
            finally:
                self.busy = False
            self.build(result)
            await interaction.edit_original_response(view=self, allowed_mentions=discord.AllowedMentions.none())
            if self.closed:
                self.stop()

    async def on_timeout(self):
        if self.busy or self.closed:
            return
        self.closed = True
        self.build('인증 시간이 만료됐습니다. /인증으로 다시 열어 주세요.')
        if self.message:
            try:
                await self.message.edit(view=self)
            except discord.HTTPException:
                pass

    async def on_error(self, interaction, error, item):
        LOG.error('인증 패널 오류', exc_info=error)
        if not interaction.response.is_done():
            await interaction.response.send_message('처리하지 못했습니다. /인증으로 다시 열어 주세요.', ephemeral=True)


def install(bot, panel_feature):
    feature = Verification(bot, panel_feature)

    @bot.tree.command(name='인증', description='·')
    @app_commands.guild_only()
    async def verify(interaction: discord.Interaction):
        if not feature.allowed(interaction):
            await interaction.response.send_message('서버에서 본인 계정으로 인증해 주세요.', ephemeral=True)
            return
        await interaction.response.defer(ephemeral=True)
        try:
            member = await interaction.guild.fetch_member(interaction.user.id)
            feature.check_roles(member, feature.settings(interaction.guild_id))
        except ValueError as exc:
            await interaction.edit_original_response(content=str(exc))
            return
        except discord.HTTPException:
            await interaction.edit_original_response(content='현재 역할을 확인하지 못했습니다. 잠시 후 다시 시도해 주세요.')
            return
        panel = VerificationPanel(feature, interaction)
        await interaction.edit_original_response(view=panel, allowed_mentions=discord.AllowedMentions.none())
        panel.message = await interaction.original_response()

    return feature
