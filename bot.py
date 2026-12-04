import asyncio
import logging
import os
import sqlite3
import time
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path

import discord
from discord import app_commands
from dotenv import load_dotenv



ENVIRONMENT_PATH = Path(__file__).resolve().with_name(".env")
load_dotenv(ENVIRONMENT_PATH)


DATABASE_PATH = Path(os.getenv("DATABASE_PATH", Path(__file__).resolve().with_name("attendance.sqlite3")))
EMBED_LIMIT = 3_700
MENTION_CHUNK_LIMIT = 1_850
NOTICE_CONTENT_LIMIT = 1_800

NOTICE_RESULT_LIMIT = 900
NOTICE_RETRY_COUNT = 5


@dataclass(frozen=True)
class CheckTarget:
    guild_id: int
    channel_id: int
    message_id: int
    emoji: str | None


@dataclass(frozen=True)
class MeetingSettings:
    guild_id: int
    meeting_channel_id: int | None
    log_channel_id: int | None
    notice_channel_id: int | None
    reason_channel_id: int | None


def database() -> sqlite3.Connection:
    connection = sqlite3.connect(DATABASE_PATH)
    connection.execute(
        """
        CREATE TABLE IF NOT EXISTS check_targets (
            guild_id INTEGER PRIMARY KEY,
            channel_id INTEGER NOT NULL,
            message_id INTEGER NOT NULL,
            emoji TEXT
        )
        """
    )
    connection.execute(
        """
        CREATE TABLE IF NOT EXISTS notice_exemptions (
            guild_id INTEGER NOT NULL,
            user_id INTEGER NOT NULL,
            PRIMARY KEY (guild_id, user_id)
        )
        """
    )
    connection.execute(
        """
        CREATE TABLE IF NOT EXISTS bot_administrators (
            guild_id INTEGER NOT NULL,
            user_id INTEGER NOT NULL,
            PRIMARY KEY (guild_id, user_id)
        )
        """
    )
    connection.execute(
        """
        CREATE TABLE IF NOT EXISTS meeting_settings (
            guild_id INTEGER PRIMARY KEY,
            meeting_channel_id INTEGER,
            log_channel_id INTEGER,
            notice_channel_id INTEGER,
            reason_channel_id INTEGER
        )
        """
    )
    connection.execute(
        """
        CREATE TABLE IF NOT EXISTS absence_requests (
            request_id INTEGER PRIMARY KEY AUTOINCREMENT,
            guild_id INTEGER NOT NULL,
            user_id INTEGER NOT NULL,
            reason TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'pending',
            reason_channel_id INTEGER,
            message_id INTEGER
        )
        """
    )
    connection.execute(
        """
        CREATE TABLE IF NOT EXISTS approved_absences (
            guild_id INTEGER NOT NULL,
            user_id INTEGER NOT NULL,
            reason TEXT NOT NULL,
            approved_by INTEGER NOT NULL,
            PRIMARY KEY (guild_id, user_id)
        )
        """
    )
    connection.execute(
        "CREATE TABLE IF NOT EXISTS meeting_status ("
        "guild_id INTEGER PRIMARY KEY, phase TEXT NOT NULL, end_message_id INTEGER)"
    )
    connection.execute("CREATE TABLE IF NOT EXISTS global_exemptions (user_id INTEGER PRIMARY KEY)")
    connection.execute("CREATE TABLE IF NOT EXISTS schema_migrations (name TEXT PRIMARY KEY)")
    if connection.execute("SELECT 1 FROM schema_migrations WHERE name = 'global_exemptions'").fetchone() is None:
        connection.execute("INSERT OR IGNORE INTO global_exemptions SELECT DISTINCT user_id FROM notice_exemptions")
        connection.execute("INSERT INTO schema_migrations VALUES ('global_exemptions')")
    connection.execute("CREATE TABLE IF NOT EXISTS global_administrators (user_id INTEGER PRIMARY KEY)")
    if connection.execute("SELECT 1 FROM schema_migrations WHERE name = 'global_administrators'").fetchone() is None:
        connection.execute("INSERT OR IGNORE INTO global_administrators SELECT DISTINCT user_id FROM bot_administrators")
        connection.execute("INSERT INTO schema_migrations VALUES ('global_administrators')")
    connection.commit()
    connection.execute("CREATE TABLE IF NOT EXISTS warning_settings (guild_id INTEGER PRIMARY KEY, role_id INTEGER NOT NULL)")
    connection.execute("CREATE TABLE IF NOT EXISTS warning_snapshots (guild_id INTEGER, message_id INTEGER, user_id INTEGER, done INTEGER NOT NULL DEFAULT 0, PRIMARY KEY(guild_id,message_id,user_id))")
    connection.execute("CREATE TABLE IF NOT EXISTS warning_meetings (guild_id INTEGER, message_id INTEGER, PRIMARY KEY(guild_id,message_id))")
    return connection


def meeting_phase(guild_id: int) -> str:
    with database() as connection:
        row = connection.execute("SELECT phase FROM meeting_status WHERE guild_id = ?", (guild_id,)).fetchone()
    return row[0] if row else "collecting"


def set_meeting_phase(guild_id: int, phase: str, end_message_id: int | None = None) -> None:
    with database() as connection:
        connection.execute(
            "INSERT INTO meeting_status VALUES (?, ?, ?) ON CONFLICT(guild_id) DO UPDATE SET "
            "phase = excluded.phase, end_message_id = excluded.end_message_id",
            (guild_id, phase, end_message_id),
        )


async def open_absence_modal(interaction: discord.Interaction) -> None:
    if interaction.guild is None or meeting_phase(interaction.guild.id) != "collecting":
        await interaction.response.send_message("불참 사유 신청이 마감되었습니다.", ephemeral=True)
        return
    await interaction.response.send_modal(AbsenceReasonModal())


def save_target(target: CheckTarget) -> None:
    with database() as connection:
        connection.execute(
            """
            INSERT INTO check_targets (guild_id, channel_id, message_id, emoji)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(guild_id) DO UPDATE SET
                channel_id = excluded.channel_id,
                message_id = excluded.message_id,
                emoji = excluded.emoji
            """,
            (target.guild_id, target.channel_id, target.message_id, target.emoji),
        )


def get_target(guild_id: int) -> CheckTarget | None:
    with database() as connection:
        row = connection.execute(
            "SELECT guild_id, channel_id, message_id, emoji FROM check_targets WHERE guild_id = ?",
            (guild_id,),
        ).fetchone()
    return CheckTarget(*row) if row else None


def get_meeting_settings(guild_id: int) -> MeetingSettings:
    with database() as connection:
        row = connection.execute(
            """
            SELECT guild_id, meeting_channel_id, log_channel_id, notice_channel_id, reason_channel_id
            FROM meeting_settings WHERE guild_id = ?
            """,
            (guild_id,),
        ).fetchone()
        if row is None:
            connection.execute("INSERT INTO meeting_settings (guild_id) VALUES (?)", (guild_id,))
            return MeetingSettings(guild_id, None, None, None, None)
    return MeetingSettings(*row)


def set_meeting_setting(guild_id: int, column: str, channel_id: int) -> None:
    allowed_columns = {
        "meeting_channel_id",
        "log_channel_id",
        "notice_channel_id",
        "reason_channel_id",
    }
    if column not in allowed_columns:
        raise ValueError("허용되지 않은 설정 항목입니다.")
    get_meeting_settings(guild_id)
    with database() as connection:
        connection.execute(f"UPDATE meeting_settings SET {column} = ? WHERE guild_id = ?", (channel_id, guild_id))


def create_absence_request(guild_id: int, user_id: int, reason: str) -> int:
    with database() as connection:
        cursor = connection.execute(
            "INSERT INTO absence_requests (guild_id, user_id, reason) VALUES (?, ?, ?)",
            (guild_id, user_id, reason),
        )
    return int(cursor.lastrowid)


def set_absence_request_message(request_id: int, channel_id: int, message_id: int) -> None:
    with database() as connection:
        connection.execute(
            "UPDATE absence_requests SET reason_channel_id = ?, message_id = ? WHERE request_id = ?",
            (channel_id, message_id, request_id),
        )


def get_absence_request(request_id: int) -> tuple[int, int, str, str] | None:
    with database() as connection:
        row = connection.execute(
            "SELECT guild_id, user_id, reason, status FROM absence_requests WHERE request_id = ?",
            (request_id,),
        ).fetchone()
    return row


def approve_absence_request(request_id: int, approver_id: int) -> tuple[int, int, str] | None:
    request = get_absence_request(request_id)
    if request is None or request[3] != "pending":
        return None
    guild_id, user_id, reason, _ = request
    with database() as connection:
        connection.execute("UPDATE absence_requests SET status = 'approved' WHERE request_id = ?", (request_id,))
        connection.execute(
            """
            INSERT INTO approved_absences (guild_id, user_id, reason, approved_by)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(guild_id, user_id) DO UPDATE SET
                reason = excluded.reason, approved_by = excluded.approved_by
            """,
            (guild_id, user_id, reason, approver_id),
        )
    return guild_id, user_id, reason


def reject_absence_request(request_id: int) -> tuple[int, int] | None:
    request = get_absence_request(request_id)
    if request is None or request[3] != "pending":
        return None
    with database() as connection:
        connection.execute("DELETE FROM absence_requests WHERE request_id = ?", (request_id,))
    return request[0], request[1]


def get_approved_absence(guild_id: int, user_id: int) -> str | None:
    with database() as connection:
        row = connection.execute(
            "SELECT reason FROM approved_absences WHERE guild_id = ? AND user_id = ?",
            (guild_id, user_id),
        ).fetchone()
    return row[0] if row else None


def get_approved_absences(guild_id: int) -> list[tuple[int, str]]:
    with database() as connection:
        rows = connection.execute(
            "SELECT user_id, reason FROM approved_absences WHERE guild_id = ? ORDER BY user_id",
            (guild_id,),
        ).fetchall()
    return [(int(user_id), str(reason)) for user_id, reason in rows]


def get_absence_roster(guild_id: int) -> list[tuple[int, str]]:
    pass
    roster = dict(get_approved_absences(guild_id))
    for user_id in get_notice_exemptions(guild_id):
        roster.setdefault(user_id, "예외 설정으로 자동 포함된 불참자입니다.")
    return sorted(roster.items())


def reset_absence_data(guild_id: int) -> tuple[int, int]:
    pass
    with database() as connection:
        approved_count = connection.execute(
            "DELETE FROM approved_absences WHERE guild_id = ?", (guild_id,)
        ).rowcount
        request_count = connection.execute(
            "DELETE FROM absence_requests WHERE guild_id = ?", (guild_id,)
        ).rowcount
    return approved_count, request_count


def get_pending_request_message_ids() -> list[tuple[int, int]]:
    with database() as connection:
        rows = connection.execute(
            """
            SELECT request_id, message_id FROM absence_requests
            WHERE status = 'pending' AND message_id IS NOT NULL
            """
        ).fetchall()
    return [(int(request_id), int(message_id)) for request_id, message_id in rows]


def get_exemption_roles(guild_id: int) -> set[int]:
    with closing(database()) as connection, connection:
        connection.execute("CREATE TABLE IF NOT EXISTS role_exemptions (guild_id INTEGER NOT NULL, role_id INTEGER NOT NULL, PRIMARY KEY(guild_id, role_id))")
        return {row[0] for row in connection.execute("SELECT role_id FROM role_exemptions WHERE guild_id=?", (guild_id,))}


def get_notice_exemptions(guild_id: int) -> set[int]:
    with closing(database()) as connection:
        rows = connection.execute(
            "SELECT user_id FROM global_exemptions ORDER BY user_id"
        ).fetchall()
    ids = {row[0] for row in rows}
    guild = bot.get_guild(guild_id)
    if guild is not None:
        role_ids = get_exemption_roles(guild_id)
        ids.update(member.id for member in guild.members if any(role.id in role_ids for role in member.roles))
    return ids


def set_notice_exemption(guild_id: int, user_id: int, is_exempt: bool) -> None:
    with closing(database()) as connection, connection:
        if is_exempt:
            connection.execute(
                "INSERT OR IGNORE INTO global_exemptions (user_id) VALUES (?)",
                (user_id,),
            )
        else:
            connection.execute(
                "DELETE FROM global_exemptions WHERE user_id = ?",
                (user_id,),
            )


def filter_exception_mentions(chunk: str, guild_id: int) -> str:
    exempt_ids = get_notice_exemptions(guild_id)
    return " ".join(token for token in chunk.split() if int(token.strip("<@!>")) not in exempt_ids)


def set_manual_absence(guild_id: int, user_id: int, owner_id: int, adding: bool) -> None:
    with database() as connection:
        
        connection.execute("DELETE FROM absence_requests WHERE guild_id = ? AND user_id = ?", (guild_id, user_id))
        if adding:
            connection.execute(
                "INSERT INTO approved_absences VALUES (?, ?, ?, ?) ON CONFLICT(guild_id, user_id) "
                "DO UPDATE SET reason = excluded.reason, approved_by = excluded.approved_by",
                (guild_id, user_id, "소유주가 직접 등록한 불참자입니다.", owner_id),
            )
        else:
            connection.execute("DELETE FROM approved_absences WHERE guild_id = ? AND user_id = ?", (guild_id, user_id))


def is_bot_administrator(guild_id: int, user_id: int) -> bool:
    pass
    if is_suspended(user_id):
        return False
    with closing(database()) as connection:
        row = connection.execute(
            "SELECT 1 FROM global_administrators WHERE user_id = ?",
            (user_id,),
        ).fetchone()
    return row is not None


def set_bot_administrator(guild_id: int, user_id: int, is_administrator: bool) -> None:
    with closing(database()) as connection, connection:
        if is_administrator:
            connection.execute(
                "INSERT OR IGNORE INTO global_administrators (user_id) VALUES (?)",
                (user_id,),
            )
        else:
            connection.execute(
                "DELETE FROM global_administrators WHERE user_id = ?",
                (user_id,),
            )


