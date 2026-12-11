import asyncio
import io
import logging
import time
from datetime import timedelta, timezone
from functools import lru_cache
from pathlib import Path

import discord
from discord import app_commands
from PIL import Image, ImageChops, ImageColor, ImageDraw, ImageFont, ImageOps
from activity import format_activity_time
from activity_stats import PERIODS
from role_access import CATEGORIES

ASSETS = Path(__file__).resolve().parent / 'assets'
SIZE = (1000, 710)
PHOTO_FRAME = (34, 36, 148, 150)
PHOTO_SIZE = (96, 96)
KST = timezone(timedelta(hours=9))
COLORS = {
    '서버장': '#8bc3df', '총관리자': '#101116',
    '단속팀장': '#701c29', '단속팀': '#c73441',
    '홍보팀장': '#462567', '홍보팀': '#884fc2',
    '활동팀장': '#8c6718', '활동팀': '#f1cf48',
    '뉴관팀장': '#487023', '뉴관팀': '#b7db66',
    '서버원': '#b9c4d1',
}


@lru_cache(maxsize=12)
def background(category):
    filename = 'profile_member_silver.jpg' if category == '서버원' else 'profile_background.jpg'
    with Image.open(ASSETS / filename) as source:
        base = ImageOps.fit(source.convert('RGB'), SIZE, method=Image.Resampling.LANCZOS)
    if category in ('서버장', '서버원'):
        return base
    red, green, blue = base.split()
    smoke = ImageChops.darker(ImageChops.darker(red, green), blue)
    smoke = smoke.point([round(255 * max(0, min(1, (value - 70) / 185))**2.4)
                         for value in range(256)])
    color = COLORS.get(category, COLORS['서버원'])
    return ImageOps.colorize(smoke, color, '#ffffff')


def font(size):
    return ImageFont.truetype(str(ASSETS / 'NanumGothic-Regular.ttf'),size)


def draw_fit(draw, text, box, size, color, align='left', *, bold=False):
    text = ' '.join(str(text).split())
    left,top,right,bottom = box
    chosen = font(size)
    while size > 18 and draw.textlength(text,font=chosen) > right-left:
        size -= 1
        chosen = font(size)
    while text and draw.textlength(text,font=chosen) > right-left:
        text = text[:-2] + '…'
    width = draw.textlength(text,font=chosen)
    x = {'left': left, 'right': right-width, 'center': (left+right-width)/2}[align]
    draw.text((x,(top+bottom)/2),text,font=chosen,fill=color,anchor='lm',stroke_width=int(bold))


def role_palette(category):
    color = ImageColor.getrgb(COLORS.get(category, COLORS['서버원']))
    if category == '서버원':
        return '#40516a', '#f1f5fc', '#8294ab'
    targets = ((24,28,37), (244,247,255), (200,209,229))
    weights = (0.70, 0.76, 0.46)
    return tuple(tuple(round(a * (1 - weight) + b * weight) for a,b in zip(color,target))
                 for target,weight in zip(targets,weights))


def format_profile_date(value):
    if value is None:
        return '확인할 수 없음'
    date = value.astimezone(KST)
    return f'{date.year}년 {date.month}월 {date.day}일'


