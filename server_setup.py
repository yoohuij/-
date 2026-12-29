"""Name-based reconciliation shared by the two bots."""
import asyncio
from datetime import datetime, timedelta, timezone
from collections import Counter
import io
import json
import logging
from contextlib import closing

import discord
from discord import app_commands
import backup_settings
import member_logs

QUIET = discord.AllowedMentions.none()
LOG = logging.getLogger(__name__)
OPTIONS = ('topic','nsfw','slowmode_delay','default_auto_archive_duration',
           'default_thread_slowmode_delay','bitrate','user_limit','rtc_region')


async def fetch_channels(guild):
    """Keep unsupported channels visible to the planner, but never edit them."""
    try:
        return await guild.fetch_channels()
    except discord.InvalidData:
        from types import SimpleNamespace
        payload = await guild._state.http.get_all_guild_channels(guild.id)
        factories = {0: discord.TextChannel, 2: discord.VoiceChannel,
                     4: discord.CategoryChannel, 13: discord.StageChannel}
        channels = []
        for row in payload:
            kind = int(row['type'])
            if kind in factories:
                channel = factories[kind](guild=guild, state=guild._state, data=row)
            else:
                parent = row.get('parent_id')
                channel = SimpleNamespace(id=int(row['id']), name=row.get('name') or str(row['id']),
                                          type=SimpleNamespace(value=kind),
                                          category_id=int(parent) if parent else None)
            channels.append(channel)
        return channels


def panel_names(data):
    """Keep explicit names for panel fields. Legacy backups have the same names in their inventory."""
    roles = {r['id']: r['name'] for r in data['roles']}
    channels = {c['id']: c for c in data['channels']}
    refs = {}
    for table, fields in backup_settings.CONFIG.items():
        for row in data.get('settings', {}).get(table, []):
            columns = dict(fields)
            if table == 'meeting_deputies' and row.get('kind') == 'role':
                columns['target_id'] = 'roles'
            for col, kind in columns.items():
                old = row.get(col)
                if old is None:
                    continue
                if kind == 'roles' and old in roles:
                    refs.setdefault(kind, {})[str(old)] = roles[old]
                elif kind == 'channels' and old in channels:
                    c = channels[old]
                    refs.setdefault(kind, {})[str(old)] = [
                        c['type'], c['name'], channels.get(c['category'], {}).get('name')]
    return refs