def get_bot_administrator_ids(guild_id: int) -> list[int]:
    with closing(database()) as connection:
        rows = connection.execute(
            "SELECT user_id FROM global_administrators ORDER BY user_id",
        ).fetchall()
    return [row[0] for row in rows]


def is_suspended(user_id: int) -> bool:
    feature = globals().get("antiraid_feature")
    return feature is not None and feature.blocked(user_id)


def can_manage(interaction: discord.Interaction) -> bool:
    if is_suspended(interaction.user.id):
        return False
    member = interaction.user
    return isinstance(member, discord.Member) and member.guild_permissions.manage_guild


def can_review_meeting(interaction: discord.Interaction) -> bool:
    if is_suspended(interaction.user.id):
        return False
    return can_manage(interaction) or can_use_notice_admin(interaction) or deputy_feature.allows(interaction)


def can_use_notice_admin(interaction: discord.Interaction) -> bool:
    pass
    if is_suspended(interaction.user.id):
        return False
    return (
        interaction.guild is not None
        and (
            interaction.user.id == bot.application_owner_id
            or interaction.user.id == interaction.guild.owner_id
            or is_bot_administrator(interaction.guild.id, interaction.user.id)
        )
    )


def is_owner(interaction: discord.Interaction) -> bool:
    pass
    return (
        interaction.guild is not None
        and (
            interaction.user.id == bot.application_owner_id
            or interaction.user.id == interaction.guild.owner_id
        )
    )


async def fetch_target_message(bot: discord.Client, target: CheckTarget) -> discord.Message:
    channel = bot.get_channel(target.channel_id)
    if channel is None:
        channel = await bot.fetch_channel(target.channel_id)
    if not isinstance(channel, (discord.TextChannel, discord.Thread, discord.VoiceChannel)):
        raise ValueError("메시지를 조회할 수 있는 서버 채널이 아닙니다.")
    return await channel.fetch_message(target.message_id)


async def get_non_responders(
    bot: discord.Client, guild: discord.Guild, target: CheckTarget
) -> tuple[discord.Message, list[discord.Member], int]:
    meeting_id = get_meeting_settings(guild.id).meeting_channel_id
    if meeting_id is None or not isinstance(guild.get_channel(meeting_id), (discord.VoiceChannel, discord.StageChannel)):
        raise ValueError("먼저 `/설정패널`의 회의 메뉴에서 현재 사용할 회의방을 등록해 주세요.")
    message = await fetch_target_message(bot, target)
    responded_ids: set[int] = set()

    for reaction in message.reactions:
        if target.emoji is not None and str(reaction.emoji) != target.emoji:
            continue
        async for user in reaction.users(limit=None):
            if not user.bot:
                responded_ids.add(user.id)

    members = await get_meeting_members(guild, meeting_id)
    non_responders = [member for member in members if member.id not in responded_ids]
    return message, non_responders, len(members)


def safe_name(member: discord.Member) -> str:
    
    return discord.utils.escape_markdown(discord.utils.escape_mentions(member.display_name))


def make_pages(members: list[discord.Member]) -> list[str]:
    if not members:
        return ["모든 일반 유저가 반응했습니다."]

    pages: list[str] = []
    lines: list[str] = []
    size = 0
    for member in members:
        line = f"• {safe_name(member)} (`{member.name}`)"
        if lines and (len(lines) >= 20 or size + len(line) + 1 > EMBED_LIMIT):
            pages.append("\n".join(lines))
            lines, size = [], 0
        lines.append(line)
        size += len(line) + 1
    if lines:
        pages.append("\n".join(lines))
    return pages


def make_mention_pages(members: list[discord.Member]) -> list[str]:
    pass
    if not members:
        return ["없음"]

    pages: list[str] = []
    mentions: list[str] = []
    size = 0
    for member in members:
        mention = member.mention
        if mentions and size + len(mention) + 1 > NOTICE_RESULT_LIMIT:
            pages.append(" ".join(mentions))
            mentions, size = [], 0
        mentions.append(mention)
        size += len(mention) + 1
    if mentions:
        pages.append(" ".join(mentions))
    return pages


async def send_direct_notice(member: discord.Member, notice: str) -> bool | None:
    pass
    for attempt in range(NOTICE_RETRY_COUNT):
        if member.id in get_notice_exemptions(member.guild.id) or any(r.id in get_exemption_roles(member.guild.id) for r in member.roles):
            return None
        try:
            await member.send(
                notice,
                
                allowed_mentions=discord.AllowedMentions(users=[member], roles=False, everyone=False),
            )
            return True
        except (discord.Forbidden, discord.NotFound):
            
            return False
        except discord.HTTPException as error:
            status = getattr(error, "status", None)
            
            
            should_retry = status == 429 or (isinstance(status, int) and status >= 500)
            if not should_retry or attempt == NOTICE_RETRY_COUNT - 1:
                return False
            await asyncio.sleep(2 ** attempt)
    return False


class ResultView(discord.ui.View):
    def __init__(
        self, bot: discord.Client, owner_id: int, guild: discord.Guild, target: CheckTarget,
        members: list[discord.Member], total_members: int, message: discord.Message,
    ):
        super().__init__(timeout=900)
        self.bot = bot
        self.owner_id = owner_id
        self.guild = guild
        self.target = target
        self.members = members
        self.total_members = total_members
        self.source_message = message
        self.pages = make_pages(members)
        self.page = 0
        self.update_buttons()

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if is_suspended(interaction.user.id):
            await interaction.response.send_message("봇 권한이 임시 정지되었습니다.", ephemeral=True)
            return False
        if interaction.user.id == self.owner_id or can_manage(interaction):
            return True
        await interaction.response.send_message("명령어를 실행한 사람 또는 서버 관리 권한자만 사용할 수 있습니다.", ephemeral=True)
        return False

    def update_buttons(self) -> None:
        self.previous.disabled = self.page == 0
        self.next.disabled = self.page >= len(self.pages) - 1
        self.mention.disabled = not self.members

    def embed(self) -> discord.Embed:
        emoji_label = self.target.emoji or "모든 이모지"
        embed = discord.Embed(title="반응 미확인자 조회", colour=discord.Colour.blurple())
        embed.add_field(name="확인 메시지", value=f"[메시지 보기]({self.source_message.jump_url})", inline=False)
        embed.add_field(name="선택 이모지", value=emoji_label, inline=True)
        embed.add_field(name="회의방 대상 인원 (예외 제외)", value=f"{self.total_members}명", inline=True)
        embed.add_field(name="미반응자", value=f"{len(self.members)}명", inline=True)
        
        embed.description = self.pages[self.page]
        embed.set_footer(text=f"페이지 {self.page + 1}/{len(self.pages)} · 목록에서는 멘션되지 않습니다.")
        return embed

    async def redraw(self, interaction: discord.Interaction) -> None:
        self.update_buttons()
        await interaction.response.edit_message(embed=self.embed(), view=self, allowed_mentions=discord.AllowedMentions.none())

    @discord.ui.button(label="이전", style=discord.ButtonStyle.secondary)
    async def previous(self, interaction: discord.Interaction, _: discord.ui.Button) -> None:
        self.page -= 1
        await self.redraw(interaction)

    @discord.ui.button(label="다음", style=discord.ButtonStyle.secondary)
    async def next(self, interaction: discord.Interaction, _: discord.ui.Button) -> None:
        self.page += 1
        await self.redraw(interaction)

    @discord.ui.button(label="새로고침", style=discord.ButtonStyle.primary)
    async def refresh(self, interaction: discord.Interaction, _: discord.ui.Button) -> None:
        await interaction.response.defer()
        try:
            self.target = get_target(self.guild.id) or self.target
            self.source_message, self.members, self.total_members = await get_non_responders(self.bot, self.guild, self.target)
        except (discord.HTTPException, ValueError) as error:
            await interaction.followup.send(f"새로고침하지 못했습니다: {error}", ephemeral=True)
            return
        self.pages = make_pages(self.members)
        self.page = min(self.page, len(self.pages) - 1)
        self.update_buttons()
        await interaction.edit_original_response(embed=self.embed(), view=self, allowed_mentions=discord.AllowedMentions.none())

    @discord.ui.button(label="미반응자 멘션", style=discord.ButtonStyle.danger)
    async def mention(self, interaction: discord.Interaction, _: discord.ui.Button) -> None:
        
        await interaction.response.defer(ephemeral=True)
        try:
            self.target = get_target(self.guild.id) or self.target
            self.source_message, self.members, self.total_members = await get_non_responders(self.bot, self.guild, self.target)
        except (discord.HTTPException, ValueError) as error:
            await interaction.followup.send(f"현재 대상자를 확인하지 못했습니다: {error}", ephemeral=True)
            return
        chunks: list[str] = []
        current: list[str] = []
        current_size = 0
        for member in self.members:
            token = member.mention
            if current and current_size + len(token) + 1 > MENTION_CHUNK_LIMIT:
                chunks.append(" ".join(current))
                current, current_size = [], 0
            current.append(token)
            current_size += len(token) + 1
        if current:
            chunks.append(" ".join(current))

        for index, chunk in enumerate(chunks, start=1):
            chunk = filter_exception_mentions(chunk, interaction.guild.id)
            if not chunk:
                continue
            await interaction.channel.send(
                f"반응 확인 부탁드립니다. ({index}/{len(chunks)})\n{chunk}",
                allowed_mentions=discord.AllowedMentions(users=True, roles=False, everyone=False),
            )
            await asyncio.sleep(0.5)
        await interaction.followup.send(f"미반응자 {len(self.members)}명을 멘션했습니다.", ephemeral=True)


def make_member_pages(members: list[discord.Member], empty_message: str) -> list[str]:
    if not members:
        return [empty_message]
    pages: list[str] = []
    lines: list[str] = []
    size = 0
    for member in members:
        line = f"• {safe_name(member)} (`{member.name}`)"
        if lines and (len(lines) >= 20 or size + len(line) + 1 > EMBED_LIMIT):
            pages.append("\n".join(lines))
            lines, size = [], 0
        lines.append(line)
        size += len(line) + 1
    if lines:
        pages.append("\n".join(lines))
    return pages


class MemberResultView(discord.ui.View):
    pass

    def __init__(
        self,
        owner_id: int,
        members: list[discord.Member],
        total_members: int,
        title: str,
        count_label: str,
        empty_message: str,
        mention_message: str,
        refresh_members=None,
        excluded_count: int | None = None,
    ) -> None:
        super().__init__(timeout=900)
        self.owner_id = owner_id
        self.members = members
        self.total_members = total_members
        self.title = title
        self.count_label = count_label
        self.mention_message = mention_message
        self.refresh_members = refresh_members
        self.excluded_count = excluded_count
        self.empty_message = empty_message
        self.refresh_lock = asyncio.Lock()
        self.pages = make_member_pages(members, empty_message)
        self.page = 0
        self.mention.label = f"{count_label} 멘션"
        if refresh_members is None:
            self.remove_item(self.refresh)
        self.update_buttons()

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if is_suspended(interaction.user.id):
            await interaction.response.send_message("봇 권한이 임시 정지되었습니다.", ephemeral=True)
            return False
        if interaction.user.id == self.owner_id or can_manage(interaction):
            return True
        await interaction.response.send_message("명령어를 실행한 사람 또는 서버 관리 권한자만 사용할 수 있습니다.", ephemeral=True)
        return False

    def update_buttons(self) -> None:
        self.previous.disabled = self.page == 0
        self.next.disabled = self.page >= len(self.pages) - 1
        self.mention.disabled = not self.members

    def embed(self) -> discord.Embed:
        embed = discord.Embed(title=self.title, colour=discord.Colour.orange())
        embed.add_field(name="전체 인원" if self.excluded_count is not None else "대상 인원", value=f"{self.total_members}명", inline=True)
        if self.excluded_count is not None:
            embed.add_field(name="예외 인원", value=f"{self.excluded_count}명", inline=True)
        embed.add_field(name=self.count_label, value=f"{len(self.members)}명", inline=True)
        embed.description = self.pages[self.page]
        embed.set_footer(text=f"페이지 {self.page + 1}/{len(self.pages)} · 목록에서는 멘션되지 않습니다.")
        if self.excluded_count is not None:
            reacted = self.total_members - self.excluded_count - len(self.members)
            embed.set_footer(text=f"페이지 {self.page + 1}/{len(self.pages)} · 반응자 {reacted}명 · 예외 인원은 예외자·불참자 중복 제외 합계 · 목록에서는 멘션되지 않습니다.")
        return embed

    @discord.ui.button(label="이전", style=discord.ButtonStyle.secondary)
    async def previous(self, interaction: discord.Interaction, _: discord.ui.Button) -> None:
        self.page -= 1
        self.update_buttons()
        await interaction.response.edit_message(embed=self.embed(), view=self, allowed_mentions=discord.AllowedMentions.none())

    @discord.ui.button(label="다음", style=discord.ButtonStyle.secondary)
    async def next(self, interaction: discord.Interaction, _: discord.ui.Button) -> None:
        self.page += 1
        self.update_buttons()
        await interaction.response.edit_message(embed=self.embed(), view=self, allowed_mentions=discord.AllowedMentions.none())

    @discord.ui.button(label="대상자 멘션", style=discord.ButtonStyle.danger)
    async def mention(self, interaction: discord.Interaction, _: discord.ui.Button) -> None:
        if self.refresh_lock.locked():
            await interaction.response.send_message("조회 중입니다. 잠시 후 다시 시도해 주세요.", ephemeral=True)
            return
        await interaction.response.defer(ephemeral=True)
        async with self.refresh_lock:
            if not await self.reload_members(interaction):
                return
            await self.send_mentions(interaction)

    async def reload_members(self, interaction):
        if self.refresh_members is None:
            return True
        try:
            members, total, excluded = await asyncio.wait_for(self.refresh_members(), timeout=90)
        except (discord.HTTPException, ValueError, asyncio.TimeoutError):
            await interaction.followup.send("최신 반응을 확인하지 못했습니다. 잘못된 멘션을 막기 위해 전송하지 않습니다. 메시지와 봇 권한을 확인해 주세요.", ephemeral=True)
            return False
        self.members, self.total_members = members, total
        self.excluded_count = excluded
        self.pages = make_member_pages(members, self.empty_message)
        self.page = 0
        self.update_buttons()
        if interaction.message is not None:
            await interaction.message.edit(embed=self.embed(), view=self, allowed_mentions=discord.AllowedMentions.none())
        return True

    @discord.ui.button(label="새로고침", style=discord.ButtonStyle.primary)
    async def refresh(self, interaction: discord.Interaction, _: discord.ui.Button):
        if self.refresh_lock.locked():
            await interaction.response.send_message("조회 중입니다. 잠시 후 다시 시도해 주세요.", ephemeral=True)
            return
        await interaction.response.defer(ephemeral=True)
        async with self.refresh_lock:
            if await self.reload_members(interaction):
                await interaction.followup.send("현재 반응과 회의방 참여 상태로 갱신했습니다.", ephemeral=True)

    async def send_mentions(self, interaction):
        exempt_ids = get_notice_exemptions(interaction.guild.id)
        self.members = [member for member in self.members if member.id not in exempt_ids]
        chunks: list[str] = []
        current: list[str] = []
        current_size = 0
        for member in self.members:
            mention = member.mention
            if current and current_size + len(mention) + 1 > MENTION_CHUNK_LIMIT:
                chunks.append(" ".join(current))
                current, current_size = [], 0
            current.append(mention)
            current_size += len(mention) + 1
        if current:
            chunks.append(" ".join(current))
        if interaction.channel is not None:
            for chunk in chunks:
                chunk = filter_exception_mentions(chunk, interaction.guild.id)
                if not chunk:
                    continue
                await interaction.channel.send(
                    f"{self.mention_message}\n{chunk}",
                    allowed_mentions=discord.AllowedMentions(users=True, roles=False, everyone=False),
                )
                await asyncio.sleep(0.5)
        await interaction.followup.send(f"{self.count_label} {len(self.members)}명을 멘션했습니다.", ephemeral=True)


