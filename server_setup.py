"""Name-based reconciliation shared by the two bots."""
import asyncio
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


def index(items, key):
    result = {}
    for item in items:
        k = key(item)
        if k in result:
            raise ValueError(f'중복 이름을 구별할 수 없습니다. {k} · 변경 전 중단')
        result[k] = item
    return result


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
        self.saved_roles = index((r for r in data['roles'] if not r['managed'] and r['id'] != source),
                                 lambda r: r['name'])
        live_roles = [r for r in roles if not r.managed and not r.is_default()]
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
            if len(matches) > 1:
                raise ValueError(f'역할 이름 중복 · {name}')
            if matches:
                self.roles[row['id']] = matches[0]
            else:
                self.create.append(('역할', name))
        for r in live_roles:
            if r.name not in self.saved_roles:
                (self.delete if r < guild.me.top_role else self.protected).append(r)

        parents = {c['id']: c['name'] for c in data['channels'] if c['type'] == 4}
        current = {c.id: c.name for c in channels if c.type.value == 4}
        def key(c):
            return c['type'], c['name'], parents[c['category']] if c['category'] else None
        self.saved = index(data['channels'], key)
        supported = [c for c in channels if c.type.value in (0, 2, 4, 13)]
        excluded = [c for c in channels if c.type.value not in (0, 2, 4, 13)]
        self.protected.extend(excluded)
        candidates = {}
        for c in supported:
            candidates.setdefault((c.type.value, c.name, current.get(c.category_id)), []).append(c)
        # Exact category matches take precedence over a unique moved channel.
        for k, row in self.saved.items():
            if k[0] not in (0, 2, 4, 13):
                raise ValueError('지원하지 않는 저장 채널 종류')
            matches = candidates.get(k, [])
            if len(matches) > 1:
                raise ValueError(f'같은 위치에 채널 이름 중복 · {k}')
            if matches:
                self.channels[row['id']] = matches.pop()
        for k, row in self.saved.items():
            if row['id'] in self.channels:
                continue
            matches = [c for ck, group in candidates.items() if ck[:2] == k[:2] for c in group]
            if matches:
                pending = sum(ck[:2] == k[:2] and item['id'] not in self.channels for ck,item in self.saved.items())
                if len(matches) > 1 or pending > 1:
                    raise ValueError(f'상위 카테고리 확인 필요 · {k[1]}')
                c = matches[0]
                self.channels[row['id']] = c
                candidates[(k[0], k[1], current.get(c.category_id))].remove(c)
            else:
                self.create.append(('카테고리' if k[0] == 4 else '채널', k[1]))
        protected_parents = {c.category_id for c in excluded}
        for group in candidates.values():
            for c in group:
                (self.protected if c.id in protected_parents else self.delete).append(c)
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
            if tuple(key) in self.saved:
                maps['channels'][old] = self.channels[self.saved[tuple(key)]['id']].id
        return maps

    def preview(self):
        rows = [f'삭제 · {getattr(x, "type", "역할")} · {x.name} ({x.id})' for x in self.delete]
        rows += [f'생성 · {kind} · {name}' for kind,name in self.create]
        rows += [f'보호 · {x.name}' for x in self.protected]
        return '\n'.join(rows) or '생성·삭제 없음'

    async def apply(self, feature):
        guild, data = self.guild, self.data
        reason = '소유주 확인 · /세팅'
        notes = []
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
            if r['managed']:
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
            channel = self.channels.get(row['id'])
            ow = {}
            for uid, isrole, allow, deny in row['overwrites']:
                if isrole:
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
            summary = backup_settings.apply(feature.database, guild.id, settings, maps, moving=self.source != guild.id)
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
    member_logs.exclude_logs(data)
    protected_parents = {c.category_id for c in channels if c.type.value not in (0, 2, 4, 13)}
    logs = [c for c in channels if c.type.value in (0, 4) and c.id not in protected_parents
            and member_logs.is_log_name(c.name)]
    ids = {c.id for c in logs}
    plan = Plan(guild, source, data, roles, [c for c in channels if c.id not in ids])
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


def register(feature):
    @feature.bot.tree.command(name='세팅', description='저장본과 이름을 비교해 복구 또는 서버 이전')
    @app_commands.guild_only()
    @app_commands.describe(원본서버='저장한 서버 이름 (생략하면 현재 서버 저장본 우선, 없으면 가장 최근 저장본)')
    async def setup(i: discord.Interaction, 원본서버: str = None):
        if not allowed(feature,i):
            return await i.response.send_message('봇 소유주 전용입니다.', ephemeral=True)
        await i.response.defer(ephemeral=True)
        try:
            with closing(feature.database()) as db:
                rows = db.execute('SELECT guild_id,saved,data FROM raid_backups ORDER BY saved DESC').fetchall()
            if 원본서버:
                rows = [r for r in rows if json.loads(r[2])['name'] == 원본서버]
                if len(rows)>1:
                    raise ValueError('같은 이름의 원본 서버가 여러 개입니다. 구분되는 이름으로 다시 저장하세요.')
            else:
                rows = [r for r in rows if r[0] == i.guild_id] or rows
            if not rows:
                raise ValueError('원본 서버에서 /저장 후 실행하세요.')
            source,stamp,raw = rows[0]
            data = json.loads(raw)
            plan = await plan_for(feature,i.guild,source,data)
            embed = discord.Embed(title='세팅 전 확인', colour=discord.Colour.orange())
            embed.add_field(name='저장본 → 대상', value=f"{data['name']} ({source}) → {i.guild.name} ({i.guild_id})\n<t:{int(stamp)}:F>", inline=False)
            embed.add_field(name='이름 대조', value=f'재사용 {len(plan.roles)+len(plan.channels)-1}개 · 생성 {len(plan.create)}개 · 삭제 후보 {len(plan.delete)}개', inline=False)
            embed.description = ('입퇴장 로그는 매번 새로 만들며 기존 로그 기록은 삭제됩니다. 그 외 같은 이름은 유지하고 권한·위치·설정 패널 및 멤버 역할을 반영합니다. '
                                 '첨부된 삭제 후보의 대화·스레드는 복구할 수 없습니다. 미지원 채널은 보존합니다. 120초 안에 확인하세요.')
            if any(x.id == i.channel_id for x in plan.delete):
                embed.description += '\n명령 채널도 삭제 대상입니다. 결과 수신을 위해 DM을 허용하세요.'
            if not data.get('settings'):
                embed.description += '\n구버전 저장본 · 패널 적용 및 삭제 보류. 원본에서 다시 저장하세요.'
            file = discord.File(io.BytesIO(plan.preview().encode('utf-8-sig')),filename='setup-preview.txt')
            await i.followup.send(embed=embed,file=file,view=Confirm(feature,plan,stamp,i.user.id),
                                  ephemeral=True,allowed_mentions=QUIET)
        except (ValueError, discord.DiscordException, KeyError) as exc:
            await i.followup.send(f'세팅 준비 중단 · {exc}'[:1900],ephemeral=True,allowed_mentions=QUIET)