class Plan:
    def __init__(self, guild, source, data, roles, channels):
        self.guild, self.source, self.data = guild, source, data
        self.roles = {}
        self.channels = {}
        self.delete = []
        self.removed = 0
        self.old_logs = None
        self.protected = []
        self.create = []
        self.managed = {}
        if not data.get('members') or not any(r['id'] == source for r in data['roles']):
            raise ValueError('저장본이 불완전합니다.')
        saved_roles = [r for r in data['roles'] if not r['managed'] and r['id'] != source]
        live_roles = [r for r in roles if not r.managed and not r.is_default()]
        counts = Counter(r['name'] for r in saved_roles) | Counter(r.name for r in live_roles)
        self.duplicates = {name for name, count in counts.items() if count > 1}
        self.skip_ids = {r['id'] for r in saved_roles if r['name'] in self.duplicates}
        self.saved_roles = {r['name']: r for r in saved_roles if r['id'] not in self.skip_ids}
        self.skipped = ['중복 역할 · '+name for name in sorted(self.duplicates)]
        for r in roles:
            if r.is_default():
                self.roles[source] = r
            elif r.managed:
                self.protected.append(r)
                for old in data['roles']:
                    if old['managed'] and old['name'] == r.name and sum(x.name == r.name for x in roles) == 1:
                        self.managed[old['id']] = r
        for name, row in self.saved_roles.items():
            matches = [r for r in live_roles if r.name == name]
            if matches:
                self.roles[row['id']] = matches[0]
            else:
                self.create.append(('역할', name))
        for r in live_roles:
            if r.name in self.duplicates:
                self.protected.append(r)
            elif r.name not in self.saved_roles:
                (self.delete if r < guild.me.top_role else self.protected).append(r)

        parents = {c['id']: c['name'] for c in data['channels'] if c['type'] == 4}
        current = {c.id: c.name for c in channels if c.type.value == 4}
        def key(c):
            return c['type'], c['name'], parents[c['category']] if c['category'] else None
        # Never drop a deny rule when its role cannot be matched.
        self.held = {c['id'] for c in data['channels'] if any(
            is_role and uid in self.skip_ids and deny for uid,is_role,allow,deny in c['overwrites'])}
        self.held.update(c['id'] for c in data['channels'] if c['category'] in self.held)
        self.skipped.extend('중복 역할 접근 제한으로 유지 · '+c['name']
                            for c in data['channels'] if c['id'] in self.held)
        supported = [c for c in channels if c.type.value in (0, 2, 4, 13)]
        excluded = [c for c in channels if c.type.value not in (0, 2, 4, 13)]
        self.protected.extend(excluded)
        saved, live = {}, {}
        for row in data['channels']:
            saved.setdefault(key(row), []).append(row)
        for c in supported:
            live.setdefault((c.type.value, c.name, current.get(c.category_id)), []).append(c)
        keys = set(saved) | set(live)
        ambiguous = {k for k in keys if len(saved.get(k, [])) > 1 or len(live.get(k, [])) > 1}
        parents_ambiguous = {k[1] for k in ambiguous if k[0] == 4}
        ambiguous.update(k for k in keys if k[2] in parents_ambiguous)
        # Match exact paths first. Move a channel only if the remaining pair is unique.
        for k in keys - ambiguous:
            if k in saved and k in live:
                self.channels[saved[k][0]['id']] = live[k][0]
        for pair in {k[:2] for k in keys}:
            paths = {k for k in keys if k[:2] == pair}
            pending = [k for k in paths if k in saved and k not in live]
            extra = [k for k in paths if k in live and k not in saved]
            if paths & ambiguous:
                ambiguous.update(pending + extra)
            elif pending and extra:
                if len(pending) == len(extra) == 1:
                    self.channels[saved[pending[0]][0]['id']] = live[extra[0]][0]
                else:
                    ambiguous.update(pending + extra)
        self.saved = {k:group[0] for k,group in saved.items() if k not in ambiguous}
        self.channel_skips = []
        for k in sorted(ambiguous, key=str):
            self.held.update(c['id'] for c in saved.get(k, []))
            label = '카테고리' if k[0] == 4 else '채널'
            self.channel_skips.append(f'{label} · {k[2] or "최상위"} / {k[1]}')
        self.skipped.extend('중복 경로 · '+name for name in self.channel_skips)
        for k,row in self.saved.items():
            if row['id'] not in self.channels and row['id'] not in self.held:
                self.create.append(('카테고리' if k[0] == 4 else '채널', k[1]))
        used = {c.id for c in self.channels.values()}
        protected_parents = {c.category_id for c in excluded}
        protected_parents.update(c.category_id for uid,c in self.channels.items() if uid in self.held)
        protected_parents.update(c.category_id for k in ambiguous for c in live.get(k, []))
        for k,group in live.items():
            for c in group:
                if c.id not in used:
                    (self.protected if k in ambiguous or c.id in protected_parents else self.delete).append(c)
        self.delete.sort(key=lambda obj: 2 if isinstance(obj, discord.Role) else int(obj.type.value == 4))
        self.signature = (sorted((r.id,r.name,r.position,r.permissions.value,r.managed) for r in roles),
                          sorted((c.id,c.name,c.category_id,c.type.value) for c in channels),
                          sorted(x.id for x in self.delete), guild.me.top_role.id)

    def maps(self):
        maps = {'roles': {str(k): v.id for k,v in {**self.roles, **self.managed}.items()},
                'channels': {str(k): v.id for k,v in self.channels.items()}}
        refs = self.data.get('panel_names') or panel_names(self.data)
        for old, name in refs.get('roles', {}).items():
            if name in self.saved_roles:
                maps['roles'][old] = self.roles[self.saved_roles[name]['id']].id
        for old, key in refs.get('channels', {}).items():
            if tuple(key) in self.saved and self.saved[tuple(key)]['id'] in self.channels:
                maps['channels'][old] = self.channels[self.saved[tuple(key)]['id']].id
        return maps

    def preview(self):
        rows = [f'삭제 · {getattr(x, "type", "역할")} · {x.name} ({x.id})' for x in self.delete]
        rows += [f'생성 · {kind} · {name}' for kind,name in self.create]
        rows += [f'보호 · {x.name}' for x in self.protected]
        rows.extend('건너뜀 · '+note for note in self.skipped)
        return '\n'.join(rows) or '생성·삭제 없음'

    async def apply(self, feature):
        guild, data = self.guild, self.data
        reason = '소유주 확인 · /세팅'
        notes = self.skipped.copy()
        settings = data.get('settings', {})
        automatic = set(data.get('automatic_roles', []))
        if not hasattr(feature, 'refresh_settings'):
            automatic = set()
        members = {m.id:m async for m in guild.fetch_members(limit=None)}
        if not members:
            raise ValueError('멤버 목록을 읽지 못했습니다.')
        # Never grant elevated permissions to unknown holders of a same-name role.
        for r in data['roles']:
            role = self.roles.get(r['id'])
            if role and not role.is_default() and role < guild.me.top_role:
                if r['permissions'] & ~role.permissions.value and any(
                    role in m.roles and (feature.blocked(m.id) or r['id'] not in data['members'].get(str(m.id), []))
                    for m in members.values()):
                    raise ValueError(f"권한이 늘어나는 역할에 저장본 외 보유자가 있습니다 · {r['name']}")
        for r in sorted(data['roles'], key=lambda x:x['position']):
            if r['managed'] or r['id'] in self.skip_ids:
                continue
            role = self.roles.get(r['id'])
            if role and not role.is_default() and role >= guild.me.top_role:
                notes.append('상위 역할 유지 · '+role.name)
                continue
            opts = dict(permissions=discord.Permissions(r['permissions']))
            if r['id'] != self.source:
                opts.update(name=r['name'], colour=discord.Colour(r['colour']),
                            hoist=r['hoist'], mentionable=r['mentionable'])
            if role is None:
                role = await guild.create_role(**opts, reason=reason)
            else:
                changes = {k:v for k,v in opts.items() if getattr(role,k) != v}
                if changes:
                    role = await role.edit(**changes, reason=reason)
            self.roles[r['id']] = role

        creators = {0:guild.create_text_channel, 2:guild.create_voice_channel,
                    4:guild.create_category, 13:guild.create_stage_channel}
        ordered = sorted(data['channels'], key=lambda c:(c['type'] != 4, c['position']))
        for row in ordered:
            if row["id"] in self.held:
                continue
            channel = self.channels.get(row['id'])
            ow = {role: rule for role, rule in (channel.overwrites.items() if channel else ())
                  if isinstance(role, discord.Role) and role.name in self.duplicates}
            for uid, isrole, allow, deny in row['overwrites']:
                if isrole:
                    if uid in self.skip_ids:
                        continue
                    target = self.roles.get(uid) or self.managed.get(uid)
                    if target is None:
                        if deny:
                            raise ValueError('채널 접근 제한 역할 연결 불가 · '+row['name'])
                        notes.append('연동 역할 누락 · '+row['name'])
                        continue
                else:
                    target = members.get(uid)
                    if target is None:
                        continue
                ow[target] = discord.PermissionOverwrite.from_pair(discord.Permissions(allow), discord.Permissions(deny))
            opts = {k:row[k] for k in OPTIONS if k in row}
            if 'bitrate' in opts:
                opts['bitrate'] = min(opts['bitrate'], guild.bitrate_limit)
            if row['type'] != 4:
                opts['category'] = self.channels.get(row['category'])
            opts['overwrites'] = ow
            if channel is None:
                channel = await creators[row['type']](row['name'], **opts, reason=reason)
            else:
                changes = {k:v for k,v in opts.items() if
                           (channel.category_id != getattr(v,'id',None) if k == 'category'
                            else getattr(channel,k,None) != v)}
                if changes:
                    channel = await channel.edit(**changes, reason=reason)
            self.channels[row['id']] = channel

        maps = self.maps()
        if settings:
            applicable = dict(settings)
            for table, fields in backup_settings.CONFIG.items():
                for record in settings.get(table, []):
                    refs = dict(fields)
                    if table == 'meeting_deputies' and record.get('kind') == 'role':
                        refs['target_id'] = 'roles'
                    if any(record.get(col) in (self.skip_ids if kind == 'roles' else self.held)
                           for col,kind in refs.items()):
                        applicable.pop(table, None)
                        notes.append('중복 역할 관련 설정 유지 · '+table)
                        break
            summary = backup_settings.apply(feature.database, guild.id, applicable, maps, moving=self.source != guild.id)
        else:
            summary = '구버전 저장본에 설정 패널 정보 없음 · 원본에서 /저장 필요'
        if self.source == guild.id:
            feature.save_maps(guild.id, maps)
        for uid, ids in data['members'].items():
            m = members.get(int(uid))
            if m is None or feature.blocked(m.id):
                continue
            wanted = [self.roles[i] for i in ids if i in self.roles and i not in automatic
                      and i != self.source and self.roles[i] < guild.me.top_role and self.roles[i] not in m.roles]
            if wanted:
                try:
                    await m.add_roles(*wanted, reason=reason)
                except discord.HTTPException:
                    notes.append(f'역할 부여 실패 · {uid}')
        # Defer irreversible removal until all replacements and panel bindings exist.
        if self.old_logs is not None:
            new_logs = await feature.bot.member_log_service.create_channels(
                guild, fresh=True, previous_logs=self.old_logs)
            summary += '\n입퇴장 로그 등록 완료 · ' + ' / '.join(c.mention for c in new_logs)
        if '연결 불가' in summary or not settings or any(n.startswith('역할 부여 실패') for n in notes):
            notes.append('패널 연결 또는 역할 반영 미완료로 삭제 보류')
        else:
            latest_roles = {r.id:r for r in await guild.fetch_roles()} if self.delete else {}
            latest_channels = {c.id:c for c in await fetch_channels(guild)} if self.delete else {}
            for obj in self.delete:
                live = latest_roles.get(obj.id) or latest_channels.get(obj.id)
                if live is None:
                    continue
                if (live.name != obj.name or getattr(live, 'category_id', None) != getattr(obj, 'category_id', None)
                        or getattr(live, 'type', None) != getattr(obj, 'type', None)
                        or (isinstance(live, discord.Role) and (live.managed or live >= guild.me.top_role))):
                    notes.append('실행 중 변경되어 삭제 보류 · '+obj.name)
                    continue
                try:
                    await obj.delete(reason=reason)
                    self.removed += 1
                except discord.NotFound:
                    continue
                except discord.HTTPException:
                    notes.append('삭제 실패 · '+obj.name)
        return await self.finish(feature, summary, notes)

    async def finish(self, feature, summary, notes):
        guild = self.guild
        fresh = {r.id:r for r in await guild.fetch_roles()}
        order = [fresh[self.roles[r['id']].id] for r in sorted(self.saved_roles.values(), key=lambda r:r['position'])]
        order = [r for r in order if r < guild.me.top_role]
        positions = sorted(r.position for r in order)
        if positions != [r.position for r in order]:
            try:
                await guild.edit_role_positions(positions=dict(zip(order,positions)), reason='/세팅 역할 순서')
            except discord.HTTPException:
                notes.append('역할 순서 확인 필요')
        live = {c.id:c for c in await fetch_channels(guild)}
        for row in sorted(self.saved.values(), key=lambda c:(c['type'] != 4,c['position'])):
            if row['id'] in self.held:
                continue
            c = live.get(self.channels[row['id']].id)
            if c and c.position != row['position']:
                try:
                    await c.edit(position=row['position'], reason='/세팅 위치')
                except discord.HTTPException:
                    notes.append('위치 확인 · '+c.name)
        try:
            if hasattr(feature, 'refresh_settings'):
                summary += '\n' + (await feature.refresh_settings(guild) or '')
            elif getattr(feature.bot, 'setup_panel', None):
                notes.extend(await feature.bot.setup_panel.refresh(guild, {'first','second','third','supporter','ranking_channel'}))
        except Exception:
            LOG.exception('자동 기능 갱신 실패')
            notes.append('자동 기능 갱신 확인 필요')
        old = set(map(int, self.data['members'])) - set(self.data.get('bot_ids', []))
        current = {m.id:m.bot async for m in guild.fetch_members(limit=None)}
        old -= {uid for uid,bot in current.items() if bot}
        now = {uid for uid,bot in current.items() if not bot}
        if 'bot_ids' not in self.data:
            notes.append('구버전 저장본은 퇴장한 봇도 미입장에 포함될 수 있음')
        if self.protected or self.data.get('unsupported'):
            notes.append('관리형·상위 역할 및 미지원 채널은 보호됨')
        summary = f'생성 {len(self.create)}개 · 삭제 {self.removed}/{len(self.delete)}개\n' + summary
        return summary, notes, sorted(old-now), sorted(now-old)