class AbsenceReasonModal(discord.ui.Modal, title="불참 사유 신청"):
    reason = discord.ui.TextInput(label="불참 사유", style=discord.TextStyle.paragraph, max_length=1000)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        if interaction.guild is None or not isinstance(interaction.user, discord.Member):
            await interaction.response.send_message("서버에서만 신청할 수 있습니다.", ephemeral=True)
            return
        settings = get_meeting_settings(interaction.guild.id)
        if settings.reason_channel_id is None:
            await interaction.response.send_message("사유방이 아직 등록되지 않았습니다.", ephemeral=True)
            return
        reason_channel = bot.get_channel(settings.reason_channel_id)
        if reason_channel is None:
            try:
                reason_channel = await bot.fetch_channel(settings.reason_channel_id)
            except discord.HTTPException:
                reason_channel = None
        if not isinstance(reason_channel, discord.TextChannel):
            await interaction.response.send_message("등록된 사유방을 찾을 수 없습니다. 소유주에게 다시 등록해 달라고 해주세요.", ephemeral=True)
            return

        reason = self.reason.value
        if meeting_phase(interaction.guild.id) != "collecting":
            await interaction.response.send_message("불참 사유 신청이 마감되었습니다.", ephemeral=True)
            return
        request_id = create_absence_request(interaction.guild.id, interaction.user.id, reason)
        embed = discord.Embed(title="불참 사유 신청", colour=discord.Colour.gold())
        embed.add_field(name="신청자", value=f"{interaction.user.mention} (`{interaction.user.id}`)", inline=False)
        embed.add_field(name="사유", value=discord.utils.escape_mentions(reason), inline=False)
        try:
            request_message = await reason_channel.send(
                embed=embed,
                view=AbsenceDecisionView(request_id),
                allowed_mentions=discord.AllowedMentions.none(),
            )
        except discord.HTTPException:
            reject_absence_request(request_id)
            await interaction.response.send_message("사유방에 신청을 보낼 수 없습니다. 봇 권한을 확인해 주세요.", ephemeral=True)
            return
        set_absence_request_message(request_id, reason_channel.id, request_message.id)
        await interaction.response.send_message("불참 사유 신청을 보냈습니다. 관리자의 검토를 기다려 주세요.", ephemeral=True)


class MeetingAnnouncementModal(discord.ui.Modal, title="회의 공지 작성"):
    time = discord.ui.TextInput(label="회의 시간", placeholder="예: 9월 20일 오후 8시", max_length=100)
    content = discord.ui.TextInput(label="공지 내용", style=discord.TextStyle.paragraph, max_length=1500)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        if not can_use_notice_admin(interaction):
            await interaction.response.send_message("소유자 또는 등록된 관리자만 회의 공지를 보낼 수 있습니다.", ephemeral=True)
            return
        if interaction.guild is None:
            await interaction.response.send_message("서버에서만 사용할 수 있습니다.", ephemeral=True)
            return
        settings = get_meeting_settings(interaction.guild.id)
        if settings.notice_channel_id is None:
            await interaction.response.send_message("먼저 `/설정패널`의 회의 메뉴에서 공지방을 지정해 주세요.", ephemeral=True)
            return
        notice_channel = bot.get_channel(settings.notice_channel_id)
        if notice_channel is None:
            try:
                notice_channel = await bot.fetch_channel(settings.notice_channel_id)
            except discord.HTTPException:
                notice_channel = None
        if not isinstance(notice_channel, discord.TextChannel):
            await interaction.response.send_message("등록된 공지방을 찾을 수 없습니다. 다시 등록해 주세요.", ephemeral=True)
            return

        try:
            await notice_channel.send(
                content="|| @everyone ||\n# 회의 공지",
                embed=discord.Embed(
                    description=(
                        f"## 회의시간 : {discord.utils.escape_mentions(self.time.value)}\n\n"
                        f"{discord.utils.escape_mentions(self.content.value)}"
                    ),
                    colour=discord.Colour.blurple(),
                ).set_footer(
                    text="사정으로 불참시 불참 사유 신청을 통해 사유 신청해주십시오."
                ),
                view=AbsenceApplyView(),
                allowed_mentions=discord.AllowedMentions(users=False, roles=False, everyone=True),
            )
        except discord.Forbidden:
            await interaction.response.send_message("공지방에 메시지를 보내거나 @everyone을 멘션할 권한이 없습니다.", ephemeral=True)
            return
        if meeting_phase(interaction.guild.id) != "active":
            set_meeting_phase(interaction.guild.id, "collecting")
        await interaction.response.send_message(f"회의 공지를 {notice_channel.mention}에 올렸습니다.", ephemeral=True)


class MeetingApplyRow(discord.ui.ActionRow):
    @discord.ui.button(label="불참사유신청", style=discord.ButtonStyle.secondary,
                       custom_id="meeting_absence_apply_box")
    async def apply(self, interaction: discord.Interaction, _: discord.ui.Button) -> None:
        await open_absence_modal(interaction)


class MeetingAnnouncementView(discord.ui.LayoutView):
    def __init__(self, time: str = "회의 시간", content: str = "회의 내용") -> None:
        super().__init__(timeout=None)
        heading = discord.utils.escape_mentions(time).replace("\n", " ").replace("\r", " ")
        self.add_item(discord.ui.TextDisplay("|| @everyone ||"))
        self.add_item(discord.ui.Container(
            discord.ui.TextDisplay(f"# {heading} 시작\n\n{discord.utils.escape_mentions(content)}"),
            MeetingApplyRow(),
        ))


class AbsenceApplyView(discord.ui.View):
    def __init__(self) -> None:
        super().__init__(timeout=None)

    @discord.ui.button(label="불참 사유 신청", style=discord.ButtonStyle.secondary, custom_id="meeting_absence_apply")
    async def apply(self, interaction: discord.Interaction, _: discord.ui.Button) -> None:
        await open_absence_modal(interaction)


class AbsenceDecisionButton(discord.ui.Button):
    def __init__(self, request_id: int, approved: bool) -> None:
        super().__init__(
            label="사유 수락" if approved else "사유 거절",
            style=discord.ButtonStyle.success if approved else discord.ButtonStyle.danger,
            custom_id=f"meeting_absence_{'approve' if approved else 'reject'}_{request_id}",
        )
        self.approved = approved

    async def callback(self, interaction: discord.Interaction) -> None:
        assert isinstance(self.view, AbsenceDecisionView)
        await self.view.handle_decision(interaction, self.approved)


class AbsenceDecisionView(discord.ui.View):
    def __init__(self, request_id: int) -> None:
        super().__init__(timeout=None)
        self.request_id = request_id
        self.add_item(AbsenceDecisionButton(request_id, approved=True))
        self.add_item(AbsenceDecisionButton(request_id, approved=False))

    async def handle_decision(self, interaction: discord.Interaction, approved: bool) -> None:
        if not can_use_notice_admin(interaction):
            await interaction.response.send_message("소유자 또는 등록된 관리자만 사유를 처리할 수 있습니다.", ephemeral=True)
            return
        if interaction.message is None or not interaction.message.embeds:
            await interaction.response.send_message("원본 신청 임베드를 찾을 수 없어 처리하지 않았습니다.", ephemeral=True)
            return
        embeds = [embed.copy() for embed in interaction.message.embeds]
        embeds[0].colour = discord.Colour.green() if approved else discord.Colour.red()
        result = approve_absence_request(self.request_id, interaction.user.id) if approved else reject_absence_request(self.request_id)
        if result is None:
            await interaction.response.send_message("이미 처리되었거나 존재하지 않는 신청입니다.", ephemeral=True)
            return
        for item in self.children:
            item.disabled = True
        await interaction.response.edit_message(embeds=embeds, view=self, allowed_mentions=discord.AllowedMentions.none())


class AttendanceBot(discord.Client):
    def __init__(self) -> None:
        intents = discord.Intents.default()
        intents.members = True
        intents.voice_states = True
        intents.moderation = True
        super().__init__(intents=intents)
        self.tree = app_commands.CommandTree(self)
        self.application_owner_id: int | None = None

    async def setup_hook(self) -> None:
        app_info = await self.application_info()
        self.application_owner_id = app_info.owner.id
        antiraid_feature.restore_views()
        self.add_view(AbsenceApplyView())
        self.add_view(MeetingEndView())
        self.add_view(MeetingAnnouncementView())
        for request_id, message_id in get_pending_request_message_ids():
            self.add_view(AbsenceDecisionView(request_id), message_id=message_id)
        await request_safety_feature.sync_commands()


bot = AttendanceBot()
admin_group = app_commands.Group(name="관리자", description="공지용 봇 관리자 권한을 관리합니다.")


@bot.event
async def on_voice_state_update(
    member: discord.Member, before: discord.VoiceState, after: discord.VoiceState
) -> None:
    pass
    if member.bot or member.guild is None:
        return
    if meeting_phase(member.guild.id) != "active":
        return
    settings = get_meeting_settings(member.guild.id)
    if settings.meeting_channel_id is None or settings.log_channel_id is None:
        return
    was_in_meeting = before.channel is not None and before.channel.id == settings.meeting_channel_id
    is_in_meeting = after.channel is not None and after.channel.id == settings.meeting_channel_id
    
    if was_in_meeting == is_in_meeting:
        return
    log_channel = bot.get_channel(settings.log_channel_id)
    if log_channel is None:
        try:
            log_channel = await bot.fetch_channel(settings.log_channel_id)
        except discord.HTTPException:
            return
    if not isinstance(log_channel, discord.TextChannel):
        return
    if is_in_meeting:
        title, description, colour = (
            "회의방 입장",
            f"{member.mention} 님이 회의방에 입장했습니다.",
            discord.Colour.green(),
        )
    else:
        title, description, colour = (
            "회의방 퇴장",
            f"{member.mention} 님이 회의방에서 퇴장했습니다.",
            discord.Colour.red(),
        )
    await log_channel.send(
        embed=discord.Embed(title=title, description=description, colour=colour),
        allowed_mentions=discord.AllowedMentions.none(),
    )


async def get_meeting_members(guild: discord.Guild, meeting_channel_id: int, *, include_excluded=False) -> list[discord.Member]:
    exempt_ids = set() if include_excluded else get_notice_exemptions(guild.id)
    return [
        member
        async for member in guild.fetch_members(limit=None)
        if not member.bot
        and member.id not in exempt_ids
        and member.voice is not None
        and member.voice.channel is not None
        and member.voice.channel.id == meeting_channel_id
    ]


async def get_meeting_non_participants(
    guild: discord.Guild, meeting_channel_id: int
) -> tuple[list[discord.Member], int]:
    members = [member async for member in guild.fetch_members(limit=None) if not member.bot]
    approved_absence_ids = {user_id for user_id, _ in get_approved_absences(guild.id)}
    approved_absence_ids |= get_notice_exemptions(guild.id)
    eligible_members = [member for member in members if member.id not in approved_absence_ids]
    non_participants = [
        member
        for member in eligible_members
        if member.voice is None
        or member.voice.channel is None
        or member.voice.channel.id != meeting_channel_id
    ]
    return non_participants, len(eligible_members)


def make_absence_pages(absences: list[tuple[int, str]]) -> list[str]:
    if not absences:
        return ["승인된 불참자가 없습니다."]
    pages: list[str] = []
    lines: list[str] = []
    size = 0
    for user_id, _ in absences:
        line = f"• <@{user_id}> (`{user_id}`)"
        if lines and size + len(line) + 1 > EMBED_LIMIT:
            pages.append("\n".join(lines))
            lines, size = [], 0
        lines.append(line)
        size += len(line) + 1
    if lines:
        pages.append("\n".join(lines))
    return pages


@bot.tree.command(name="회의방등록", description="회의에 사용할 음성 채널을 등록합니다.")
@app_commands.describe(회의방="회의를 진행할 음성 채널")
async def register_meeting_channel(interaction: discord.Interaction, 회의방: discord.VoiceChannel | discord.StageChannel) -> None:
    if interaction.guild is None:
        await interaction.response.send_message("서버에서만 사용할 수 있습니다.", ephemeral=True)
        return
    if not is_owner(interaction):
        await interaction.response.send_message("봇 소유자 또는 서버 소유자만 회의방을 등록할 수 있습니다.", ephemeral=True)
        return
    set_meeting_setting(interaction.guild.id, "meeting_channel_id", 회의방.id)
    await interaction.response.send_message(f"회의방을 {회의방.mention}으로 등록했습니다.", ephemeral=True)


