import inspect

import discord
from discord import app_commands

from activity import ActivityTracker, format_activity_time
from away import AwayFeature, AwayStore, register
from role_access import ProfileStore


def install(bot, ns):
    bot.activity_tracker = ActivityTracker(bot, ns['database'])
    bot.profile_store = ProfileStore(bot.activity_tracker.store.db)
    AwayStore(bot.activity_tracker.store.db)
    bot.away = None

    def staff(interaction):
        return interaction.guild is not None and not ns['is_suspended'](interaction.user.id) and (
            ns['can_use_notice_admin'](interaction)
            or bot.profile_store.has_role_category(interaction.guild.id, interaction.user.roles, ('단속팀장', '단속팀'))
        )

    bot.away_manager = staff
    ns['deputy_feature'].allows = lambda interaction: staff(interaction)

    async def authorize(interaction, public=False, review=False):
        allowed = interaction.guild is not None and not interaction.user.bot and not ns['is_suspended'](interaction.user.id)
        if allowed and not public:
            allowed = staff(interaction) if review else ns['can_use_notice_admin'](interaction)
        if allowed:
            return True
        await interaction.response.send_message('현재 이 기능을 사용할 권한이 없습니다.', ephemeral=True)
        return False

    bot.away_authorize = authorize
    original_setup = bot.setup_hook

    async def setup():
        bot.away = AwayFeature(bot)
        await original_setup()

    bot.setup_hook = setup

    def chain(name, callback):
        previous = getattr(bot, name, None)

        async def event(*args):
            result = callback(*args)
            if inspect.isawaitable(result):
                await result
            if previous is not None:
                await previous(*args)

        setattr(bot, name, event)

    async def ready():
        await bot.activity_tracker.ready()
        if bot.away is not None:
            bot.away.start()

    chain('on_ready', ready)
    chain('on_resumed', ready)
    chain('on_disconnect', lambda: bot.activity_tracker.disconnect())
    chain('on_voice_state_update', lambda *args: bot.activity_tracker.reconcile())
    chain('on_message', bot.activity_tracker.message)
    original_close = bot.close
    closed = False

    async def close():
        nonlocal closed
        if not closed:
            closed = True
            if bot.away is not None:
                bot.away.close()
            bot.activity_tracker.close()
        await original_close()

    bot.close = close
    register(bot)
    units = [app_commands.Choice(name='시간', value=3600), app_commands.Choice(name='분', value=60)]

    @bot.tree.command(name='외활시간추가감소', description='·')
    @app_commands.guild_only()
    @app_commands.choices(단위=units)
    async def adjust_away(interaction: discord.Interaction, 유저: discord.Member, 수치: int, 단위: app_commands.Choice[int]):
        if not await authorize(interaction):
            return
        await interaction.response.defer(ephemeral=True)
        bot.activity_tracker.reconcile()
        try:
            seconds = bot.away.store.adjust_away_seconds(interaction.guild_id, 유저.id, 수치 * 단위.value)
            result = f'{유저.mention} 외활 가능 시간: {format_activity_time(seconds)}'
        except ValueError as error:
            result = str(error)
        await interaction.followup.send(result, ephemeral=True, allowed_mentions=discord.AllowedMentions.none())

    @bot.tree.command(name='활동시간추가감소', description='·')
    @app_commands.guild_only()
    @app_commands.choices(단위=units)
    async def adjust_activity(interaction: discord.Interaction, 유저: discord.Member, 수치: int, 단위: app_commands.Choice[int]):
        if not await authorize(interaction):
            return
        await interaction.response.defer(ephemeral=True)
        bot.activity_tracker.reconcile()
        try:
            balance = bot.away.store.adjust_activity_seconds(interaction.guild_id, 유저.id, 수치 * 단위.value)
            result = f'{유저.mention} 사용 가능 활동시간: {format_activity_time(balance.usable_seconds)} · 외활 가능: {format_activity_time(balance.available_seconds)}'
        except ValueError as error:
            result = str(error)
        await interaction.followup.send(result, ephemeral=True, allowed_mentions=discord.AllowedMentions.none())

    permits = app_commands.Group(name='외활권', description='·')

    async def permit(interaction, member, granting):
        if not await authorize(interaction):
            return
        bot.profile_store.set_permit(interaction.guild_id, member.id, granting)
        await interaction.response.send_message(f'{member.mention} 외활권을 ' + ('부여했습니다.' if granting else '회수했습니다.'), ephemeral=True, allowed_mentions=discord.AllowedMentions.none())

    @permits.command(name='부여', description='·')
    @app_commands.guild_only()
    async def grant(interaction: discord.Interaction, 유저: discord.Member):
        await permit(interaction, 유저, True)

    @permits.command(name='회수', description='·')
    @app_commands.guild_only()
    async def revoke(interaction: discord.Interaction, 유저: discord.Member):
        await permit(interaction, 유저, False)

    bot.tree.add_command(permits)

    @bot.tree.command(name='정보', description='·')
    @app_commands.guild_only()
    async def info(interaction: discord.Interaction):
        if not await authorize(interaction, public=True):
            return
        bot.activity_tracker.reconcile()
        balance = bot.away.store.balance(interaction.guild_id, interaction.user.id)
        category = bot.profile_store.category(interaction.guild_id, interaction.user.roles)
        embed = discord.Embed(title=interaction.user.display_name, colour=discord.Colour.blurple())
        embed.set_thumbnail(url=interaction.user.display_avatar.url)
        embed.add_field(name='분류', value=category)
        embed.add_field(name='활동시간', value=format_activity_time(balance.activity_seconds))
        embed.add_field(name='사용 가능 활동시간', value=format_activity_time(balance.usable_seconds))
        embed.add_field(name='외활 가능 시간', value=format_activity_time(balance.available_seconds))
        embed.add_field(name='외활권', value='O' if bot.profile_store.permit(interaction.guild_id, interaction.user.id) else 'X')
        await interaction.response.send_message(embed=embed, ephemeral=True, allowed_mentions=discord.AllowedMentions.none())