def report(summary, notes, missing, added):
    pages = []
    for label, ids in [('저장본에만 있음 · 미입장', missing), ('현재 서버에만 있음 · 추가', added)]:
        for offset in range(0,len(ids),40):
            pages.append((label, ids[offset:offset+40]))
    if not pages:
        pages.append(('변동 없음', []))
    embeds = []
    for i,(label,ids) in enumerate(pages,1):
        embed = discord.Embed(title=f'세팅 결과 · 미입장 {len(missing)}명 · 추가 {len(added)}명',
                              colour=discord.Colour.orange() if notes else discord.Colour.green())
        embed.description = f'**{label}**\n' + '\n'.join(f'<@{uid}> ({uid})' for uid in ids)
        if i == 1:
            embed.add_field(name='설정 패널', value=summary[:1000] or '적용 완료', inline=False)
            if notes:
                embed.add_field(name='확인 사항', value='\n'.join(notes)[:1000], inline=False)
        embed.set_footer(text=f'{i}/{len(pages)} · 봇 제외 · 알림 없음')
        embeds.append(embed)
    return embeds


class Pages(discord.ui.View):
    def __init__(self, embeds, owner):
        super().__init__(timeout=840)
        self.embeds, self.owner, self.page = embeds, owner, 0

    async def interaction_check(self, interaction):
        return interaction.user.id == self.owner

    async def show(self, interaction, delta):
        self.page = (self.page + delta) % len(self.embeds)
        await interaction.response.edit_message(embed=self.embeds[self.page], view=self, allowed_mentions=QUIET)

    @discord.ui.button(label='이전')
    async def prev(self, interaction, button):
        await self.show(interaction, -1)

    @discord.ui.button(label='다음')
    async def nxt(self, interaction, button):
        await self.show(interaction, 1)