@bot.tree.command(name="로그방등록", description="회의방 입퇴장 로그를 보낼 채널을 등록합니다.")
@app_commands.describe(로그방="회의방 입퇴장 로그를 보낼 텍스트 채널")
async def register_log_channel(interaction: discord.Interaction, 로그방: discord.TextChannel) -> None:
    if interaction.guild is None:
        await interaction.response.send_message("서버에서만 사용할 수 있습니다.", ephemeral=True)
        return
    if not is_owner(interaction):
        await interaction.response.send_message("봇 소유자 또는 서버 소유자만 로그방을 등록할 수 있습니다.", ephemeral=True)
        return
    set_meeting_setting(interaction.guild.id, "log_channel_id", 로그방.id)
    await interaction.response.send_message(f"로그방을 {로그방.mention}으로 등록했습니다.", ephemeral=True)


@bot.tree.command(name="공지방등록", description="회의 공지를 올릴 채널을 등록합니다.")
@app_commands.describe(공지방="회의 공지를 올릴 텍스트 채널")
async def register_meeting_notice_channel(interaction: discord.Interaction, 공지방: discord.TextChannel) -> None:
    if interaction.guild is None:
        await interaction.response.send_message("서버에서만 사용할 수 있습니다.", ephemeral=True)
        return
    if not is_owner(interaction):
        await interaction.response.send_message("봇 소유자 또는 서버 소유자만 공지방을 등록할 수 있습니다.", ephemeral=True)
        return
    set_meeting_setting(interaction.guild.id, "notice_channel_id", 공지방.id)
    await interaction.response.send_message(f"공지방을 {공지방.mention}으로 등록했습니다.", ephemeral=True)


@bot.tree.command(name="사유방등록", description="불참 사유 신청을 받을 채널을 등록합니다.")
@app_commands.describe(사유방="불참 사유 신청을 받을 텍스트 채널")
async def register_reason_channel(interaction: discord.Interaction, 사유방: discord.TextChannel) -> None:
    if interaction.guild is None:
        await interaction.response.send_message("서버에서만 사용할 수 있습니다.", ephemeral=True)
        return
    if not is_owner(interaction):
        await interaction.response.send_message("봇 소유자 또는 서버 소유자만 사유방을 등록할 수 있습니다.", ephemeral=True)
        return
    set_meeting_setting(interaction.guild.id, "reason_channel_id", 사유방.id)
    await interaction.response.send_message(f"사유방을 {사유방.mention}으로 등록했습니다.", ephemeral=True)


@bot.tree.command(name="회의공지", description="시간과 내용을 입력해 회의 공지를 올립니다.")
async def meeting_notice(interaction: discord.Interaction) -> None:
    if interaction.guild is None:
        await interaction.response.send_message("서버에서만 사용할 수 있습니다.", ephemeral=True)
        return
    if not can_use_notice_admin(interaction):
        await interaction.response.send_message("소유자 또는 등록된 관리자만 회의 공지를 보낼 수 있습니다.", ephemeral=True)
        return
    if get_meeting_settings(interaction.guild.id).notice_channel_id is None:
        await interaction.response.send_message("먼저 `/설정패널`의 회의 메뉴에서 공지방을 지정해 주세요.", ephemeral=True)
        return
    await interaction.response.send_modal(MeetingAnnouncementModal())


@bot.tree.command(name="불참자", description="불참자를 직접 추가하거나 제거합니다.")
@app_commands.guild_only()
@app_commands.describe(동작="추가 또는 제거", 유저="불참 명단을 변경할 유저")
@app_commands.choices(동작=[app_commands.Choice(name="추가", value="add"), app_commands.Choice(name="제거", value="remove")])
async def manual_absence(interaction: discord.Interaction, 동작: app_commands.Choice[str], 유저: discord.Member) -> None:
    if not can_use_notice_admin(interaction):
        await interaction.response.send_message("소유자 또는 등록된 관리자만 불참자를 관리할 수 있습니다.", ephemeral=True)
        return
    if 유저.bot:
        await interaction.response.send_message("봇은 불참자 대상이 아닙니다.", ephemeral=True)
        return
    adding = 동작.value == "add"
    set_manual_absence(interaction.guild.id, 유저.id, interaction.user.id, adding)
    action = "추가" if adding else "제거"
    await interaction.response.send_message(f"{유저.mention}님을 불참자 명단에서 {action} 처리했습니다.", ephemeral=True, allowed_mentions=discord.AllowedMentions.none())


@bot.tree.command(name="불참자명단", description="승인된 불참자 명단을 확인합니다.")
async def approved_absence_list(interaction: discord.Interaction) -> None:
    if interaction.guild is None:
        await interaction.response.send_message("서버에서만 사용할 수 있습니다.", ephemeral=True)
        return
    if not can_review_meeting(interaction):
        await interaction.response.send_message("서버 관리 권한이 필요합니다.", ephemeral=True)
        return
    pages = make_absence_pages(get_absence_roster(interaction.guild.id))
    for index, page in enumerate(pages, start=1):
        embed = discord.Embed(title="불참자 명단 · 예외자 포함", description=page, colour=discord.Colour.gold())
        if len(pages) > 1:
            embed.set_footer(text=f"페이지 {index}/{len(pages)}")
        if index == 1:
            await interaction.response.send_message(
                embed=embed, ephemeral=True, allowed_mentions=discord.AllowedMentions.none()
            )
        else:
            await interaction.followup.send(
                embed=embed, ephemeral=True, allowed_mentions=discord.AllowedMentions.none()
            )


@bot.tree.command(name="사유확인", description="승인된 불참자의 사유를 확인합니다.")
@app_commands.describe(유저="불참 사유를 확인할 유저")
async def check_absence_reason(interaction: discord.Interaction, 유저: discord.Member) -> None:
    if interaction.guild is None:
        await interaction.response.send_message("서버에서만 사용할 수 있습니다.", ephemeral=True)
        return
    if not can_review_meeting(interaction):
        await interaction.response.send_message("서버 관리 권한이 필요합니다.", ephemeral=True)
        return
    reason = get_approved_absence(interaction.guild.id, 유저.id)
    if reason is None and (유저.id in get_notice_exemptions(interaction.guild.id)
                           or any(role.id in get_exemption_roles(interaction.guild.id) for role in 유저.roles)):
        reason = "예외 설정으로 자동 포함된 불참자입니다."
    if reason is None:
        await interaction.response.send_message("불참자가 아닙니다.", ephemeral=True)
        return
    embed = discord.Embed(title="불참 사유 확인", colour=discord.Colour.gold())
    embed.add_field(name="유저", value=f"{discord.utils.escape_mentions(유저.display_name)} (`{유저.id}`)", inline=False)
    embed.add_field(name="사유", value=discord.utils.escape_mentions(reason), inline=False)
    await interaction.response.send_message(embed=embed, ephemeral=True, allowed_mentions=discord.AllowedMentions.none())


@bot.tree.command(name="미참여자확인", description="등록된 회의방에 현재 없는 사람을 확인합니다.")
async def check_meeting_non_participants(interaction: discord.Interaction) -> None:
    if interaction.guild is None:
        await interaction.response.send_message("서버에서만 사용할 수 있습니다.", ephemeral=True)
        return
    if not can_review_meeting(interaction):
        await interaction.response.send_message("서버 관리 권한이 필요합니다.", ephemeral=True)
        return
    meeting_channel_id = get_meeting_settings(interaction.guild.id).meeting_channel_id
    if meeting_channel_id is None:
        await interaction.response.send_message("먼저 `/설정패널`의 회의 메뉴에서 회의방을 지정해 주세요.", ephemeral=True)
        return
    await interaction.response.defer()
    members, total = await get_meeting_non_participants(interaction.guild, meeting_channel_id)
    view = MemberResultView(
        interaction.user.id,
        members,
        total,
        "회의 미참여자 확인",
        "미참여자",
        "등록된 불참자를 제외한 모든 대상자가 회의방에 참여 중입니다.",
        "회의방 참여 부탁드립니다.",
    )
    if not (can_manage(interaction) or can_use_notice_admin(interaction)):
        view.remove_item(view.mention)
    await interaction.followup.send(embed=view.embed(), view=view, allowed_mentions=discord.AllowedMentions.none())


async def collect_reacted_ids(message):
    reacted_ids: set[int] = set()
    for reaction in message.reactions:
        for kind in (discord.ReactionType.normal, discord.ReactionType.burst):
            async for user in reaction.users(limit=None, type=kind):
                if not user.bot:
                    reacted_ids.add(user.id)
    return reacted_ids


async def find_guild_message(guild, preferred_channel, message_id):
    pass
    seen = set()

    async def lookup(channel):
        if channel is None or channel.id in seen or not hasattr(channel, "fetch_message"):
            return None
        if getattr(channel, "guild", None) != guild:
            return None
        seen.add(channel.id)
        permissions = channel.permissions_for(guild.me)
        if not permissions.view_channel or not permissions.read_message_history:
            return None
        try:
            return await channel.fetch_message(message_id)
        except (discord.NotFound, discord.Forbidden):
            return None

    for candidate in [preferred_channel, *guild.channels, *guild.threads]:
        message = await lookup(candidate)
        if message is not None:
            return message
    
    for parent in guild.channels:
        if not hasattr(parent, "archived_threads"):
            continue
        permissions = parent.permissions_for(guild.me)
        if not permissions.view_channel or not permissions.read_message_history:
            continue
        modes = [{}]
        if isinstance(parent, discord.TextChannel):
            modes.append({"private": True, "joined": not permissions.manage_threads})
        for mode in modes:
            try:
                async for thread in parent.archived_threads(limit=None, **mode):
                    message = await lookup(thread)
                    if message is not None:
                        return message
            except discord.Forbidden:
                continue
    raise ValueError("같은 서버에서 봇이 읽을 수 있는 메시지를 찾지 못했습니다.")


async def get_idle_members(guild, channel, message_id):
    meeting_channel_id = get_meeting_settings(guild.id).meeting_channel_id
    if meeting_channel_id is None:
        raise ValueError("회의방이 등록되지 않았습니다.")
    
    message = await find_guild_message(guild, channel, message_id)
    reacted_ids = await collect_reacted_ids(message)
    members = await get_meeting_members(guild, meeting_channel_id, include_excluded=True)
    excluded_ids = get_notice_exemptions(guild.id) | {uid for uid, _ in get_approved_absences(guild.id)}
    eligible = [m for m in members if m.id not in excluded_ids]
    return [m for m in eligible if m.id not in reacted_ids], len(members), len(members) - len(eligible)


@bot.tree.command(name="잠수확인", description="회의방 참여자 중 메시지에 일반·슈퍼 반응을 달지 않은 사람을 확인합니다.")
@app_commands.describe(메시지_id="반응을 확인할 메시지 ID")
async def check_idle_members(interaction: discord.Interaction, 메시지_id: str) -> None:
    if interaction.guild is None or interaction.channel is None:
        await interaction.response.send_message("서버 채널에서만 사용할 수 있습니다.", ephemeral=True)
        return
    if not can_review_meeting(interaction):
        await interaction.response.send_message("서버 관리 권한이 필요합니다.", ephemeral=True)
        return
    meeting_channel_id = get_meeting_settings(interaction.guild.id).meeting_channel_id
    if meeting_channel_id is None:
        await interaction.response.send_message("먼저 `/설정패널`의 회의 메뉴에서 회의방을 지정해 주세요.", ephemeral=True)
        return
    try:
        message_id = int(메시지_id)
        if message_id <= 0:
            raise ValueError
    except ValueError:
        await interaction.response.send_message("올바른 메시지 ID를 입력해 주세요.", ephemeral=True)
        return
    await interaction.response.defer()

    async def refresh_members():
        return await get_idle_members(interaction.guild, interaction.channel, message_id)

    try:
        idle_members, total, excluded = await asyncio.wait_for(refresh_members(), timeout=90)
    except discord.NotFound:
        await interaction.followup.send("해당 메시지나 반응을 찾지 못했습니다. 메시지 ID와 봇의 채널 읽기 권한을 확인해 주세요.", ephemeral=True)
        return
    except (discord.HTTPException, ValueError, asyncio.TimeoutError):
        await interaction.followup.send("메시지·반응·인원 조회를 완료하지 못했습니다. 일부 결과로 잠수자를 판정하지 않습니다. 권한 확인 후 다시 시도해 주세요.", ephemeral=True)
        return
    view = MemberResultView(
        interaction.user.id,
        idle_members,
        total,
        "회의방 잠수 확인",
        "미반응자",
        "예외자·불참자를 제외한 회의방 인원 중 미반응자가 없습니다.",
        "반응 확인 부탁드립니다.",
        refresh_members=refresh_members,
        excluded_count=excluded,
    )
    if not (can_manage(interaction) or can_use_notice_admin(interaction)):
        view.remove_item(view.mention)
    await interaction.followup.send(embed=view.embed(), view=view, allowed_mentions=discord.AllowedMentions.none())




async def get_outside_reactors(guild, channel, message_id):
    meeting_id = get_meeting_settings(guild.id).meeting_channel_id
    if meeting_id is None:
        raise ValueError("먼저 `/설정패널`의 회의 메뉴에서 회의방을 지정해 주세요.")
    message = await find_guild_message(guild, channel, message_id)
    reacted_ids = await collect_reacted_ids(message)
    exempt_ids = get_notice_exemptions(guild.id)
    members = [m async for m in guild.fetch_members(limit=None)
               if not m.bot and m.id in reacted_ids and m.id not in exempt_ids]
    outside = [m for m in members if m.voice is None or m.voice.channel is None
               or m.voice.channel.id != meeting_id]
    return outside, len(members)