def render_card(avatar, nickname, server_name, category, summary, available_seconds,
                *, created_at, joined_at):
    canvas = background(category).copy()
    panel, accent, edge = role_palette(category)
    white, muted = '#f5f8ff', '#d1daea'
    light_background = category in ('서버장', '서버원', '활동팀', '뉴관팀')
    ink = '#15243c' if light_background else white
    secondary = '#213d57' if light_background else accent
    draw = ImageDraw.Draw(canvas)
    draw.rounded_rectangle(PHOTO_FRAME, radius=20, fill=panel, outline=accent, width=2)
    with Image.open(io.BytesIO(avatar)) as source:
        photo = ImageOps.contain(source.convert('RGBA'), PHOTO_SIZE, method=Image.Resampling.LANCZOS)
    left, top, right, bottom = PHOTO_FRAME
    position = ((left + right - photo.width + 1) // 2, (top + bottom - photo.height + 1) // 2)
    canvas.paste(photo, position, photo.getchannel('A'))

    draw_fit(draw, nickname, (170,44,502,89), 39, ink, bold=True)
    draw_fit(draw, server_name, (172,104,502,142), 26, secondary)
    for left, right, label, date in ((528,746,'계정 생성일',created_at), (765,966,'서버 가입일',joined_at)):
        draw_fit(draw, label, (left,55,right,82), 22, secondary)
        draw_fit(draw, format_profile_date(date), (left,95,right,127), 23, ink, bold=True)

    def row(left, right, y, label, value, value_size):
        split = left + (right-left)*46//100
        draw_fit(draw, label, (left,y,split-8,y+34), 23, muted)
        draw_fit(draw, value, (split,y,right,y+34), value_size, white, 'right', bold=True)

    draw.rounded_rectangle((34,176,966,399), radius=21, fill=panel, outline=edge, width=2)
    draw_fit(draw, '종합', (58,193,942,230), 30, accent, 'center', bold=True)
    draw.line((58,244,942,244), fill=edge)
    draw.line((58,319,942,319), fill=edge)
    draw.line((500,328,500,380), fill=edge)
    row(58, 942, 269, '외활 가능 시간', format_activity_time(available_seconds), 28)
    row(58, 476, 337, '누적 채팅', f'{summary.messages:,}회', 28)
    row(524, 941, 337, '누적 음성', format_activity_time(summary.voice_seconds), 28)

    for left, right, title, values in (
        (34,488,'채팅 활동', (f'{count:,}회' for count in summary.recent_messages)),
        (512,966,'음성 활동', (format_activity_time(duration) for duration in summary.recent_voice)),
    ):
        draw.rounded_rectangle((left,421,right,676), radius=21, fill=panel, outline=edge, width=2)
        draw_fit(draw, title, (left+24,437,right-24,476), 29, accent, 'center', bold=True)
        draw.line((left+24,491,right-24,491), fill=edge)
        for index, (days, value) in enumerate(zip(PERIODS, values)):
            row(left+24, right-24, 504 + index*49, f'최근 {days}일', value, 25)
    output = io.BytesIO()
    canvas.save(output,format='PNG',optimize=True)
    return output.getvalue()


def target_for(interaction, selected):
    return selected if selected is not None else interaction.user


def register(bot):
    render_lock = asyncio.Semaphore(2)

    @bot.tree.command(name='정보',description='선택한 유저의 정보 카드. 생략하면 내 정보를 표시합니다.')
    @app_commands.guild_only()
    @app_commands.describe(유저='정보를 확인할 서버원 (생략하면 본인)')
    @app_commands.checks.cooldown(1,5,key=lambda i:(i.guild_id,i.user.id))
    async def info(interaction: discord.Interaction, 유저: discord.Member | None = None):
        if not await bot.away_authorize(interaction, public=True):
            return
        await interaction.response.defer(thinking=True)
        target = target_for(interaction,유저)
        try:
            member = await interaction.guild.fetch_member(target.id)
            await bot.activity_tracker.reconcile()
            db = bot.profile_store
            category = db.category(interaction.guild_id,member.roles)
            balance = bot.away.store.balance(interaction.guild_id,member.id)
            summary = bot.activity_tracker.stats.summary(interaction.guild_id, member.id, time.time())
            avatar = await member.display_avatar.with_static_format('png').with_size(1024).read()
            async with render_lock:
                card = await asyncio.to_thread(render_card,avatar,member.display_name,
                    interaction.guild.name,category,summary,balance.available_seconds,
                    created_at=member.created_at,joined_at=member.joined_at)
            await interaction.followup.send(file=discord.File(io.BytesIO(card),filename=f'profile-{member.id}.png'),
                allowed_mentions=discord.AllowedMentions.none())
        except discord.NotFound:
            await interaction.followup.send('현재 서버에서 해당 유저를 찾을 수 없습니다.',ephemeral=True)
        except (discord.HTTPException,OSError,ValueError):
            logging.getLogger(__name__).exception('정보 카드 생성 실패')
            await interaction.followup.send('정보 카드를 만들지 못했습니다. 잠시 후 다시 시도해 주세요.',ephemeral=True)

    @info.error
    async def info_error(interaction, error):
        if isinstance(error,app_commands.CommandOnCooldown):
            await interaction.response.send_message('정보 조회는 5초에 한 번 사용할 수 있습니다.',ephemeral=True)
        else:
            raise error