async def plan_for(feature, guild, source, data):
    perms = guild.me.guild_permissions
    if not (perms.manage_roles and perms.manage_channels):
        raise ValueError('역할·채널 관리 권한이 필요합니다.')
    roles = await guild.fetch_roles()
    channels = await fetch_channels(guild)
    rooms = getattr(getattr(feature.bot, 'personal_voice', None), 'rooms', {})
    parents = {c.category_id for c in channels if c.id in rooms}
    channels = [c for c in channels if c.id not in rooms]
    member_logs.exclude_logs(data)
    protected_parents = {c.category_id for c in channels if c.type.value not in (0, 2, 4, 13)}
    protected_parents.update(parents)
    logs = [c for c in channels if c.type.value in (0, 4) and c.id not in protected_parents
            and member_logs.is_log_name(c.name)]
    ids = {c.id for c in logs}
    plan = Plan(guild, source, data, roles, [c for c in channels if c.id not in ids])
    plan.delete = [c for c in plan.delete if c.id not in parents]
    plan.old_logs = sorted(logs, key=lambda c: (c.type.value, c.id))
    # A shared category does not make its unrelated children log channels.
    other = [c for c in plan.delete if getattr(c, 'category_id', None) in ids]
    plan.protected.extend(other)
    plan.delete = [c for c in plan.delete if c not in other]
    plan.delete[:0] = plan.old_logs
    plan.create.append(('카테고리', member_logs.LOG_CATEGORY))
    plan.create.extend(('채널', name) for name in member_logs.LOG_CHANNELS)
    plan.signature += ([(c.id,c.name,c.category_id,c.type.value) for c in plan.old_logs],)
    return plan