@bot.tree.command(name="미참여반응자", description="회의방 밖에서 반응한 사람을 비공개로 확인합니다.")
async def check_outside_reactors(interaction: discord.Interaction, 메시지id: str):
    if interaction.guild is None or interaction.channel is None:
        await interaction.response.send_message("서버에서만 사용할 수 있습니다.", ephemeral=True)
        return
    if not can_use_notice_admin(interaction):
        await interaction.response.send_message("소유자 또는 등록된 관리자만 사용할 수 있습니다.", ephemeral=True)
        return
    try:
        message_id = int(메시지id)
        if message_id <= 0:
            raise ValueError
    except ValueError:
        await interaction.response.send_message("올바른 메시지 ID를 입력해 주세요.", ephemeral=True)
        return
    await interaction.response.defer(ephemeral=True)
    try:
        members, total = await asyncio.wait_for(
            get_outside_reactors(interaction.guild, interaction.channel, message_id), timeout=90)
    except ValueError as exc:
        await interaction.followup.send(str(exc), ephemeral=True)
        return
    except (discord.HTTPException, asyncio.TimeoutError):
        await interaction.followup.send("조회를 완료하지 못했습니다. 메시지 ID와 채널 권한을 확인한 뒤 다시 시도해 주세요.", ephemeral=True)
        return
    view = MemberResultView(interaction.user.id, members, total,
                            "회의 미참여 반응자", "미참여 반응자",
                            "회의방 밖에서 반응한 사람이 없습니다.", "")
    view.remove_item(view.mention)
    await interaction.followup.send(embed=view.embed(), view=view, ephemeral=True,
                                   allowed_mentions=discord.AllowedMentions.none())


class NoticeModal(discord.ui.Modal, title="공지 작성"):
    content = discord.ui.TextInput(
        label="내용", style=discord.TextStyle.paragraph,
        placeholder="DM으로 보낼 공지 내용을 입력해 주세요.",
        required=True, max_length=NOTICE_CONTENT_LIMIT,
    )

    async def on_submit(self, interaction: discord.Interaction) -> None:
        if not self.content.value.strip():
            await interaction.response.send_message("공지 내용을 입력해 주세요.", ephemeral=True)
            return
        await send_notice(interaction, self.content.value)


@bot.tree.command(name="공지", description="내용 입력창을 열어 공지 DM을 작성합니다.")
@app_commands.guild_only()
async def open_notice(interaction: discord.Interaction) -> None:
    if not can_use_notice_admin(interaction):
        await interaction.response.send_message("공지 봇 관리자 권한이 필요합니다.", ephemeral=True)
        return
    await interaction.response.send_modal(NoticeModal())


async def send_notice(interaction: discord.Interaction, 내용: str) -> None:
    if interaction.guild is None:
        await interaction.response.send_message("서버에서만 사용할 수 있습니다.", ephemeral=True)
        return
    if not can_use_notice_admin(interaction):
        await interaction.response.send_message("공지 봇 관리자 권한이 필요합니다.", ephemeral=True)
        return
    if len(내용) > NOTICE_CONTENT_LIMIT:
        await interaction.response.send_message(
            f"공지 내용은 {NOTICE_CONTENT_LIMIT}자 이하로 입력해 주세요.", ephemeral=True
        )
        return

    await interaction.response.defer(ephemeral=True, thinking=True)
    sent_count = 0
    failed_members: list[discord.Member] = []
    total_members = 0
    exempt_count = 0

    
    async for member in interaction.guild.fetch_members(limit=None):
        if member.bot:
            continue
        if member.id in get_notice_exemptions(interaction.guild.id):
            exempt_count += 1
            continue
        total_members += 1
        notice = f"# [정점 공지]\n\n{내용}\n\n-# 공지 DM입니다 {member.mention}"
        result = await send_direct_notice(member, notice)
        if result is None:
            total_members -= 1
            exempt_count += 1
        elif result:
            sent_count += 1
        else:
            failed_members.append(member)
        
        await asyncio.sleep(0.1)

    failed_count = len(failed_members)
    mention_pages = make_mention_pages(failed_members)
    for page_number, mention_page in enumerate(mention_pages, start=1):
        embed = discord.Embed(title="공지 DM 전송 결과", colour=discord.Colour.green())
        embed.add_field(name="전체 인원", value=f"{total_members}명", inline=True)
        embed.add_field(name="성공 인원", value=f"{sent_count}명", inline=True)
        embed.add_field(name="실패 인원", value=f"{failed_count}명", inline=True)
        embed.add_field(name="공지 예외 인원", value=f"{exempt_count}명", inline=True)
        embed.add_field(name="실패 인원 멘션", value=mention_page, inline=False)
        if len(mention_pages) > 1:
            embed.set_footer(text=f"실패 목록 {page_number}/{len(mention_pages)}")
        await interaction.followup.send(
            embed=embed,
            ephemeral=True,
            
            allowed_mentions=discord.AllowedMentions.none(),
        )


async def exception_permission(interaction: discord.Interaction) -> bool:
    if interaction.user.id == bot.application_owner_id:
        return True
    await interaction.response.send_message("봇 소유자만 전체 예외 명단을 관리할 수 있습니다.", ephemeral=True)
    return False


@bot.tree.command(name="예외설정", description="봇 전체 예외 인원을 추가하거나 제거합니다.")
@app_commands.describe(동작="추가 또는 제거를 선택하세요", 유저="예외를 설정할 사용자")
@app_commands.choices(동작=[
    app_commands.Choice(name="추가", value="add"),
    app_commands.Choice(name="제거", value="remove"),
])
async def set_global_exception(
    interaction: discord.Interaction, 동작: app_commands.Choice[str], 유저: discord.User
) -> None:
    if not await exception_permission(interaction):
        return
    adding = 동작.value == "add"
    set_notice_exemption(0, 유저.id, adding)
    for guild in bot.guilds:
        member = guild.get_member(유저.id)
        if member is not None:
            category_feature.queue(guild, member)
        else:
            category_feature.queue(guild)
    result = "예외에 추가했습니다" if adding else "예외에서 제거했습니다"
    await interaction.response.send_message(
        f"{유저.mention}님을 봇 전체 {result}.",
        ephemeral=True, allowed_mentions=discord.AllowedMentions.none(),
    )


@bot.tree.command(name="예외설정역할", description="·")
@app_commands.guild_only()
@app_commands.choices(동작=[app_commands.Choice(name="추가", value="add"), app_commands.Choice(name="제거", value="remove")])
async def set_role_exception(interaction: discord.Interaction, 동작: app_commands.Choice[str], 역할: discord.Role) -> None:
    if not await exception_permission(interaction):
        return
    guild = interaction.guild
    adding = 동작.value == "add"
    if 역할.guild.id != guild.id or 역할.is_default():
        await interaction.response.send_message("현재 서버의 @everyone 이외 역할을 선택해 주세요.", ephemeral=True)
        return
    await interaction.response.defer(ephemeral=True)
    if adding and 역할.id in (category_feature.ids(guild.id) | category_feature.special.ids(guild.id)):
        await interaction.followup.send("자동 회수되는 카테고리 역할 자체는 예외 역할로 지정할 수 없습니다. 별도 역할을 선택해 주세요.", ephemeral=True)
        return
    get_exemption_roles(guild.id)
    with closing(database()) as connection, connection:
        if adding:
            connection.execute("INSERT OR IGNORE INTO role_exemptions VALUES (?,?)", (guild.id, 역할.id))
        else:
            connection.execute("DELETE FROM role_exemptions WHERE guild_id=? AND role_id=?", (guild.id, 역할.id))
    category_feature.queue(guild)
    queue_nickname_updates(guild, guild.members)
    await interaction.followup.send(
        f"{역할.mention} 역할 예외를 {'추가' if adding else '제거'}했습니다. 이 서버에서 적용되며 개인 예외는 유지됩니다.",
        ephemeral=True, allowed_mentions=discord.AllowedMentions.none())