def allowed(feature, i):
    return i.user.id == feature.bot.application_owner_id and not feature.blocked(i.user.id)


class Confirm(discord.ui.View):
    def __init__(self, feature, plan, stamp, owner):
        super().__init__(timeout=120)
        self.feature, self.plan, self.stamp, self.owner = feature, plan, stamp, owner

    @discord.ui.button(label='삭제 목록 확인 후 세팅 실행', style=discord.ButtonStyle.danger)
    async def confirm(self, i, button):
        f, old = self.feature, self.plan
        if i.guild_id != old.guild.id or i.user.id != self.owner or not allowed(f,i):
            return await i.response.send_message('봇 소유주 전용입니다.', ephemeral=True)
        lock = f.lock(i.guild_id)
        if button.disabled or lock.locked():
            return await i.response.send_message('이미 실행했거나 다른 작업 중입니다.', ephemeral=True)
        button.disabled = True
        await i.response.edit_message(content='저장본과 삭제 목록을 재확인하고 있습니다.', view=self)
        self.stop()
        async with lock:
            paused = getattr(f,'automation_paused',set())
            paused.add(i.guild_id)
            try:
                async with asyncio.timeout(720):
                    backup = f.backup(old.source)
                    if not backup or backup[0] != self.stamp:
                        raise ValueError('저장본 변경 · /세팅을 다시 실행하세요.')
                    plan = await plan_for(f,i.guild,old.source,backup[1])
                    if plan.signature != old.signature or plan.preview() != old.preview():
                        raise ValueError('서버 구조 변경 · 삭제 목록을 다시 확인하세요.')
                    result = await plan.apply(f)
                    embeds = report(*result)
                    kwargs = dict(content='세팅 처리 결과', embed=embeds[0], allowed_mentions=QUIET,
                                  view=Pages(embeds,self.owner) if len(embeds)>1 else None)
            except Exception as exc:
                LOG.exception('세팅 실패')
                kwargs = dict(content=f'세팅 중단 · {type(exc).__name__} {exc}\n이미 반영된 변경은 유지됩니다. 목록을 다시 확인하세요.'[:1900],
                              embed=None, view=None, allowed_mentions=QUIET)
            finally:
                paused.discard(i.guild_id)
        try:
            await i.edit_original_response(attachments=[], **kwargs)
        except discord.HTTPException:
            # The command channel may itself have been removed.
            if kwargs['embed'] is None:
                kwargs.pop('embed')
            await i.user.send(**kwargs)