class ExceptionRosterView(discord.ui.View):
    def __init__(self, owner_id, role_ids, user_ids, in_guild):
        super().__init__(timeout=300)
        self.owner_id = owner_id
        self.role_ids = role_ids
        self.user_ids = user_ids
        self.in_guild = in_guild
        self.page = 0
        self.pages = max(1, (max(len(role_ids), len(user_ids)) + 19) // 20)
        self.update_buttons()

    def update_buttons(self):
        self.previous.disabled = self.page == 0
        self.next_page.disabled = self.page == self.pages - 1

    def embed(self):
        start = self.page * 20
        roles = "\n".join(f"{i}. <@&{rid}>" for i, rid in enumerate(self.role_ids[start:start + 20], start + 1))
        users = "\n".join(f"{i}. <@{uid}>" for i, uid in enumerate(self.user_ids[start:start + 20], start + 1))
        embed = discord.Embed(title="예외명단", colour=discord.Colour.blurple())
        embed.add_field(name=f"지정 역할 · 현재 서버 ({len(self.role_ids)}개)", value=roles or ("이 페이지에 표시할 역할이 없습니다." if self.in_guild else "서버에서 확인해 주세요."), inline=False)
        embed.add_field(name=f"개인 지정 · 봇 전체 ({len(self.user_ids)}명)", value=users or "이 페이지에 표시할 인원이 없습니다.", inline=False)
        embed.set_footer(text=f"페이지 {self.page + 1}/{self.pages}")
        return embed

    async def interaction_check(self, interaction):
        if interaction.user.id != self.owner_id or is_suspended(interaction.user.id):
            await interaction.response.send_message("이 목록을 조작할 권한이 없습니다.", ephemeral=True)
            return False
        return True

    @discord.ui.button(label="이전", style=discord.ButtonStyle.secondary)
    async def previous(self, interaction, button):
        self.page = max(0, self.page - 1)
        self.update_buttons()
        await interaction.response.edit_message(embed=self.embed(), view=self)

    @discord.ui.button(label="다음", style=discord.ButtonStyle.secondary)
    async def next_page(self, interaction, button):
        self.page = min(self.pages - 1, self.page + 1)
        self.update_buttons()
        await interaction.response.edit_message(embed=self.embed(), view=self)


@bot.tree.command(name="예외목록", description="봇 전체 예외 명단을 나에게만 표시합니다.")
async def list_global_exceptions(interaction: discord.Interaction) -> None:
    if not await exception_permission(interaction):
        return
    await interaction.response.defer(ephemeral=True)
    ids = sorted(get_notice_exemptions(0))
    role_ids = sorted(get_exemption_roles(interaction.guild.id)) if interaction.guild is not None else []
    view = ExceptionRosterView(interaction.user.id, role_ids, ids, interaction.guild is not None)
    await interaction.followup.send(embed=view.embed(), view=view, ephemeral=True, allowed_mentions=discord.AllowedMentions.none())


@admin_group.command(name="부여", description="유저에게 공지용 봇 관리자 권한을 부여합니다.")
@app_commands.describe(유저="공지 봇 관리자로 지정할 유저")
async def grant_bot_administrator(interaction: discord.Interaction, 유저: discord.User) -> None:
    if interaction.guild is None:
        await interaction.response.send_message("서버에서만 사용할 수 있습니다.", ephemeral=True)
        return
    if interaction.user.id != bot.application_owner_id:
        await interaction.response.send_message("봇 소유자만 통합 관리자 권한을 부여할 수 있습니다.", ephemeral=True)
        return
    if 유저.bot:
        await interaction.response.send_message("봇 계정에는 권한을 부여할 수 없습니다.", ephemeral=True)
        return
    set_bot_administrator(interaction.guild.id, 유저.id, True)
    await interaction.response.send_message(
        f"{discord.utils.escape_mentions(유저.display_name)}님에게 모든 서버에서 적용되는 공지 봇 관리자 권한을 부여했습니다.",
        ephemeral=True,
        allowed_mentions=discord.AllowedMentions.none(),
    )


@admin_group.command(name="해제", description="유저의 공지용 봇 관리자 권한을 해제합니다.")
@app_commands.describe(유저="공지 봇 관리자 권한을 해제할 유저")
async def revoke_bot_administrator(interaction: discord.Interaction, 유저: discord.User) -> None:
    if interaction.guild is None:
        await interaction.response.send_message("서버에서만 사용할 수 있습니다.", ephemeral=True)
        return
    if interaction.user.id != bot.application_owner_id:
        await interaction.response.send_message("봇 소유자만 통합 관리자 권한을 해제할 수 있습니다.", ephemeral=True)
        return
    set_bot_administrator(interaction.guild.id, 유저.id, False)
    await interaction.response.send_message(
        f"{discord.utils.escape_mentions(유저.display_name)}님의 모든 서버 공통 공지 봇 관리자 권한을 해제했습니다.",
        ephemeral=True,
        allowed_mentions=discord.AllowedMentions.none(),
    )


@admin_group.command(name="목록", description="공지용 봇 관리자 목록을 확인합니다.")
async def list_bot_administrators(interaction: discord.Interaction) -> None:
    if interaction.guild is None:
        await interaction.response.send_message("서버에서만 사용할 수 있습니다.", ephemeral=True)
        return
    if interaction.user.id != bot.application_owner_id:
        await interaction.response.send_message("봇 소유자만 통합 관리자 목록을 확인할 수 있습니다.", ephemeral=True)
        return
    await interaction.response.defer(ephemeral=True)
    ids = get_bot_administrator_ids(interaction.guild.id)
    for offset in range(0, max(1, len(ids)), 20):
        entries = [f"• <@{uid}>" for uid in ids[offset:offset + 20]]
        embed = discord.Embed(
            title="봇 통합 공지 관리자 목록",
            description="\n".join(entries) if entries else "등록된 관리자가 없습니다.",
            colour=discord.Colour.blurple(),
        )
        embed.set_footer(text=f"총 {len(ids)}명 · {offset // 20 + 1}페이지 · 모든 서버에 공통 적용")
        await interaction.followup.send(embed=embed, ephemeral=True, allowed_mentions=discord.AllowedMentions.none())


warning_locks: dict[int, asyncio.Lock] = {}


def save_warning_snapshot(guild_id: int, message_id: int, user_ids: list[int]) -> None:
    with database() as connection:
        connection.execute("INSERT OR IGNORE INTO warning_meetings VALUES (?, ?)", (guild_id, message_id))
        connection.executemany(
            "INSERT OR IGNORE INTO warning_snapshots(guild_id,message_id,user_id) VALUES (?, ?, ?)",
            [(guild_id, message_id, uid) for uid in set(user_ids)],
        )


def warning_role(guild: discord.Guild) -> discord.Role:
    with database() as connection:
        row = connection.execute("SELECT role_id FROM warning_settings WHERE guild_id = ?", (guild.id,)).fetchone()
    role = guild.get_role(row[0]) if row else None
    if role is None:
        raise ValueError("먼저 `/설정패널`의 기타 메뉴에서 사용할 역할을 지정해 주세요.")
    me = guild.me
    if role.is_default() or role.managed or me is None or not me.guild_permissions.manage_roles or role >= me.top_role:
        raise ValueError("봇의 역할 관리 권한을 켜고, 봇 역할을 경고 역할보다 위로 올려 주세요. 기본·자동 관리 역할은 사용할 수 없습니다.")
    return role


def can_warn(interaction: discord.Interaction) -> bool:
    if is_suspended(interaction.user.id):
        return False
    return can_use_notice_admin(interaction) or (
        isinstance(interaction.user, discord.Member) and interaction.user.guild_permissions.manage_roles
    )


async def change_warning_roles(interaction: discord.Interaction, ids: list[int], adding: bool, message_id: int | None = None) -> str:
    guild = interaction.guild
    role = warning_role(guild)
    if not can_use_notice_admin(interaction) and role >= interaction.user.top_role:
        raise ValueError("자신의 최고 역할보다 낮은 경고 역할만 관리할 수 있습니다.")
    success, skipped, failed = 0, 0, []
    for uid in dict.fromkeys(ids):
        done = False
        if adding and (uid in get_notice_exemptions(guild.id) or (message_id is not None and get_approved_absence(guild.id, uid) is not None)):
            skipped += 1
            done = True
        else:
            try:
                member = await guild.fetch_member(uid)
                if member.bot:
                    skipped += 1
                elif (role in member.roles) == adding:
                    skipped += 1
                else:
                    if adding:
                        await member.add_roles(role, reason=f"경고 부여 요청자: {interaction.user.id}")
                    else:
                        await member.remove_roles(role, reason=f"경고 제거 요청자: {interaction.user.id}")
                    success += 1
                done = True
            except discord.NotFound:
                skipped += 1
                done = True
            except discord.HTTPException:
                failed.append(uid)
        if message_id is not None and done:
            with database() as connection:
                connection.execute("UPDATE warning_snapshots SET done = 1 WHERE guild_id = ? AND message_id = ? AND user_id = ?", (guild.id, message_id, uid))
    action = "부여" if adding else "제거"
    text = f"경고 {action}: 성공 {success}명 · 제외/변경 없음 {skipped}명 · 실패 {len(failed)}명"
    if failed:
        text += "\n실패 목록: " + " ".join(f"<@{uid}>" for uid in failed[:40])
        if len(failed) > 40:
            text += f" 외 {len(failed) - 40}명"
        if message_id is not None:
            text += "\n권한을 확인한 뒤 같은 버튼으로 실패한 대상만 다시 처리할 수 있습니다."
    return text


class WarningListView(discord.ui.View):
    def __init__(self, owner_id: int, members: list[discord.Member]):
        super().__init__(timeout=900)
        self.owner_id = owner_id
        self.pages = make_member_pages(members, "경고자가 없습니다.")
        self.total = len(members)
        self.page = 0
        self.update_buttons()

    def update_buttons(self):
        self.previous.disabled = self.page == 0
        self.next.disabled = self.page == len(self.pages) - 1

    def embed(self):
        embed = discord.Embed(title="경고자 목록", description=self.pages[self.page], colour=discord.Colour.orange())
        embed.set_footer(text=f"총 {self.total}명 · {self.page + 1}/{len(self.pages)}페이지 · 페이지당 최대 20명")
        return embed

    async def interaction_check(self, interaction):
        if is_suspended(interaction.user.id):
            await interaction.response.send_message("봇 권한이 임시 정지되었습니다.", ephemeral=True)
            return False
        if interaction.user.id == self.owner_id:
            return True
        await interaction.response.send_message("목록을 조회한 사람만 사용할 수 있습니다.", ephemeral=True)
        return False

    @discord.ui.button(label="이전", style=discord.ButtonStyle.secondary)
    async def previous(self, interaction, button):
        self.page = max(0, self.page - 1)
        self.update_buttons()
        await interaction.response.edit_message(embed=self.embed(), view=self)

    @discord.ui.button(label="다음", style=discord.ButtonStyle.secondary)
    async def next(self, interaction, button):
        self.page = min(len(self.pages) - 1, self.page + 1)
        self.update_buttons()
        await interaction.response.edit_message(embed=self.embed(), view=self)


@bot.tree.command(name="경고역할", description="경고로 사용할 역할 하나를 지정하거나 교체합니다.")
@app_commands.guild_only()
@app_commands.describe(역할="경고 부여 시 지급할 역할")
async def set_warning_role(interaction: discord.Interaction, 역할: discord.Role):
    if not is_owner(interaction):
        await interaction.response.send_message("봇 소유자 또는 서버 소유자만 지정할 수 있습니다.", ephemeral=True)
        return
    me = interaction.guild.me
    if 역할.is_default() or 역할.managed or me is None or not me.guild_permissions.manage_roles or 역할 >= me.top_role:
        await interaction.response.send_message("봇에 역할 관리 권한이 필요하며, 경고 역할은 봇 역할보다 아래에 있어야 합니다. 기본·자동 관리 역할은 지정할 수 없습니다.", ephemeral=True)
        return
    with database() as connection:
        connection.execute("INSERT INTO warning_settings VALUES (?, ?) ON CONFLICT(guild_id) DO UPDATE SET role_id=excluded.role_id", (interaction.guild.id, 역할.id))
    await interaction.response.send_message(f"경고 역할을 {역할.mention}로 지정했습니다. 기존 역할을 자동 이동하지는 않습니다.", ephemeral=True, allowed_mentions=discord.AllowedMentions.none())


@bot.tree.command(name="경고", description="최대 10명의 유저에게 경고 역할을 부여하거나 제거합니다.")
@app_commands.guild_only()
@app_commands.choices(동작=[app_commands.Choice(name="부여", value="add"), app_commands.Choice(name="제거", value="remove")])
async def warning_command(interaction: discord.Interaction, 동작: app_commands.Choice[str],
    user1: discord.Member, user2: discord.Member | None = None, user3: discord.Member | None = None,
    user4: discord.Member | None = None, user5: discord.Member | None = None, user6: discord.Member | None = None,
    user7: discord.Member | None = None, user8: discord.Member | None = None, user9: discord.Member | None = None,
    user10: discord.Member | None = None):
    if not can_warn(interaction):
        await interaction.response.send_message("소유자, 등록 관리자 또는 역할 관리 권한자가 사용할 수 있습니다.", ephemeral=True)
        return
    await interaction.response.defer(ephemeral=True)
    members = [m.id for m in (user1,user2,user3,user4,user5,user6,user7,user8,user9,user10) if m is not None]
    async with warning_locks.setdefault(interaction.guild.id, asyncio.Lock()):
        try:
            result = await change_warning_roles(interaction, members, 동작.value == "add")
        except ValueError as error:
            result = str(error)
    await interaction.followup.send(result, ephemeral=True, allowed_mentions=discord.AllowedMentions.none())


@bot.tree.command(name="경고목록", description="경고 역할이 있는 사람을 20명씩 확인합니다.")
@app_commands.guild_only()
async def warning_list(interaction: discord.Interaction):
    if not can_warn(interaction):
        await interaction.response.send_message("소유자, 등록 관리자 또는 역할 관리 권한자가 사용할 수 있습니다.", ephemeral=True)
        return
    await interaction.response.defer(ephemeral=True)
    try:
        with database() as connection:
            row = connection.execute("SELECT role_id FROM warning_settings WHERE guild_id = ?", (interaction.guild.id,)).fetchone()
        role = interaction.guild.get_role(row[0]) if row else None
        if role is None:
            raise ValueError("먼저 `/설정패널`의 기타 메뉴에서 경고역할을 지정해 주세요.")
        members = [m async for m in interaction.guild.fetch_members(limit=None) if not m.bot and role in m.roles]
        view = WarningListView(interaction.user.id, members)
        await interaction.followup.send(embed=view.embed(), view=view, ephemeral=True, allowed_mentions=discord.AllowedMentions.none())
    except (ValueError, discord.HTTPException):
        await interaction.followup.send("경고 역할 설정과 멤버 조회 권한을 확인해 주세요.", ephemeral=True)


class MeetingEndView(discord.ui.View):
    def __init__(self) -> None:
        super().__init__(timeout=None)

    @discord.ui.button(label="미참여자 경고 부여", style=discord.ButtonStyle.danger, custom_id="meeting_end_warn")
    async def warn_missing(self, interaction: discord.Interaction, _: discord.ui.Button):
        if not can_warn(interaction):
            await interaction.response.send_message("소유자, 등록 관리자 또는 역할 관리 권한자가 사용할 수 있습니다.", ephemeral=True)
            return
        await interaction.response.defer(ephemeral=True)
        guild_id, message_id = interaction.guild.id, interaction.message.id
        async with warning_locks.setdefault(guild_id, asyncio.Lock()):
            with database() as connection:
                exists = connection.execute("SELECT 1 FROM warning_meetings WHERE guild_id=? AND message_id=?", (guild_id,message_id)).fetchone()
                rows = connection.execute("SELECT user_id FROM warning_snapshots WHERE guild_id=? AND message_id=? AND done=0", (guild_id,message_id)).fetchall()
            if not exists:
                result = "이 종료 메시지에는 저장된 미참여자 명단이 없습니다."
            elif not rows:
                result = "경고 대상이 없거나 모두 처리되었습니다."
            else:
                try:
                    result = await change_warning_roles(interaction, [r[0] for r in rows], True, message_id)
                except ValueError as error:
                    result = str(error)
        await interaction.followup.send(result, ephemeral=True, allowed_mentions=discord.AllowedMentions.none())

    @discord.ui.button(label="사유 초기화", style=discord.ButtonStyle.danger, custom_id="meeting_end_reset")
    async def reset(self, interaction: discord.Interaction, _: discord.ui.Button) -> None:
        if not can_use_notice_admin(interaction):
            await interaction.response.send_message("소유자 또는 등록된 관리자만 초기화할 수 있습니다.", ephemeral=True)
            return
        with database() as connection:
            row = connection.execute(
                "SELECT phase, end_message_id FROM meeting_status WHERE guild_id = ?",
                (interaction.guild.id,),
            ).fetchone()
        if not row or row != ("ended", interaction.message.id):
            await interaction.response.send_message("현재 회의의 종료 메시지에서만 초기화할 수 있습니다.", ephemeral=True)
            return
        counts = reset_absence_data(interaction.guild.id)
        set_meeting_phase(interaction.guild.id, "cleared")
        self.reset.disabled = True
        await interaction.response.edit_message(view=self)
        await interaction.followup.send(
            f"불참자 {counts[0]}명과 사유 신청 {counts[1]}건을 초기화했습니다. 사유방의 기존 메시지는 남습니다.",
            ephemeral=True,
        )


meeting_group = app_commands.Group(name="회의", description="회의 시작과 종료를 관리합니다.")


@bot.tree.command(name="사유초기화", description="소유자·등록 관리자: 이 서버의 불참자 명단과 사유를 초기화합니다.")
@app_commands.guild_only()
async def reset_meeting_reasons(interaction: discord.Interaction) -> None:
    if not can_use_notice_admin(interaction):
        await interaction.response.send_message("소유자 또는 등록된 관리자만 초기화할 수 있습니다.", ephemeral=True)
        return
    counts = reset_absence_data(interaction.guild.id)
    await interaction.response.send_message(
        f"불참자 {counts[0]}명과 사유 신청 {counts[1]}건을 초기화했습니다. 사유방의 기존 메시지는 남습니다. 회의 진행 상태는 유지됩니다.",
        ephemeral=True,
    )


async def change_meeting_state(interaction: discord.Interaction, starting: bool) -> None:
    await interaction.response.defer(ephemeral=True)
    lock = meeting_chat_feature.lock(interaction.guild.id)
    if lock.locked():
        await interaction.followup.send("회의 처리 중입니다. 잠시 후 다시 시도해 주세요.", ephemeral=True)
        return
    async with lock:
        await process_meeting_state(interaction, starting)


async def process_meeting_state(interaction: discord.Interaction, starting: bool) -> None:
    if not can_use_notice_admin(interaction):
        await interaction.followup.send("소유자 또는 등록된 관리자만 사용할 수 있습니다.", ephemeral=True)
        return
    guild_id = interaction.guild.id
    phase = meeting_phase(guild_id)
    if (starting and phase == "active") or (not starting and phase != "active"):
        await interaction.followup.send("이미 회의 중입니다." if starting else "진행 중인 회의가 없습니다.", ephemeral=True)
        return
    if starting:
        try:
            meeting_chat_feature.begin(guild_id)
        except ValueError as exc:
            await interaction.followup.send(str(exc), ephemeral=True)
            return
    settings = get_meeting_settings(guild_id)
    if starting and (settings.meeting_channel_id is None or settings.log_channel_id is None):
        await interaction.followup.send("먼저 회의방과 로그방을 등록해 주세요.", ephemeral=True)
        return
    channel = bot.get_channel(settings.notice_channel_id) if settings.notice_channel_id else None
    try:
        if channel is None and settings.notice_channel_id:
            channel = await bot.fetch_channel(settings.notice_channel_id)
        if not isinstance(channel, discord.TextChannel):
            await interaction.followup.send("공지방을 먼저 등록해 주세요.", ephemeral=True)
            return
        missing_ids = []
        if not starting:
            meeting_channel = interaction.guild.get_channel(settings.meeting_channel_id)
            if not isinstance(meeting_channel, (discord.VoiceChannel, discord.StageChannel)):
                await interaction.followup.send("회의방을 찾을 수 없습니다. 회의방을 다시 등록한 뒤 종료해 주세요.", ephemeral=True)
                return
            missing, _ = await get_meeting_non_participants(interaction.guild, settings.meeting_channel_id)
            missing_ids = [member.id for member in missing]
            try:
                meeting_chat_feature.validate_voice(meeting_channel)
                await meeting_chat_feature.cleanup(interaction.guild, settings)
                await meeting_chat_feature.close_voice(meeting_channel)
            except (ValueError, discord.HTTPException, asyncio.TimeoutError) as exc:
                logging.getLogger(__name__).exception("회의 종료 정리 실패")
                await interaction.followup.send("회의방 퇴장 또는 채팅 청소·잠금을 완료하지 못해 종료를 중단했습니다. 일부 작업은 이미 반영됐을 수 있습니다. 채널 관리·멤버 이동 등 봇 권한을 확인한 뒤 /회의 종료를 다시 실행해 주세요.", ephemeral=True)
                return
        
        set_meeting_phase(guild_id, "active" if starting else "ended")
        message = await channel.send(
            content="|| @everyone ||\n# 회의가 시작되었습니다" if starting else "회의가 종료되었습니다",
            embed=discord.Embed(description="신속히 참여해주세요", colour=discord.Colour.blurple()) if starting else None,
            view=None if starting else MeetingEndView(),
            allowed_mentions=discord.AllowedMentions(everyone=starting, users=False, roles=False),
        )
    except discord.HTTPException:
        set_meeting_phase(guild_id, phase)
        await interaction.followup.send("안내를 전송하지 못했습니다. 공지방 권한을 확인해 주세요.", ephemeral=True)
        return
    if not starting:
        save_warning_snapshot(guild_id, message.id, missing_ids)
        set_meeting_phase(guild_id, "ended", message.id)
    await interaction.followup.send(
        "회의를 시작했습니다. 입퇴장 로그를 켜고 사유 신청을 마감했습니다." if starting
        else f"회의를 종료하고 입퇴장 로그를 껐습니다. 종료 시점 미참여자 {len(missing_ids)}명을 저장했습니다. 종료 안내에서 경고 부여·사유 초기화를 할 수 있습니다.",
        ephemeral=True,
    )


@meeting_group.command(name="시작", description="회의를 시작하고 사유 신청을 마감하며 입퇴장 로그를 켭니다.")
@app_commands.guild_only()
async def start_meeting(interaction: discord.Interaction) -> None:
    await change_meeting_state(interaction, True)


@meeting_group.command(name="종료", description="회의를 종료하고 사유 초기화 버튼을 표시합니다.")
@app_commands.guild_only()
async def end_meeting(interaction: discord.Interaction) -> None:
    await change_meeting_state(interaction, False)


nickname_locks: dict[int, asyncio.Lock] = {}
nickname_pending: dict[int, set[int]] = {}
nickname_workers: dict[int, asyncio.Task] = {}
nickname_member_snapshots = {}


def nickname_database():
    connection = database()
    connection.execute("CREATE TABLE IF NOT EXISTS nickname_excluded_roles (guild_id INTEGER, role_id INTEGER, PRIMARY KEY(guild_id, role_id))")
    connection.execute("CREATE TABLE IF NOT EXISTS nickname_history (guild_id INTEGER, user_id INTEGER, base TEXT, applied TEXT, prefix TEXT, PRIMARY KEY(guild_id, user_id))")
    connection.execute("CREATE TABLE IF NOT EXISTS nickname_auto (guild_id INTEGER PRIMARY KEY)")
    connection.execute("CREATE TABLE IF NOT EXISTS nickname_prefixes (guild_id INTEGER, user_id INTEGER, prefix TEXT, PRIMARY KEY(guild_id,user_id,prefix))")
    connection.execute("INSERT OR IGNORE INTO nickname_prefixes SELECT guild_id,user_id,prefix FROM nickname_history WHERE prefix IS NOT NULL AND prefix != ''")
    connection.commit()
    return connection


def clean_nickname_base(value):
    pass
    value = (value or "").strip()
    while value.startswith(("『", "』")):
        if value.startswith("』"):
            value = value[1:].lstrip()
            continue
        depth, end = 0, None
        for index, char in enumerate(value):
            depth += (char == "『") - (char == "』")
            if depth == 0:
                end = index + 1
                break
        if end is None:
            break
        value = value[end:].lstrip()
    return value.replace("『", "").replace("』", "").strip()


def nickname_role_prefix(role):
    if role is None:
        return ""
    name = role.name.replace("『", "").replace("』", "").strip()
    return f"『 {name} 』 " if name else ""


def nickname_role_exclusions(guild_id, excluded):
    excluded = set(excluded)
    excluded.update(category_feature.ids(guild_id))
    excluded.update(category_feature.special.ids(guild_id))
    end_id = category_feature.special.end_id(guild_id)
    if end_id is not None:
        excluded.add(end_id)
    return excluded


def role_nickname(member, excluded, history, saved_prefixes=()):
    excluded = nickname_role_exclusions(member.guild.id, excluded)
    role = next((r for r in reversed(member.roles) if not r.is_default() and r.id not in excluded), None)
    base = member.nick
    if history:
        old_base, applied, prefix = history
        if base == applied:
            base = old_base
        else:
            
            
            known = sorted({p for p in (*saved_prefixes, prefix) if p}, key=len, reverse=True)
            while base and base != old_base:
                matched = next((p for p in known if base.startswith(p)), None)
                if matched is None:
                    break
                base = base[len(matched):] or None
    base = clean_nickname_base(base) if base is not None else None
    prefix = nickname_role_prefix(role)
    fallback = clean_nickname_base(member.global_name) or clean_nickname_base(member.name) or str(member.id)
    if base == "":
        base = fallback
    target = prefix + (base or fallback) if prefix else base
    return base, target, prefix


def saved_nickname_prefixes(guild_id, user_id):
    with closing(nickname_database()) as db:
        return [r[0] for r in db.execute("SELECT prefix FROM nickname_prefixes WHERE guild_id=? AND user_id=?", (guild_id,user_id))]


def save_nickname_history(guild_id, user_id, base, target, prefix):
    with closing(nickname_database()) as db, db:
        if prefix:
            db.execute("INSERT OR IGNORE INTO nickname_prefixes VALUES (?,?,?)", (guild_id,user_id,prefix))
        db.execute("INSERT INTO nickname_history VALUES (?,?,?,?,?) ON CONFLICT(guild_id,user_id) DO UPDATE SET base=excluded.base,applied=excluded.applied,prefix=excluded.prefix", (guild_id,user_id,base,target,prefix))


@bot.tree.command(name="닉변", description="역할 접두사를 유지하면서 자신의 닉네임만 변경합니다.")
@app_commands.guild_only()
@app_commands.describe(닉네임="역할명 없이 새 닉네임만 입력해 주세요")
async def change_own_nickname(interaction: discord.Interaction, 닉네임: app_commands.Range[str, 1, 32]):
    base = clean_nickname_base(닉네임)
    if not base or any(ord(c) < 32 or ord(c) == 127 for c in base):
        await interaction.response.send_message("공백이나 줄바꿈만 있는 닉네임은 사용할 수 없습니다.", ephemeral=True)
        return
    guild = interaction.guild
    lock = nickname_locks.setdefault(guild.id, asyncio.Lock())
    if lock.locked():
        await interaction.response.send_message("서버 닉네임을 갱신 중입니다. 잠시 후 다시 시도해 주세요.", ephemeral=True)
        return
    await interaction.response.defer(ephemeral=True)
    async with lock:
        member, me = guild.get_member(interaction.user.id), guild.me
        if member is None or me is None or not me.guild_permissions.manage_nicknames:
            await interaction.edit_original_response(content="서버 인원을 확인하지 못했거나 봇에 닉네임 관리 권한이 없습니다.")
            return
        if member.id == guild.owner_id or member.top_role >= me.top_role:
            await interaction.edit_original_response(content="Discord 권한 제한으로 서버 소유자 또는 봇 이상의 역할을 가진 분의 닉네임은 변경할 수 없습니다.")
            return
        with closing(nickname_database()) as db:
            excluded = {r[0] for r in db.execute("SELECT role_id FROM nickname_excluded_roles WHERE guild_id=?", (guild.id,))}
        excluded = nickname_role_exclusions(guild.id, excluded)
        role = next((r for r in reversed(member.roles) if not r.is_default() and r.id not in excluded), None)
        prefix = "" if member.id in get_notice_exemptions(guild.id) else nickname_role_prefix(role)
        target = prefix + base
        if len(target) > 32:
            await interaction.edit_original_response(content=f"역할명 포함 최대 32자입니다. 닉네임을 {max(0, 32-len(prefix))}자 이내로 입력해 주세요.")
            return
        try:
            if target != member.nick:
                await member.edit(nick=target, reason=f"본인 닉변 요청: {member.id}")
        except discord.HTTPException:
            await interaction.edit_original_response(content="닉네임을 변경하지 못했습니다. 봇 권한과 입력한 닉네임을 확인해 주세요.")
            return
        save_nickname_history(guild.id, member.id, base, target, prefix)
        await interaction.edit_original_response(content=f"닉네임을 변경했습니다: {discord.utils.escape_markdown(target)}", allowed_mentions=discord.AllowedMentions.none())


def nickname_auto_enabled(guild_id):
    with closing(nickname_database()) as db:
        return db.execute("SELECT 1 FROM nickname_auto WHERE guild_id=?", (guild_id,)).fetchone() is not None


async def run_nickname_updates(guild):
    import logging
    pending = nickname_pending.setdefault(guild.id, set())
    snapshots = nickname_member_snapshots.setdefault(guild.id, {})
    counts = {"변경": 0, "동일": 0, "권한·봇 제외": 0, "예외 제외": 0, "길이 초과": 0, "실패": 0}
    try:
        while pending:
            user_id = pending.pop()
            async with nickname_locks.setdefault(guild.id, asyncio.Lock()):
                
                member = snapshots.pop(user_id, None) or guild.get_member(user_id)
                if member is None:
                    try:
                        member = await guild.fetch_member(user_id)
                    except discord.HTTPException:
                        counts["실패"] += 1
                        continue
                me = guild.me
                if member.id in get_notice_exemptions(guild.id) or any(r.id in get_exemption_roles(guild.id) for r in member.roles):
                    counts["예외 제외"] += 1
                    continue
                if (me is None or member.bot or member.id == guild.owner_id
                    or not me.guild_permissions.manage_nicknames or member.top_role >= me.top_role):
                    counts["권한·봇 제외"] += 1
                    continue
                with closing(nickname_database()) as db:
                    excluded = {r[0] for r in db.execute("SELECT role_id FROM nickname_excluded_roles WHERE guild_id=?", (guild.id,))}
                    history = db.execute("SELECT base,applied,prefix FROM nickname_history WHERE guild_id=? AND user_id=?", (guild.id, user_id)).fetchone()
                base, target, prefix = role_nickname(member, excluded, history, saved_nickname_prefixes(guild.id,user_id))
                if target is not None and len(target) > 32:
                    counts["길이 초과"] += 1
                    continue
                if target == member.nick:
                    counts["동일"] += 1
                    continue
                try:
                    await member.edit(nick=target, reason="역할 변경에 따른 자동 닉네임 갱신")
                except discord.HTTPException as exc:
                    counts["실패"] += 1
                    logging.getLogger(__name__).warning("자동 닉네임 변경 실패: guild=%s user=%s status=%s code=%s", guild.id, user_id, exc.status, exc.code)
                    continue
                save_nickname_history(guild.id,user_id,base,target,prefix)
                counts["변경"] += 1
            await asyncio.sleep(0.5)
    except Exception:
        counts["실패"] += 1
        logging.getLogger(__name__).exception("자동 닉네임 작업 오류: guild=%s", guild.id)
    finally:
        nickname_workers.pop(guild.id, None)
    return counts


def queue_nickname_updates(guild, members):
    if not nickname_auto_enabled(guild.id):
        return
    snapshots = nickname_member_snapshots.setdefault(guild.id, {})
    for member in members:
        if not member.bot:
            snapshots[member.id] = member
            nickname_pending.setdefault(guild.id, set()).add(member.id)
    if guild.id not in nickname_workers:
        nickname_workers[guild.id] = asyncio.create_task(run_nickname_updates(guild))


@bot.event
async def on_member_update(before: discord.Member, after: discord.Member):
    await antiraid_feature.enforce(after)
    if is_suspended(after.id):
        return
    if after.guild.id in antiraid_feature.automation_paused:
        return
    
    if {r.id for r in before.roles} != {r.id for r in after.roles}:
        queue_nickname_updates(after.guild, [after])
        category_feature.queue(after.guild, after)


@bot.event
async def on_member_join(member: discord.Member):
    await antiraid_feature.enforce(member)
    if is_suspended(member.id):
        return
    if member.guild.id in antiraid_feature.automation_paused:
        return
    queue_nickname_updates(member.guild, [member])
    category_feature.queue(member.guild, member)
    if member.guild.id in donation_feature.role_guilds():
        async with donation_feature.lock:
            try:
                await donation_feature.update_rank_roles(member.guild.id)
            except (ValueError, discord.HTTPException):
                import logging
                logging.getLogger(__name__).warning('후원 역할 재입장 갱신 실패: %s', member.guild.id)


@bot.event
async def on_guild_role_update(before: discord.Role, after: discord.Role):
    await antiraid_feature.role_changed(after)
    if after.guild.id in antiraid_feature.automation_paused:
        return
    category_feature.queue(after.guild)
    if before.name != after.name or before.position != after.position:
        queue_nickname_updates(after.guild, after.guild.members)


@bot.event
async def on_guild_role_delete(role: discord.Role):
    if role.guild.id in antiraid_feature.automation_paused:
        return
    category_feature.configure(role.guild.id, [role.id], False)
    category_feature.queue(role.guild)
    queue_nickname_updates(role.guild, role.guild.members)


@bot.event
async def on_guild_role_create(role: discord.Role):
    if role.guild.id in antiraid_feature.automation_paused:
        return
    category_feature.queue(role.guild)


@bot.event
async def on_ready():
    voice_activity_feature.start()
    request_safety_feature.schedule_startup(run_startup_updates)


async def run_startup_updates():
    for guild in bot.guilds:
        category_feature.queue(guild)
        worker = category_feature.workers.get(guild.id)
        if worker is not None:
            await worker
        worker = category_feature.special.workers.get(guild.id)
        if worker is not None:
            await worker
        await asyncio.sleep(5)
        queue_nickname_updates(guild, guild.members)
        worker = nickname_workers.get(guild.id)
        if worker is not None:
            await worker
        await asyncio.sleep(5)
    for guild_id in donation_feature.role_guilds():
        async with donation_feature.lock:
            try:
                await donation_feature.update_rank_roles(guild_id)
            except (ValueError, discord.HTTPException):
                logging.getLogger(__name__).warning('시작 후원 역할 갱신 실패: %s', guild_id)
        await asyncio.sleep(5)


def nickname_exception_ids(guild_id: int) -> list[int]:
    with closing(nickname_database()) as db:
        return [row[0] for row in db.execute(
            "SELECT role_id FROM nickname_excluded_roles WHERE guild_id=? ORDER BY rowid", (guild_id,))]


@bot.tree.command(name="역할예외설정", description="닉네임에서 제외할 역할을 누적 추가합니다.")
@app_commands.guild_only()
async def nickname_exceptions(interaction: discord.Interaction,
    역할1: discord.Role | None = None, 역할2: discord.Role | None = None,
    역할3: discord.Role | None = None, 역할4: discord.Role | None = None,
    역할5: discord.Role | None = None, 역할6: discord.Role | None = None,
    역할7: discord.Role | None = None, 역할8: discord.Role | None = None,
    역할9: discord.Role | None = None, 역할10: discord.Role | None = None):
    if not is_owner(interaction):
        await interaction.response.send_message("봇 소유자 또는 서버 소유자만 사용할 수 있습니다.", ephemeral=True)
        return
    lock = nickname_locks.setdefault(interaction.guild.id, asyncio.Lock())
    if lock.locked():
        await interaction.response.send_message("닉네임 변경 중입니다. 완료 후 설정해 주세요.", ephemeral=True)
        return
    roles = {r.id: r for r in (역할1, 역할2, 역할3, 역할4, 역할5, 역할6, 역할7, 역할8, 역할9, 역할10) if r is not None}
    if any(r.guild.id != interaction.guild.id for r in roles.values()):
        await interaction.response.send_message("현재 서버의 역할만 선택해 주세요.", ephemeral=True)
        return
    if not roles:
        await interaction.response.send_message("추가할 역할을 선택해 주세요. 목록은 /예외역할목록, 제거는 /역할예외제거로 할 수 있습니다.", ephemeral=True)
        return
    with closing(nickname_database()) as db, db:
        before = db.total_changes
        db.executemany("INSERT OR IGNORE INTO nickname_excluded_roles VALUES (?,?)", [(interaction.guild.id, rid) for rid in roles])
        added = db.total_changes - before
    await interaction.response.send_message(
        f"역할 닉네임 예외 {added}개를 추가했습니다. 기존 목록은 유지되며 중복 역할은 제외됩니다."
        + "\n자동 갱신이 켜져 있으면 바로 반영됩니다. 처음에는 /역할닉설정을 실행해 주세요.",
        ephemeral=True, allowed_mentions=discord.AllowedMentions.none())
    if added:
        queue_nickname_updates(interaction.guild, interaction.guild.members)


@bot.tree.command(name="예외역할목록", description="역할 닉네임 예외 목록을 번호순으로 확인합니다.")
@app_commands.guild_only()
async def nickname_exception_list(interaction: discord.Interaction):
    if not can_use_notice_admin(interaction):
        await interaction.response.send_message("소유자 또는 등록된 관리자만 사용할 수 있습니다.", ephemeral=True)
        return
    roles = nickname_exception_ids(interaction.guild.id)
    if not roles:
        await interaction.response.send_message("등록된 예외 역할이 없습니다.", ephemeral=True)
        return
    await interaction.response.defer(ephemeral=True)
    for start in range(0, len(roles), 20):
        lines = []
        for number, role_id in enumerate(roles[start:start + 20], start + 1):
            label = f"<@&{role_id}>" if interaction.guild.get_role(role_id) else f"삭제된 역할 ({role_id})"
            lines.append(f"{number}. {label}")
        await interaction.followup.send(
            "역할 닉네임 예외 목록\n" + "\n".join(lines)
            + "\n제거: /역할예외제거 번호 · 제거 후 번호는 다시 매겨집니다.",
            ephemeral=True, allowed_mentions=discord.AllowedMentions.none())


@bot.tree.command(name="역할예외제거", description="번호에 해당하는 역할 닉네임 예외를 제거합니다.")
@app_commands.guild_only()
async def nickname_exception_remove(interaction: discord.Interaction, 번호: app_commands.Range[int, 1]):
    if not is_owner(interaction):
        await interaction.response.send_message("봇 소유자 또는 서버 소유자만 사용할 수 있습니다.", ephemeral=True)
        return
    lock = nickname_locks.setdefault(interaction.guild.id, asyncio.Lock())
    if lock.locked():
        await interaction.response.send_message("닉네임 변경 중입니다. 완료 후 설정해 주세요.", ephemeral=True)
        return
    async with lock:
        roles = nickname_exception_ids(interaction.guild.id)
        if 번호 < 1 or 번호 > len(roles):
            await interaction.response.send_message("해당 번호가 없습니다. /예외역할목록에서 현재 번호를 확인해 주세요.", ephemeral=True)
            return
        role_id = roles[번호 - 1]
        with closing(nickname_database()) as db, db:
            db.execute("DELETE FROM nickname_excluded_roles WHERE guild_id=? AND role_id=?", (interaction.guild.id, role_id))
    await interaction.response.send_message(
        f"{번호}번 <@&{role_id}> 역할을 예외에서 제거했습니다. 남은 번호는 /예외역할목록에서 확인해 주세요.",
        ephemeral=True, allowed_mentions=discord.AllowedMentions.none())
    queue_nickname_updates(interaction.guild, interaction.guild.members)


@bot.tree.command(name="역할닉설정", description="최상위 역할 닉네임을 적용하고 역할 변경 시 자동 갱신을 켭니다.")
@app_commands.guild_only()
async def apply_role_nicknames(interaction: discord.Interaction):
    if not is_owner(interaction):
        await interaction.response.send_message("봇 소유자 또는 서버 소유자만 사용할 수 있습니다.", ephemeral=True)
        return
    guild = interaction.guild
    me = guild.me
    if me is None or not me.guild_permissions.manage_nicknames:
        await interaction.response.send_message("봇에 닉네임 관리 권한을 부여해 주세요.", ephemeral=True)
        return
    lock = nickname_locks.setdefault(guild.id, asyncio.Lock())
    if lock.locked():
        await interaction.response.send_message("이미 이 서버의 닉네임을 변경 중입니다.", ephemeral=True)
        return
    await interaction.response.defer(ephemeral=True)
    async with lock:
        with closing(nickname_database()) as db, db:
            db.execute("INSERT OR IGNORE INTO nickname_auto VALUES (?)", (guild.id,))
        try:
            members = await asyncio.wait_for(guild.chunk(cache=True), timeout=60)
        except (discord.HTTPException, asyncio.TimeoutError, discord.ClientException):
            try:
                members = [member async for member in guild.fetch_members(limit=None)]
            except (discord.HTTPException, discord.ClientException) as exc:
                await interaction.edit_original_response(content=f"자동 갱신은 켰지만 인원 조회에 실패했습니다 ({type(exc).__name__}). Server Members Intent와 호스팅 로그를 확인해 주세요.")
                return
        with closing(nickname_database()) as db:
            excluded = {r[0] for r in db.execute("SELECT role_id FROM nickname_excluded_roles WHERE guild_id=?", (guild.id,))}
            history = {r[0]: r[1:] for r in db.execute("SELECT user_id,base,applied,prefix FROM nickname_history WHERE guild_id=?", (guild.id,))}
        counts = {"변경": 0, "동일": 0, "권한·봇 제외": 0, "예외 제외": 0, "길이 초과": 0, "실패": 0}
        started = time.monotonic()
        processed = 0
        for member in members:
            if time.monotonic() - started > 660:
                break
            processed += 1
            if member.id in get_notice_exemptions(guild.id) or any(r.id in get_exemption_roles(guild.id) for r in member.roles):
                counts["예외 제외"] += 1
                continue
            if member.bot or member.id == guild.owner_id or member.top_role >= me.top_role:
                counts["권한·봇 제외"] += 1
                continue
            base, target, prefix = role_nickname(member, excluded, history.get(member.id), saved_nickname_prefixes(guild.id,member.id))
            if target is not None and len(target) > 32:
                counts["길이 초과"] += 1
                continue
            if target == member.nick:
                counts["동일"] += 1
                continue
            try:
                
                await asyncio.wait_for(member.edit(nick=target, reason=f"역할닉설정: {interaction.user.id}"), timeout=60)
            except (discord.HTTPException, asyncio.TimeoutError):
                counts["실패"] += 1
                continue
            save_nickname_history(guild.id,member.id,base,target,prefix)
            counts["변경"] += 1
            await asyncio.sleep(0.5)
        result = "자동 갱신을 켰습니다. 역할 변경 시 닉네임이 갱신되며 재시작 후에도 유지됩니다.\n" + " / ".join(f"{key}: {value}명" for key, value in counts.items())
        if processed < len(members):
            result += f"\n시간 제한으로 {len(members) - processed}명은 미처리했습니다. 다시 실행하면 이어서 적용됩니다."
        result += "\n32자를 넘는 닉네임은 자르지 않고 건너뜁니다. 역할이 없으면 이 기능이 붙인 접두사만 제거합니다."
        await interaction.edit_original_response(content=result, allowed_mentions=discord.AllowedMentions.none())


bot.tree.add_command(meeting_group)
bot.tree.add_command(admin_group)

import request_safety
request_safety_feature = request_safety.install(bot, database)

import antiraid
antiraid_feature = antiraid.install(bot, database, is_owner)

import meeting_chat
meeting_chat_feature = meeting_chat.install(bot, database, is_owner, get_meeting_settings)

import donations
donation_feature = donations.install(bot, database, is_bot_administrator)

import role_categories
category_feature = role_categories.install(bot, database, is_owner, get_notice_exemptions, get_exemption_roles, queue_nickname_updates)

import lawless
lawless_feature = lawless.install(bot, database, is_owner, can_use_notice_admin)

import deputies
deputy_feature = deputies.install(bot, database, is_bot_administrator)

import voice_activity
voice_activity_feature = voice_activity.install(bot, database, can_use_notice_admin)


async def reconcile_backup_settings(guild):
    problems = []
    nickname_result = "역할 닉네임 자동 설정이 꺼져 있습니다. /역할닉설정으로 켜 주세요."
    async with donation_feature.lock:
        try:
            await donation_feature.update_rank_roles(guild.id)
        except (ValueError, discord.HTTPException) as exc:
            problems.append(f"후원 역할: {exc}")
        config = donation_feature.store.settings(guild.id)
        if config['ranking_channel'] and config['ranking_template']:
            try:
                await donation_feature.update_ranking(guild.id)
            except (ValueError, discord.HTTPException) as exc:
                problems.append(f"후원 랭킹 메시지: {exc}")
    category_feature.queue(guild)
    try:
        for feature in (category_feature, category_feature.special):
            worker = feature.workers.get(guild.id)
            if worker is not None:
                await worker
        if nickname_auto_enabled(guild.id):
            try:
                members = [member async for member in guild.fetch_members(limit=None)]
                queue_nickname_updates(guild, members)
                worker = nickname_workers.get(guild.id)
                if worker is not None:
                    counts = await worker
                    nickname_result = "닉네임: " + " / ".join(f"{key} {value}명" for key,value in counts.items())
            except (discord.HTTPException, discord.ClientException) as exc:
                nickname_result = f"닉네임 인원 조회 실패 ({type(exc).__name__}). /역할닉설정을 다시 실행해 주세요."
    except asyncio.CancelledError:
        workers = []
        for feature in (category_feature, category_feature.special):
            worker = feature.workers.get(guild.id)
            if worker is not None:
                worker.cancel()
                workers.append(worker)
            feature.pending.pop(guild.id, None)
            feature.full.discard(guild.id)
        worker = nickname_workers.get(guild.id)
        if worker is not None:
            worker.cancel()
            workers.append(worker)
        nickname_pending.pop(guild.id, None)
        nickname_member_snapshots.pop(guild.id, None)
        if workers:
            await asyncio.gather(*workers, return_exceptions=True)
        raise
    config = lawless_feature.settings(guild.id)
    if config:
        try:
            channel = await lawless_feature.channel(guild, config['channel_id'])
            await lawless_feature.ensure_notice(channel, guild.id, config)
            await lawless_feature.set_writable(channel, config['is_open'])
        except (ValueError, discord.HTTPException) as exc:
            problems.append(f"무법지대 공지: {exc}")
    try:
        await voice_activity_feature.update(guild)
    except (ValueError, discord.HTTPException) as exc:
        problems.append(f"통방 활동률: {exc}")
    return "기존 자동 기능 갱신 처리 완료.\n" + nickname_result + (" 확인 필요: " + " / ".join(problems)[:700] if problems else "")


antiraid_feature.reconcile_settings = reconcile_backup_settings

import settings_panel
settings_panel_feature = settings_panel.install(bot, globals())


for command in bot.tree.walk_commands():
    command.description = '·'
    if isinstance(command, app_commands.Command):
        app_commands.describe(**{p.name: '·' for p in command.parameters})(command)


async def run_bot(token):
    async with bot:
        await request_safety_feature.wait_to_start()
        await bot.start(token)


if __name__ == "__main__":
    token = os.getenv("DISCORD_TOKEN")
    if not token or token == "붙여넣을_봇_토큰":
        raise RuntimeError(f"{ENVIRONMENT_PATH} 파일에 DISCORD_TOKEN을 설정해 주세요.")
    discord.utils.setup_logging()
    try:
        asyncio.run(run_bot(token))
    except KeyboardInterrupt:
        pass