KST = timezone(timedelta(hours=9))


def backup_list(feature):
    with closing(feature.database()) as db:
        return db.execute("""
            SELECT guild_id, saved, json_extract(data, '$.name')
            FROM raid_backups ORDER BY saved DESC, guild_id DESC
        """).fetchall()


def register(feature):
    @feature.bot.tree.command(name='세팅', description='저장본과 이름을 비교해 복구 또는 서버 이전')
    @app_commands.guild_only()
    @app_commands.describe(원본서버='저장 목록에서 선택 · 서버명/ID 검색 가능 (생략 시 현재 서버 우선, 없으면 최신 저장본)')
    async def setup(i: discord.Interaction, 원본서버: str = None):
        if not allowed(feature,i):
            return await i.response.send_message('봇 소유주 전용입니다.', ephemeral=True)
        await i.response.defer(ephemeral=True)
        try:
            rows = backup_list(feature)
            if 원본서버:
                key = 원본서버.strip()
                rows = [r for r in rows if str(r[0]) == key] or [r for r in rows if r[2] == key]
                if len(rows) > 1:
                    raise ValueError('서버 이름이 같습니다. 원본서버 목록에서 ID를 확인하고 선택하세요.')
            else:
                rows = [r for r in rows if r[0] == i.guild_id] or rows
            if not rows:
                raise ValueError('일치하는 저장본이 없습니다. 원본서버 목록을 확인하거나 원본 서버에서 /저장하세요.')
            source,stamp,_ = rows[0]
            with closing(feature.database()) as db:
                record = db.execute('SELECT data FROM raid_backups WHERE guild_id=? AND saved=?',
                                    (source,stamp)).fetchone()
            if record is None:
                raise ValueError('저장본이 변경되었습니다. 다시 선택하세요.')
            data = json.loads(record[0])
            plan = await plan_for(feature,i.guild,source,data)
            embed = discord.Embed(title='세팅 전 확인', colour=discord.Colour.orange())
            embed.add_field(name='저장본 → 대상', value=f"{data['name']} ({source}) → {i.guild.name} ({i.guild_id})\n<t:{int(stamp)}:F>", inline=False)
            embed.add_field(name='이름 대조', value=f'재사용 {len(plan.roles)+len(plan.channels)-1}개 · 생성 {len(plan.create)}개 · 삭제 후보 {len(plan.delete)}개', inline=False)
            embed.description = ('입퇴장 로그는 매번 새로 만들며 기존 로그 기록은 삭제됩니다. 그 외 같은 이름은 유지하고 권한·위치·설정 패널 및 멤버 역할을 반영합니다. '
                                 '첨부된 삭제 후보의 대화·스레드는 복구할 수 없습니다. 미지원 채널은 보존합니다. 120초 안에 확인하세요.')
            if plan.channel_skips:
                embed.add_field(name='중복 채널·카테고리 건너뜀', value='\n'.join(plan.channel_skips)[:1000], inline=False)
            if plan.duplicates:
                embed.add_field(name='중복 역할 건너뜀', value=', '.join(sorted(plan.duplicates))[:1000], inline=False)
            if any(x.id == i.channel_id for x in plan.delete):
                embed.description += '\n명령 채널도 삭제 대상입니다. 결과 수신을 위해 DM을 허용하세요.'
            if not data.get('settings'):
                embed.description += '\n구버전 저장본 · 패널 적용 및 삭제 보류. 원본에서 다시 저장하세요.'
            file = discord.File(io.BytesIO(plan.preview().encode('utf-8-sig')),filename='setup-preview.txt')
            await i.followup.send(embed=embed,file=file,view=Confirm(feature,plan,stamp,i.user.id),
                                  ephemeral=True,allowed_mentions=QUIET)
        except (ValueError, discord.DiscordException, KeyError) as exc:
            await i.followup.send(f'세팅 준비 중단 · {exc}'[:1900],ephemeral=True,allowed_mentions=QUIET)

    @setup.autocomplete('원본서버')
    async def sources(i: discord.Interaction, current: str):
        if not i.guild_id or not allowed(feature, i):
            return []
        query = current.strip().casefold()
        choices = []
        for number, (gid, stamp, name) in enumerate(backup_list(feature), 1):
            if query not in name.casefold() and query not in str(gid):
                continue
            date = datetime.fromtimestamp(stamp, KST).strftime('%Y-%m-%d %H:%M:%S')
            prefix, suffix = f'{number}. ', f'({gid}) : {date} KST'
            room = 100 - len(prefix + suffix)
            display = ' '.join(name.split())
            if len(display) > room:
                display = display[:room-1] + '…'
            choices.append(app_commands.Choice(name=prefix+display+suffix, value=str(gid)))
            if len(choices) == 25:
                break
        return choices

    @feature.bot.tree.command(name='회의세팅', description='저장본의 회의 카테고리와 하위 채널만 복구합니다')
    @app_commands.guild_only()
    @app_commands.describe(원본서버='생략하면 현재 서버 저장본 사용', 카테고리='저장된 회의 카테고리 이름 (여러 개일 때 지정)')
    async def meeting_setup(i: discord.Interaction, 원본서버: str = None, 카테고리: str = None):
        if not allowed(feature, i):
            return await i.response.send_message('봇 소유주 전용입니다.', ephemeral=True)
        await i.response.defer(ephemeral=True)
        try:
            key = 원본서버.strip() if 원본서버 else str(i.guild_id)
            rows = backup_list(feature)
            matches = [r for r in rows if str(r[0]) == key] or [r for r in rows if 원본서버 and r[2] == key]
            if len(matches) != 1:
                raise ValueError('원본서버 목록에서 저장본을 선택해 주세요.')
            source = matches[0][0]
            lock = feature.lock(i.guild_id)
            panel = getattr(feature.bot, 'setup_panel', None)
            chat = getattr(panel, 'ns', {}).get('meeting_chat_feature')
            chat_lock = chat.lock(i.guild_id) if chat else asyncio.Lock()
            if lock.locked() or chat_lock.locked():
                raise ValueError('다른 세팅 또는 회의 작업이 진행 중입니다.')
            async with lock, chat_lock:
                if chat:
                    state = chat.rotation(i.guild_id)
                    if state and state['phase'] != 'done':
                        raise ValueError('회의 채팅방 교체가 끝난 뒤 다시 실행해 주세요.')
                backup = feature.backup(source)
                if not backup:
                    raise ValueError('저장본을 찾을 수 없습니다.')
                result = await restore_meeting(feature, i.guild, source, backup[1], 카테고리)
        except ValueError as exc:
            result = str(exc)
        except Exception:
            LOG.exception('회의세팅 실패')
            result = '회의세팅 중단 · 이미 적용된 항목은 유지됩니다. 호스팅 로그를 확인해 주세요.'
        await i.followup.send(result[:1950], ephemeral=True, allowed_mentions=QUIET)

    meeting_setup.autocomplete('원본서버')(sources)


def bind_meeting(database, guild_id, data, restored):
    count = 0
    with closing(database()) as db, db:
        for table in ('meeting_settings', 'meeting_chat'):
            for row in data.get('settings', {}).get(table, []):
                for col in backup_settings.CONFIG[table]:
                    target = restored.get(row.get(col))
                    if target is None:
                        continue
                    db.execute(f'INSERT INTO {table}(guild_id,{col}) VALUES (?,?) '
                               f'ON CONFLICT(guild_id) DO UPDATE SET {col}=excluded.{col}',
                               (guild_id, target.id))
                    if table == 'meeting_chat':
                        db.execute("DELETE FROM meeting_chat_rotation WHERE guild_id=? AND phase='done'", (guild_id,))
                    count += 1
    return count


async def restore_meeting(feature, guild, source, data, name=None):
    cats = [r for r in data['channels'] if r['type'] == 4 and '회의' in r['name']]
    if name:
        cats = [r for r in cats if r['name'] == name.strip()]
    if len(cats) != 1:
        raise ValueError('저장본에서 회의 카테고리를 하나만 지정해 주세요. 후보 · ' +
                         (', '.join(r['name'] for r in cats) or '없음'))
    cat = cats[0]
    children = sorted((r for r in data['channels'] if r['category'] == cat['id']),
                      key=lambda r: r['position'])
    rooms = getattr(getattr(feature.bot, 'personal_voice', None), 'rooms', {})
    live = [c for c in await fetch_channels(guild) if c.id not in rooms]
    parents = [c for c in live if c.type.value == 4 and c.name == cat['name']]
    if len(parents) > 1:
        raise ValueError('대상 서버에 같은 이름의 회의 카테고리가 여러 개 있어 변경하지 않았습니다.')
    roles = await guild.fetch_roles()
    saved = {r['id']:r['name'] for r in data['roles']}
    names = Counter(saved.values())
    role_map = {source:guild.default_role}
    templates = {r['id']: r for r in data['roles']}
    existing_names = {role.name for role in roles}
    attempted = set()
    new_roles = []
    for role in roles:
        if not role.is_default() and names[role.name] == 1 and sum(x.name == role.name for x in roles) == 1:
            old = next(k for k,v in saved.items() if v == role.name)
            if old != source:
                role_map[old] = role
    creators = {0:guild.create_text_channel, 2:guild.create_voice_channel,
                4:guild.create_category, 13:guild.create_stage_channel}
    restored, notes = {}, []
    created = 0
    counts = Counter((r['type'],r['name']) for r in children)
    parent = parents[0] if parents else None
    existing = [c for c in live if parent and c.category_id == parent.id]
    reason = '/회의세팅'
    for row in [cat, *children]:
        kind, label = row['type'], row['name']
        if kind != 4 and parent is None:
            break
        matches = parents if kind == 4 else [c for c in existing if c.type.value == kind and c.name == label]
        if kind not in creators or len(matches) > 1 or counts[kind,label] > 1:
            notes.append('중복 또는 미지원 · '+label)
            continue
        obj = matches[0] if matches else None
        try:
            ow = {}
            for uid, is_role, allow, deny in row['overwrites']:
                if is_role and uid not in role_map and uid not in attempted:
                    attempted.add(uid)
                    template = templates.get(uid)
                    if (template and not template['managed'] and names[template['name']] == 1
                            and template['name'] not in existing_names):
                        try:
                            role_map[uid] = await guild.create_role(
                                name=template['name'], permissions=discord.Permissions(template['permissions']),
                                colour=discord.Colour(template['colour']), hoist=template['hoist'],
                                mentionable=template['mentionable'], reason=reason)
                        except discord.HTTPException as exc:
                            notes.append(f"역할 생성 실패 · {template['name']} ({exc.code})")
                        else:
                            new_roles.append(template['name'])
                target = role_map.get(uid) if is_role else guild.get_member(uid)
                if not is_role and target is None:
                    try:
                        target = await guild.fetch_member(uid)
                    except discord.NotFound:
                        target = None
                if target is None:
                    notes.append(f'권한 대상 연결 불가 · {label} / {saved.get(uid, uid)}')
                    break
                ow[target] = discord.PermissionOverwrite.from_pair(discord.Permissions(allow), discord.Permissions(deny))
            else:
                opts = {k:row[k] for k in OPTIONS if k in row}
                if 'bitrate' in opts:
                    opts['bitrate'] = min(opts['bitrate'], guild.bitrate_limit)
                opts['overwrites'] = ow
                if obj is None:
                    if kind != 4:
                        opts['category'] = parent
                    obj = await creators[kind](label, **opts, reason=reason)
                    created += 1
                else:
                    changes = {k:v for k,v in opts.items() if getattr(obj,k,None) != v}
                    if kind == 4 and changes and any(counts[c.type.value,c.name] != 1 or sum(x.name == c.name and x.type == c.type for x in existing) > 1 for c in existing):
                        notes.append('추가 채널 보호를 위해 카테고리 권한 유지')
                        changes = {}
                    if changes:
                        obj = await obj.edit(**changes, reason=reason) or obj
                if kind == 4:
                    parent = obj
                else:
                    restored[row['id']] = obj
                continue
        except discord.HTTPException as exc:
            LOG.warning('회의세팅 서버=%s 채널=%s 종류=%s 오류=%s', guild.id,label,kind,exc.code)
            notes.append(f'{"스테이지" if kind == 13 else "채널"} 건너뜀 · {label} ({exc.code})')
        if kind == 4:
            parent = None
    linked = bind_meeting(feature.database, guild.id, data, restored)
    # Use only positions already occupied by restored siblings.
    for bucket in ((0,), (2,13)):
        group = [restored[r['id']] for r in children if r['type'] in bucket and r['id'] in restored]
        if len(group) < 2:
            continue
        positions = sorted(c.position for c in group)
        if len(set(positions)) != len(group):
            notes.append('채널 순서 확인 필요')
            continue
        moves = [dict(id=c.id, position=p) for c,p in zip(group,positions) if c.position != p]
        if moves:
            try:
                await guild._state.http.bulk_channel_update(guild.id, moves, reason=reason)
            except discord.HTTPException:
                notes.append('채널 순서 확인 필요')
    return (f"**회의세팅 결과 · {cat['name']}**\n하위 채널 {len(restored)}/{len(children)}개 · "
            f"역할 생성 {len(new_roles)}개 · 채널 생성 {created}개(카테고리 포함) · 패널 연결 {linked}개\n" + '\n'.join(notes))
