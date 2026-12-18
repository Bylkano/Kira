import asyncio
import io
import logging
import re
from typing import Any

import aiohttp
import discord
from discord import app_commands
from discord.ext import commands, tasks
from PIL import Image, ImageSequence

import config
import store

log = logging.getLogger("kira.booster_roles")
HEX_RE = re.compile(r"^#?([0-9a-fA-F]{6})$")
CUSTOM_EMOJI_RE = re.compile(r"^<(a?):([A-Za-z0-9_]+):(\d+)>$")
PRESETS = (("Ruby", "#EF4444"), ("Coral", "#F97316"), ("Amber", "#F59E0B"), ("Lime", "#84CC16"), ("Emerald", "#10B981"), ("Teal", "#14B8A6"), ("Sky", "#0EA5E9"), ("Blue", "#3B82F6"), ("Indigo", "#6366F1"), ("Violet", "#8B5CF6"), ("Fuchsia", "#D946EF"), ("Pink", "#EC4899"), ("Rose", "#F43F5E"), ("Gold", "#EAB308"), ("Mint", "#2DD4BF"), ("Cyan", "#06B6D4"), ("Lavender", "#A78BFA"), ("Slate", "#64748B"), ("White", "#F8FAFC"), ("Black", "#111827"))
ROLE_ICON_FEATURE = "ROLE_ICONS"
DEFAULT_COLOR = "#5865F2"
BOOSTER_ROLE_ANCHOR_NAME = "---------------------"
# Match common dash/separator glyphs so slight copy differences still find the anchor.
_SEPARATOR_CHARS = frozenset("-─━—–‒―₋−")
SERVER_BOOSTER_ROLE_NAME = "Server Booster ・₊ ✫ ˚・"


def _is_separator_role_name(name: str) -> bool:
    stripped = name.strip()
    if not stripped:
        return False
    if stripped == BOOSTER_ROLE_ANCHOR_NAME:
        return True
    # Roles that are only dashes/lines (length 3+) count as the booster separator.
    return len(stripped) >= 3 and all(char in _SEPARATOR_CHARS for char in stripped)


def parse_hex(value: str) -> tuple[str, int] | None:
    match = HEX_RE.fullmatch(value.strip())
    if not match: return None
    normalized = f"#{match.group(1).upper()}"
    return normalized, int(match.group(1), 16)


def best_frame_png(gif_bytes: bytes) -> bytes:
    """Pick the most 'complete' frame of an animated emoji and return it as PNG bytes.

    Frames are scored by how much visible (non-transparent) content they hold, so a
    blank or half-drawn first frame is skipped. Ties go to the frame nearest the middle.
    """
    with Image.open(io.BytesIO(gif_bytes)) as img:
        frames = [frame.convert("RGBA") for frame in ImageSequence.Iterator(img)]
    if not frames: raise ValueError("no frames")
    mid = (len(frames) - 1) / 2
    best, best_score = frames[0], -1.0
    for index, frame in enumerate(frames):
        alpha = frame.getchannel("A")
        hist = alpha.histogram()
        coverage = sum(value * count for value, count in enumerate(hist)) / (255 * (frame.width * frame.height))
        score = coverage - abs(index - mid) * 1e-6
        if score > best_score: best, best_score = frame, score
    out = io.BytesIO()
    best.save(out, format="PNG", optimize=True)
    return out.getvalue()


def parse_custom_emoji(value: str) -> dict[str, Any] | None:
    match = CUSTOM_EMOJI_RE.fullmatch(value.strip())
    if not match: return None
    return {"id": int(match.group(3)), "name": match.group(2), "animated": bool(match.group(1))}


def emoji_markup(icon: dict[str, Any] | None) -> str:
    if not icon or not icon.get("id") or not icon.get("name"): return "No icon set"
    return f"<{('a' if icon.get('animated') else '')}:{icon['name']}:{icon['id']}>"


def record_icon(record: dict | None) -> dict[str, Any] | None:
    if not record or not record.get("icon_emoji_id") or not record.get("icon_emoji_name"): return None
    return {"id": record["icon_emoji_id"], "name": record["icon_emoji_name"], "animated": bool(record.get("icon_animated"))}


def normalize_role_name(value: str) -> str | None:
    name = " ".join(value.split())
    if not name or len(name) > 100: return None
    return name


class BoosterRoles(commands.Cog):
    boosterole = app_commands.Group(name="boosterole", description="Booster role menu")

    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot
        # Pending share invites: (guild_id, owner_id, target_id)
        self.pending_shares: set[tuple[int, int, int]] = set()

    async def cog_load(self) -> None: self.cleanup_expired.start()
    def cog_unload(self) -> None: self.cleanup_expired.cancel()

    def _pending_share_count(self, guild_id: int, owner_id: int) -> int:
        return sum(1 for g, o, _t in self.pending_shares if g == guild_id and o == owner_id)

    def _clear_pending_share(self, guild_id: int, owner_id: int, target_id: int) -> None:
        self.pending_shares.discard((guild_id, owner_id, target_id))

    def _is_booster(self, interaction: discord.Interaction) -> bool:
        booster_role = interaction.guild.premium_subscriber_role if interaction.guild else None
        return bool(booster_role and isinstance(interaction.user, discord.Member) and booster_role in interaction.user.roles)

    def _is_admin(self, interaction: discord.Interaction) -> bool:
        return config.can_use_admin_commands(interaction.user.id, interaction.guild)

    def _is_staff(self, interaction: discord.Interaction) -> bool:
        """Admins, approved command users, or members with common staff permissions."""
        if self._is_admin(interaction):
            return True
        if not isinstance(interaction.user, discord.Member):
            return False
        perms = interaction.user.guild_permissions
        return bool(
            perms.manage_guild
            or perms.manage_roles
            or perms.manage_messages
            or perms.kick_members
            or perms.ban_members
            or perms.moderate_members
        )

    async def _require_access(self, interaction: discord.Interaction) -> bool:
        if self._is_booster(interaction) or self._is_admin(interaction): return True
        await interaction.response.send_message(embed=discord.Embed(title="Access required", description="You need to be boosting this server, or be a server administrator, to use the booster role menu.", color=discord.Color.red()), ephemeral=True)
        return False

    def _existing_role(self, guild: discord.Guild, member: discord.Member) -> tuple[discord.Role | None, dict | None]:
        record = store.get_booster_role(guild.id, member.id)
        role = guild.get_role(record["role_id"]) if record else None
        if record and not role:
            store.delete_booster_role(guild.id, member.id)
            return None, None
        return role, record

    @staticmethod
    def _anchor_role(guild: discord.Guild) -> discord.Role | None:
        # Prefer the exact configured name, then any dash-only separator role.
        exact = [role for role in guild.roles if role.name.strip() == BOOSTER_ROLE_ANCHOR_NAME]
        if exact:
            return max(exact, key=lambda role: role.position)
        matches = [role for role in guild.roles if _is_separator_role_name(role.name)]
        return max(matches, key=lambda role: role.position) if matches else None

    @staticmethod
    def _server_booster_role(guild: discord.Guild) -> discord.Role | None:
        if guild.premium_subscriber_role is not None:
            return guild.premium_subscriber_role
        matches = [role for role in guild.roles if role.name == SERVER_BOOSTER_ROLE_NAME]
        return max(matches, key=lambda role: role.position) if matches else None

    async def _position_role(self, guild: discord.Guild, role: discord.Role) -> str | None:
        anchor = self._anchor_role(guild)
        if not anchor:
            return f"I could not find a role named `{BOOSTER_ROLE_ANCHOR_NAME}`. Create that separator role so I can place booster roles under it."
        top = guild.me.top_role if guild.me else None
        if not top or anchor >= top:
            return f"Move my highest role above `{BOOSTER_ROLE_ANCHOR_NAME}` so I can place booster roles under it."
        try:
            # discord.py: above=X means "X should be above this role" → place under the separator.
            await role.move(above=anchor, reason=f"Position Kira booster role under {anchor.name}")
            log.info(
                "Positioned booster role %s (%s) under separator %s (%s) at position %s",
                role.name, role.id, anchor.name, anchor.id, role.position,
            )
            return None
        except discord.Forbidden:
            return f"I need Manage Roles, and my highest role must be above `{BOOSTER_ROLE_ANCHOR_NAME}` and the new booster role."
        except discord.HTTPException as exc:
            if exc.status == 429:
                log.warning("Rate limited while positioning booster role")
                return "Discord is rate-limiting role changes. Please try again shortly."
            log.warning("Could not position booster role: %s", exc)
            return "Discord rejected the booster role change."
        except ValueError:
            return f"I could not place that booster role under `{BOOSTER_ROLE_ANCHOR_NAME}`."

    async def _add_role(self, member: discord.Member, role: discord.Role) -> str | None:
        try:
            if role not in member.roles: await member.add_roles(role, reason="Apply Kira booster customization")
            return None
        except discord.Forbidden: return "I could not assign the role. Check that my highest role is above the personal role."
        except discord.HTTPException as exc:
            if exc.status == 429: log.warning("Rate limited while assigning booster role"); return "Discord is rate-limiting role changes. Please try again shortly."
            log.warning("Could not assign booster role: %s", exc); return "Discord rejected the role assignment."

    async def _create_role(self, member: discord.Member, name: str) -> tuple[bool, str]:
        role, record = self._existing_role(member.guild, member)
        if role: return False, f"You already have a booster role named **{role.name}**. Use Rename to change it."
        try:
            role = await member.guild.create_role(name=name, permissions=discord.Permissions.none(), mentionable=False, hoist=False, reason=f"Kira booster role for {member} ({member.id})")
        except discord.Forbidden:
            return False, f"I need Manage Roles, and my highest role must be above `{BOOSTER_ROLE_ANCHOR_NAME}`."
        except discord.HTTPException as exc:
            if exc.status == 429: log.warning("Rate limited while creating booster role"); return False, "Discord is rate-limiting role changes. Please try again shortly."
            log.warning("Could not create booster role: %s", exc); return False, "Discord rejected the booster role change."
        error = await self._position_role(member.guild, role)
        if error:
            try: await role.delete(reason="Kira booster role create failed during positioning")
            except discord.HTTPException: pass
            return False, error
        error = await self._add_role(member, role)
        if error:
            try: await role.delete(reason="Kira booster role create failed during assignment")
            except discord.HTTPException: pass
            return False, error
        store.upsert_booster_role(member.guild.id, member.id, role.id, "solid", DEFAULT_COLOR, None, None, None, None)
        return True, f"Created your booster role **{role.name}**."

    async def _rename_role(self, member: discord.Member, name: str) -> tuple[bool, str]:
        role, record = self._existing_role(member.guild, member)
        if not role: return False, "Create your booster role first from the menu."
        try:
            updated = await role.edit(name=name, reason=f"Rename booster role for {member} ({member.id})")
            role = updated or role
        except discord.Forbidden: return False, "I need Manage Roles, and my highest role must be above your personal role."
        except discord.HTTPException as exc:
            if exc.status == 429: log.warning("Rate limited while renaming booster role"); return False, "Discord is rate-limiting role changes. Please try again shortly."
            log.warning("Could not rename booster role: %s", exc); return False, "Discord rejected that role name."
        return True, f"Renamed your booster role to **{role.name}**."

    async def _apply_color(self, member: discord.Member, color_type: str, primary: str, secondary: str | None) -> tuple[bool, str]:
        if color_type == "gradient" and member.guild.premium_tier < 3: return False, "Gradient roles require Boost Level 3 on this server."
        role, old = self._existing_role(member.guild, member)
        if not role: return False, "Create your booster role first from the menu."
        primary_value = parse_hex(primary)[1]
        secondary_value = parse_hex(secondary)[1] if secondary else None
        try:
            if color_type == "gradient": updated = await role.edit(color=discord.Color(primary_value), secondary_color=discord.Color(secondary_value), reason=f"Set booster gradient for {member} ({member.id})")
            else: updated = await role.edit(color=discord.Color(primary_value), secondary_color=None, reason=f"Set booster color for {member} ({member.id})")
            role = updated or role
        except discord.Forbidden: return False, "I need Manage Roles, and my highest role must be above your personal role."
        except discord.HTTPException as exc:
            if exc.status == 429: log.warning("Rate limited while editing booster role color"); return False, "Discord is rate-limiting role changes. Please try again shortly."
            log.warning("Could not edit booster role color: %s", exc); return False, "Discord rejected that role color."
        error = await self._add_role(member, role)
        if error: return False, error
        icon = record_icon(old)
        store.upsert_booster_role(member.guild.id, member.id, role.id, color_type, primary, secondary if color_type == "gradient" else None, icon["id"] if icon else None, icon["name"] if icon else None, icon["animated"] if icon else None)
        return True, "Your color is set!"

    async def _download_icon(self, icon: dict[str, Any]) -> tuple[bytes | None, str | None]:
        animated = bool(icon.get("animated"))
        url = f"https://cdn.discordapp.com/emojis/{icon['id']}.{'gif' if animated else 'png'}"
        if animated: url += "?size=128"
        try:
            async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=10)) as session:
                async with session.get(url) as response:
                    if response.status == 404: return None, "That custom emoji was not found. It may have been deleted."
                    if response.status != 200: return None, "Discord could not download that custom emoji."
                    raw = await response.read()
        except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
            log.warning("Could not fetch emoji %s: %s", icon["id"], exc); return None, "I could not reach Discord's emoji CDN. Please try again."
        if animated:
            try: raw = await asyncio.to_thread(best_frame_png, raw)
            except Exception as exc:
                log.warning("Could not extract a frame from animated emoji %s: %s", icon["id"], exc); return None, "I could not turn that animated emoji into a static icon."
        return raw, None

    async def _apply_icon(self, member: discord.Member, icon: dict[str, Any]) -> tuple[bool, str]:
        if ROLE_ICON_FEATURE not in member.guild.features: return False, "Role icons are not available on this server yet; Boost Level 2 is required."
        raw, error = await self._download_icon(icon)
        if error or raw is None: return False, error or "I could not download that emoji."
        role, old = self._existing_role(member.guild, member)
        if not role: return False, "Create your booster role first from the menu."
        try:
            updated = await role.edit(display_icon=raw, reason=f"Set booster role icon for {member} ({member.id})")
            role = updated or role
        except discord.Forbidden: return False, "I need Manage Roles, and my highest role must be above your personal role."
        except discord.HTTPException as exc:
            if exc.status == 429: log.warning("Rate limited while editing booster role icon"); return False, "Discord is rate-limiting role changes. Please try again shortly."
            log.warning("Could not edit booster role icon: %s", exc); return False, "Discord rejected that role icon."
        error = await self._add_role(member, role)
        if error: return False, error
        old = old or {}
        store.upsert_booster_role(member.guild.id, member.id, role.id, old.get("color_type", "solid"), old.get("color_primary", DEFAULT_COLOR), old.get("color_secondary"), icon["id"], icon["name"], False)
        return True, "Your icon is set!"

    async def _remove(self, member: discord.Member) -> tuple[bool, str]:
        role, record = self._existing_role(member.guild, member)
        if not record and not role: return True, "Your booster role was already removed."
        if role:
            try: await role.delete(reason=f"Remove booster role for {member} ({member.id})")
            except discord.NotFound: pass
            except discord.Forbidden: return False, "I need Manage Roles to remove your personal role."
            except discord.HTTPException as exc:
                if exc.status == 429: log.warning("Rate limited while deleting booster role"); return False, "Discord is rate-limiting role changes. Please try again shortly."
                log.warning("Could not delete booster role: %s", exc); return False, "Discord rejected the role deletion."
        store.delete_booster_role(member.guild.id, member.id)
        return True, "Your booster role was deleted."

    async def _share_add(
        self,
        owner: discord.Member,
        target: discord.Member,
        channel: discord.abc.Messageable | None,
    ) -> tuple[bool, str]:
        if target.bot: return False, "You cannot share your booster role with a bot."
        if target.id == owner.id: return False, "You already have your own booster role."
        if channel is None: return False, "I could not find a channel to send the share confirmation."
        role, _record = self._existing_role(owner.guild, owner)
        if not role: return False, "Create your booster role first from the menu."
        current = store.get_role_shares(owner.guild.id, owner.id)
        if target.id in current:
            return False, "That member already has your booster role. Remove them first if you want to add someone else."
        pending_key = (owner.guild.id, owner.id, target.id)
        if pending_key in self.pending_shares:
            return False, f"There is already a pending share invite for **{target.display_name}**."
        used = len(current) + self._pending_share_count(owner.guild.id, owner.id)
        if used >= store.SHARE_LIMIT:
            return False, (
                f"You can share your booster role with {store.SHARE_LIMIT} members at most. "
                "Remove someone or wait for a pending invite to finish first."
            )

        embed = discord.Embed(
            title="Booster role share invite",
            description=(
                f"{target.mention}, {owner.mention} wants to share their booster role "
                f"**{role.name}** with you.\n\nAccept to receive the role, or decline."
            ),
            color=discord.Color.blurple(),
        )
        embed.set_footer(text="Only the invited member can respond. This invite expires in 5 minutes.")
        view = ShareInviteView(self, owner.guild.id, owner.id, target.id, role.id, role.name)
        try:
            message = await channel.send(content=target.mention, embed=embed, view=view)
        except discord.Forbidden:
            return False, "I could not post a confirmation in this channel. Check my Send Messages permission."
        except discord.HTTPException as exc:
            if exc.status == 429:
                log.warning("Rate limited while sending share invite")
                return False, "Discord is rate-limiting messages. Please try again shortly."
            log.warning("Could not send share invite: %s", exc)
            return False, "Discord rejected the share confirmation message."

        view.message = message
        self.pending_shares.add(pending_key)
        remaining = store.SHARE_LIMIT - used - 1
        extra = (
            f" You can still invite {remaining} more member{'s' if remaining != 1 else ''}."
            if remaining > 0
            else " That uses your last share slot until they respond or you remove someone."
        )
        return True, f"Asked **{target.display_name}** to accept **{role.name}** in this channel.{extra}"

    async def _share_remove(self, owner: discord.Member, target_id: int) -> tuple[bool, str]:
        role, _record = self._existing_role(owner.guild, owner)
        if not store.remove_role_share(owner.guild.id, owner.id, target_id):
            return False, "That member does not have your shared booster role."
        target = owner.guild.get_member(target_id)
        if role and target and role in target.roles:
            try:
                await target.remove_roles(role, reason=f"Remove shared Kira booster role for {owner} ({owner.id})")
            except discord.Forbidden: log.warning("Missing permission to remove shared booster role from %s", target_id)
            except discord.HTTPException as exc:
                if exc.status == 429: log.warning("Rate limited while removing shared booster role")
                else: log.warning("Could not remove shared booster role from %s: %s", target_id, exc)
        name = target.display_name if target else f"user {target_id}"
        role_name = role.name if role else "your booster role"
        return True, f"Removed **{role_name}** from **{name}**. You can add them back later."

    def _share_names(self, member: discord.Member) -> str:
        share_ids = store.get_role_shares(member.guild.id, member.id)
        if not share_ids: return f"nobody (0/{store.SHARE_LIMIT})"
        names = []
        for user_id in share_ids:
            shared = member.guild.get_member(user_id)
            names.append(shared.display_name if shared else f"user {user_id}")
        return f"{', '.join(names)} ({len(share_ids)}/{store.SHARE_LIMIT})"

    def _preview_embed(self, member: discord.Member, record: dict | None, pending: dict | None = None, title: str = "Booster role menu") -> discord.Embed:
        state = dict(record or {})
        if pending: state.update(pending)
        primary = state.get("color_primary", DEFAULT_COLOR)
        parsed = parse_hex(primary) or (DEFAULT_COLOR, 0x5865F2)
        color_type, secondary = state.get("color_type", "solid"), state.get("color_secondary")
        icon = {"id": state.get("icon_emoji_id"), "name": state.get("icon_emoji_name"), "animated": state.get("icon_animated")} if state.get("icon_emoji_id") and state.get("icon_emoji_name") else None
        role = member.guild.get_role(record["role_id"]) if record else None
        description = f"**{member.display_name}**\nRole: **{role.name}**" if role else f"**{member.display_name}**\nRole: not created yet"
        description += f"\n\nColor: {primary}" if color_type == "solid" else f"\n\nGradient: {primary} → {secondary}"
        description += f"\nIcon: {emoji_markup(icon)}"
        if role: description += f"\nShared with: {self._share_names(member)}"
        embed = discord.Embed(title=title, description=description, color=discord.Color(parsed[1]))
        embed.set_footer(text="Your personal role has no permissions.")
        return embed

    @boosterole.command(name="menu", description="Booster role menu")
    @app_commands.guild_only()
    async def menu(self, interaction: discord.Interaction) -> None:
        if not await self._require_access(interaction): return
        view = ColorMenuView(self, interaction.user)
        await interaction.response.send_message(embed=view.embed(), view=view, ephemeral=True)
        view.message = await interaction.original_response()

    @app_commands.command(name="boosterslist", description="List current server boosters and their Kira custom roles.")
    @app_commands.guild_only()
    @app_commands.default_permissions(manage_roles=True)
    async def boosterslist(self, interaction: discord.Interaction) -> None:
        if not self._is_staff(interaction):
            await interaction.response.send_message(
                "Only server admins and staff can use this command.",
                ephemeral=True,
            )
            return

        guild = interaction.guild
        if guild is None:
            await interaction.response.send_message("This command can only be used in a server.", ephemeral=True)
            return

        await interaction.response.defer(ephemeral=True)
        if not guild.chunked:
            try:
                await guild.chunk(cache=True)
            except discord.HTTPException as exc:
                log.warning("Could not chunk members for boosterslist: %s", exc)

        booster_role = self._server_booster_role(guild)
        if booster_role is None:
            await interaction.followup.send(
                f"I could not find the server booster role (`{SERVER_BOOSTER_ROLE_NAME}`).",
                ephemeral=True,
            )
            return

        boosters = sorted(booster_role.members, key=lambda member: member.display_name.casefold())
        custom_by_user = store.get_guild_booster_roles(guild.id)
        if not boosters:
            await interaction.followup.send("There are no current server boosters.", ephemeral=True)
            return

        lines: list[str] = []
        for member in boosters:
            record = custom_by_user.get(member.id)
            custom_role = guild.get_role(record["role_id"]) if record else None
            if record and not custom_role:
                store.delete_booster_role(guild.id, member.id)
                custom_role = None
            custom_text = f"**{custom_role.name}**" if custom_role else "_no Kira custom role_"
            lines.append(f"• {member.mention} — {custom_text}")

        embeds: list[discord.Embed] = []
        chunk: list[str] = []
        current_len = 0
        for line in lines:
            # Leave room for title/footer; Discord embed description max is 4096.
            if chunk and current_len + len(line) + 1 > 3800:
                embed = discord.Embed(
                    title=f"Server boosters ({len(boosters)})",
                    description="\n".join(chunk),
                    color=discord.Color.blurple(),
                )
                embed.set_footer(text=f"Booster role: {booster_role.name}")
                embeds.append(embed)
                chunk = []
                current_len = 0
            chunk.append(line)
            current_len += len(line) + 1
        if chunk:
            embed = discord.Embed(
                title=f"Server boosters ({len(boosters)})" if not embeds else "Server boosters (continued)",
                description="\n".join(chunk),
                color=discord.Color.blurple(),
            )
            embed.set_footer(text=f"Booster role: {booster_role.name}")
            embeds.append(embed)

        await interaction.followup.send(embeds=embeds[:10], ephemeral=True)

    @tasks.loop(hours=1)
    async def cleanup_expired(self) -> None:
        for record in store.get_expired_booster_roles(3):
            guild = self.bot.get_guild(record["guild_id"])
            if not guild: continue
            role = guild.get_role(record["role_id"])
            if role:
                try: await role.delete(reason="Kira booster role cleanup after 3 days without boosting")
                except discord.NotFound: pass
                except discord.Forbidden: log.warning("Missing permission to clean up booster role %s", role.id); continue
                except discord.HTTPException as exc:
                    if exc.status == 429: log.warning("Rate limited during booster cleanup")
                    else: log.warning("Could not clean up booster role %s: %s", role.id, exc)
                    continue
            store.delete_booster_role(record["guild_id"], record["user_id"])
            log.info("Cleaned up booster role %s for user %s", record["role_id"], record["user_id"])

    @cleanup_expired.before_loop
    async def before_cleanup(self) -> None: await self.bot.wait_until_ready()

    @commands.Cog.listener()
    async def on_member_update(self, before: discord.Member, after: discord.Member) -> None:
        if before.premium_since and not after.premium_since: store.mark_boosting_stopped(after.guild.id, after.id)
        elif not before.premium_since and after.premium_since: store.clear_boosting_stopped(after.guild.id, after.id)

    @commands.Cog.listener()
    async def on_member_remove(self, member: discord.Member) -> None:
        store.delete_shares_for_member(member.guild.id, member.id)
        self.pending_shares = {
            key for key in self.pending_shares
            if not (key[0] == member.guild.id and (key[1] == member.id or key[2] == member.id))
        }


class ShareInviteView(discord.ui.View):
    """Public Accept/Decline confirmation for a booster role share invite."""

    def __init__(
        self,
        cog: BoosterRoles,
        guild_id: int,
        owner_id: int,
        target_id: int,
        role_id: int,
        role_name: str,
    ) -> None:
        super().__init__(timeout=300)
        self.cog = cog
        self.guild_id = guild_id
        self.owner_id = owner_id
        self.target_id = target_id
        self.role_id = role_id
        self.role_name = role_name
        self.message: discord.Message | None = None
        self.resolved = False

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.target_id:
            await interaction.response.send_message(
                "Only the invited member can accept or decline this share.",
                ephemeral=True,
            )
            return False
        return True

    def _clear_pending(self) -> None:
        self.cog._clear_pending_share(self.guild_id, self.owner_id, self.target_id)

    async def _finish(self, interaction: discord.Interaction, content: str, embed: discord.Embed) -> None:
        self.resolved = True
        self._clear_pending()
        self.stop()
        for child in self.children:
            if isinstance(child, discord.ui.Button):
                child.disabled = True
        await interaction.response.edit_message(content=content, embed=embed, view=self)

    @discord.ui.button(label="Accept", style=discord.ButtonStyle.success)
    async def accept(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if self.resolved:
            await interaction.response.send_message("This invite was already handled.", ephemeral=True)
            return
        guild = interaction.guild
        if guild is None or guild.id != self.guild_id:
            await interaction.response.send_message("This invite is no longer valid here.", ephemeral=True)
            return

        owner = guild.get_member(self.owner_id)
        target = guild.get_member(self.target_id) or interaction.user
        if not isinstance(target, discord.Member):
            await interaction.response.send_message("You must be a server member to accept.", ephemeral=True)
            return
        if owner is None:
            embed = discord.Embed(
                title="Share invite expired",
                description=f"Could not find the booster who offered **{self.role_name}**.",
                color=discord.Color.dark_grey(),
            )
            await self._finish(interaction, target.mention, embed)
            return

        role = guild.get_role(self.role_id)
        if role is None:
            embed = discord.Embed(
                title="Share invite expired",
                description=f"**{owner.display_name}**'s booster role no longer exists.",
                color=discord.Color.dark_grey(),
            )
            await self._finish(interaction, target.mention, embed)
            return

        ok, message = store.add_role_share(guild.id, owner.id, target.id)
        if not ok:
            embed = discord.Embed(title="Could not share role", description=message, color=discord.Color.red())
            await self._finish(interaction, target.mention, embed)
            return

        error = await self.cog._add_role(target, role)
        if error:
            store.remove_role_share(guild.id, owner.id, target.id)
            embed = discord.Embed(title="Could not assign role", description=error, color=discord.Color.red())
            await self._finish(interaction, target.mention, embed)
            return

        embed = discord.Embed(
            title="Share accepted",
            description=f"{target.mention} accepted **{role.name}** from {owner.mention}.",
            color=discord.Color.green(),
        )
        await self._finish(interaction, f"{target.mention} {owner.mention}", embed)

    @discord.ui.button(label="Decline", style=discord.ButtonStyle.danger)
    async def decline(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if self.resolved:
            await interaction.response.send_message("This invite was already handled.", ephemeral=True)
            return
        embed = discord.Embed(
            title="Share declined",
            description=f"{interaction.user.mention} declined the **{self.role_name}** share invite.",
            color=discord.Color.red(),
        )
        await self._finish(interaction, interaction.user.mention, embed)

    async def on_timeout(self) -> None:
        if self.resolved:
            return
        self._clear_pending()
        for child in self.children:
            if isinstance(child, discord.ui.Button):
                child.disabled = True
        if self.message is None:
            return
        embed = discord.Embed(
            title="Share invite expired",
            description=f"The invite to share **{self.role_name}** expired with no response.",
            color=discord.Color.dark_grey(),
        )
        try:
            await self.message.edit(content=None, embed=embed, view=self)
        except discord.HTTPException:
            pass


class HexModal(discord.ui.Modal):
    def __init__(self, view: "ColorMenuView", target: str) -> None:
        super().__init__(title="Choose a custom hex color")
        self.view_ref, self.target = view, target
        self.value = discord.ui.TextInput(label="Hex color", placeholder="#5865F2", min_length=6, max_length=7, required=True)
        self.add_item(self.value)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        parsed = parse_hex(str(self.value))
        if not parsed:
            await interaction.response.send_message("Use a six-digit hex color such as #5865F2.", ephemeral=True); return
        await interaction.response.defer()
        if self.target == "solid": self.view_ref.pending = {"color_type": "solid", "color_primary": parsed[0], "color_secondary": None}; self.view_ref.mode = "confirm"
        elif self.target == "gradient_first": self.view_ref.pending["color_primary"] = parsed[0]; self.view_ref.mode = "gradient_second"
        else: self.view_ref.pending["color_secondary"] = parsed[0]; self.view_ref.pending["color_type"] = "gradient"; self.view_ref.mode = "confirm"
        self.view_ref.rebuild()
        await self.view_ref.message.edit(embed=self.view_ref.embed(), view=self.view_ref)


class RoleNameModal(discord.ui.Modal):
    def __init__(self, view: "ColorMenuView", action: str) -> None:
        super().__init__(title="Create booster role" if action == "create" else "Rename booster role")
        self.view_ref, self.action = view, action
        current = ""
        if action == "rename":
            record = store.get_booster_role(view.user.guild.id, view.user.id)
            role = view.user.guild.get_role(record["role_id"]) if record else None
            current = role.name if role else ""
        self.value = discord.ui.TextInput(label="Role name", placeholder="e.g. Ruby Booster", default=current or None, min_length=1, max_length=100, required=True)
        self.add_item(self.value)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        name = normalize_role_name(str(self.value))
        if not name:
            await interaction.response.send_message("Enter a role name between 1 and 100 characters.", ephemeral=True); return
        await interaction.response.defer()
        if self.action == "create": ok, text = await self.view_ref.cog._create_role(self.view_ref.user, name)
        else: ok, text = await self.view_ref.cog._rename_role(self.view_ref.user, name)
        self.view_ref.pending = {}
        self.view_ref.mode = "root"
        self.view_ref.set_status(text, ok)
        self.view_ref.rebuild()
        await self.view_ref.message.edit(content=None, embed=self.view_ref.embed(), view=self.view_ref)


class ColorMenuView(discord.ui.View):
    def __init__(self, cog: BoosterRoles, user: discord.Member) -> None:
        super().__init__(timeout=180)
        self.cog, self.user = cog, user
        self.message: discord.InteractionMessage | None = None
        self.mode, self.pending = "root", {}
        self.status: str | None = None
        self.status_ok: bool | None = None
        self.rebuild()

    def set_status(self, text: str | None, ok: bool | None = None) -> None:
        self.status, self.status_ok = text, ok

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.user.id:
            await interaction.response.send_message("This isn't your booster role menu.", ephemeral=True); return False
        return True

    def embed(self) -> discord.Embed:
        record = store.get_booster_role(self.user.guild.id, self.user.id)
        title = "Booster role menu"
        if self.mode == "gradient_second": title = "Choose the second gradient color"
        elif self.mode == "icon_prompt": title = "Set a custom emoji icon"
        elif self.mode == "share": title = "Share your booster role"
        elif self.mode == "confirm": title = "Delete this booster role?" if self.pending.get("action") == "remove" else "Review your change"
        elif self.mode == "expired": title = "Booster role menu expired"
        embed = self.cog._preview_embed(self.user, record, self.pending, title)
        if self.status: embed.description = f"{self.status}\n\n" + (embed.description or "")
        if self.status_ok is True: embed.color = discord.Color.green()
        elif self.status_ok is False: embed.color = discord.Color.red()
        if self.mode == "gradient_first": embed.description += "\n\nChoose the first gradient color."
        if self.mode == "gradient_second": embed.description += "\n\nFirst color selected. Choose the second color."
        if self.mode == "root": embed.description += "\n\nCreate or rename your role, delete it, share it with up to 2 members, or customize its color and icon."
        if self.mode == "share":
            embed.description += (
                "\n\nAdd a member to share your role — they will get a confirmation in this channel "
                "and only receive the role if they accept. Remove someone so you can add them back later."
            )
        return embed

    def rebuild(self) -> None:
        self.clear_items()
        if self.mode == "root":
            select = discord.ui.Select(placeholder="Choose an action", options=[
                discord.SelectOption(label="Create Role", value="create", description="Create your booster role and choose its name"),
                discord.SelectOption(label="Rename Role", value="rename", description="Change the name of your booster role"),
                discord.SelectOption(label="Delete Role", value="delete", description="Remove your personal booster role"),
                discord.SelectOption(label="Share Role", value="share", description="Share with up to 2 members; add or remove them"),
                discord.SelectOption(label="Solid Color", value="solid", description="Pick one color"),
                discord.SelectOption(label="Gradient", value="gradient", description="Blend two colors; Level 3"),
                discord.SelectOption(label="Set Icon", value="icon", description="Use a custom emoji (animated ones become still)"),
            ])
            select.callback = self.choose; self.add_item(select); return
        if self.mode == "share":
            share_ids = store.get_role_shares(self.user.guild.id, self.user.id)
            if len(share_ids) < store.SHARE_LIMIT:
                picker = discord.ui.UserSelect(placeholder="Add a member to share with", min_values=1, max_values=1, row=0)
                picker.callback = self.share_add; self.add_item(picker)
            if share_ids:
                options = []
                for user_id in share_ids:
                    shared = self.user.guild.get_member(user_id)
                    options.append(discord.SelectOption(label=(shared.display_name if shared else f"User {user_id}")[:100], value=str(user_id), description="Remove this member; you can add them back later"))
                remover = discord.ui.Select(placeholder="Remove a member", options=options, min_values=1, max_values=1, row=1)
                remover.callback = self.share_remove; self.add_item(remover)
            back = discord.ui.Button(label="Back", style=discord.ButtonStyle.secondary, row=4); back.callback = self.back; self.add_item(back); return
        if self.mode in {"solid", "gradient_first", "gradient_second"}:
            for index, (label, value) in enumerate(PRESETS):
                button = discord.ui.Button(label=label, style=discord.ButtonStyle.secondary, row=index // 5); button.callback = self._preset_callback(value); self.add_item(button)
            custom = discord.ui.Button(label="Custom Hex", style=discord.ButtonStyle.primary, row=4); custom.callback = self.custom; self.add_item(custom)
        if self.mode == "icon_prompt":
            back = discord.ui.Button(label="Back", style=discord.ButtonStyle.secondary); back.callback = self.back; self.add_item(back); return
        if self.mode == "confirm":
            confirm = discord.ui.Button(label="Confirm", style=discord.ButtonStyle.success); confirm.callback = self.confirm; self.add_item(confirm)
        back = discord.ui.Button(label="Back", style=discord.ButtonStyle.secondary, row=4); back.callback = self.back; self.add_item(back)

    def _preset_callback(self, value: str):
        async def callback(interaction: discord.Interaction) -> None:
            await interaction.response.defer()
            if self.mode == "solid": self.pending = {"color_type": "solid", "color_primary": value, "color_secondary": None}; self.mode = "confirm"
            elif self.mode == "gradient_first": self.pending["color_primary"] = value; self.pending["color_type"] = "gradient"; self.mode = "gradient_second"
            else: self.pending["color_secondary"] = value; self.pending["color_type"] = "gradient"; self.mode = "confirm"
            self.set_status(None); self.rebuild(); await self.message.edit(embed=self.embed(), view=self)
        return callback

    async def choose(self, interaction: discord.Interaction) -> None:
        choice = interaction.data["values"][0]
        role, _record = self.cog._existing_role(self.user.guild, self.user)
        if choice == "create":
            if role:
                await interaction.response.defer()
                self.set_status(f"You already have a booster role named **{role.name}**. Use Rename to change it.", False)
                self.rebuild(); await self.message.edit(content=None, embed=self.embed(), view=self); return
            await interaction.response.send_modal(RoleNameModal(self, "create")); return
        if choice == "rename":
            if not role:
                await interaction.response.defer()
                self.set_status("Create your booster role first, then you can rename it.", False)
                self.rebuild(); await self.message.edit(content=None, embed=self.embed(), view=self); return
            await interaction.response.send_modal(RoleNameModal(self, "rename")); return
        await interaction.response.defer()
        if choice in {"delete", "solid", "gradient", "icon", "share"} and not role:
            self.set_status("Create your booster role first, then you can customize, share, or delete it.", False)
            self.rebuild(); await self.message.edit(content=None, embed=self.embed(), view=self); return
        self.set_status(None)
        if choice == "solid": self.mode = "solid"
        elif choice == "gradient": self.mode = "gradient_first"
        elif choice == "share": self.mode = "share"
        elif choice == "icon":
            self.mode = "icon_prompt"; self.rebuild()
            await self.message.edit(content="Paste a custom emoji in the chat, for example <:sparkles:123456789012345678>. Animated emojis work too: I will use their best still frame. Unicode emoji and attachments are not supported. I will show a preview before applying it.", embed=self.embed(), view=self)
            await self.wait_for_icon(); return
        else: self.pending = {"action": "remove"}; self.mode = "confirm"
        self.rebuild(); await self.message.edit(content=None, embed=self.embed(), view=self)

    async def custom(self, interaction: discord.Interaction) -> None:
        await interaction.response.send_modal(HexModal(self, "solid" if self.mode == "solid" else "gradient_first" if self.mode == "gradient_first" else "gradient_second"))

    async def wait_for_icon(self) -> None:
        while not self.is_finished() and self.mode == "icon_prompt":
            try: message = await self.cog.bot.wait_for("message", timeout=180, check=lambda item: item.author.id == self.user.id and item.guild and item.guild.id == self.user.guild.id and self.mode == "icon_prompt")
            except asyncio.TimeoutError: await self.on_timeout(); return
            parsed = parse_custom_emoji(message.content)
            if not parsed:
                if self.message: await self.message.edit(content="That is not a custom emoji. Paste it in <:name:id> or <a:name:id> format, or use Back.", embed=self.embed(), view=self)
                continue
            self.pending = {"action": "icon", "icon_emoji_id": parsed["id"], "icon_emoji_name": parsed["name"], "icon_animated": parsed["animated"]}; self.mode = "confirm"; self.rebuild()
            if self.message: await self.message.edit(content=f"Emoji received: {emoji_markup(parsed)}.{' It is animated, so I will use its best still frame as the icon.' if parsed['animated'] else ''} Review the preview, then confirm.", embed=self.embed(), view=self)

    async def share_add(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer()
        chosen = interaction.data.get("values", [None])[0] if interaction.data else None
        if not chosen:
            self.set_status("Choose a member to share with.", False)
            self.rebuild(); await self.message.edit(content=None, embed=self.embed(), view=self); return
        try: target_id = int(chosen)
        except (TypeError, ValueError):
            self.set_status("That member could not be used.", False)
            self.rebuild(); await self.message.edit(content=None, embed=self.embed(), view=self); return
        target = self.user.guild.get_member(target_id)
        if not target:
            try: target = await self.user.guild.fetch_member(target_id)
            except discord.HTTPException:
                self.set_status("That member is not in this server.", False)
                self.rebuild(); await self.message.edit(content=None, embed=self.embed(), view=self); return
        ok, text = await self.cog._share_add(self.user, target, interaction.channel)
        self.mode = "share"; self.set_status(text, ok); self.rebuild()
        await self.message.edit(content=None, embed=self.embed(), view=self)

    async def share_remove(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer()
        chosen = interaction.data.get("values", [None])[0] if interaction.data else None
        try: target_id = int(chosen)
        except (TypeError, ValueError):
            self.set_status("Choose a member to remove.", False)
            self.rebuild(); await self.message.edit(content=None, embed=self.embed(), view=self); return
        ok, text = await self.cog._share_remove(self.user, target_id)
        self.mode = "share"; self.set_status(text, ok); self.rebuild()
        await self.message.edit(content=None, embed=self.embed(), view=self)

    async def back(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer(); self.pending = {}; self.mode = "root"; self.set_status(None); self.rebuild(); await self.message.edit(content=None, embed=self.embed(), view=self)

    async def confirm(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer()
        if self.pending.get("action") == "remove": ok, text = await self.cog._remove(self.user)
        elif self.pending.get("action") == "icon": ok, text = await self.cog._apply_icon(self.user, {"id": self.pending["icon_emoji_id"], "name": self.pending["icon_emoji_name"], "animated": self.pending["icon_animated"]})
        elif self.pending.get("color_type") == "gradient": ok, text = await self.cog._apply_color(self.user, "gradient", self.pending["color_primary"], self.pending["color_secondary"])
        else: ok, text = await self.cog._apply_color(self.user, "solid", self.pending["color_primary"], None)
        if ok:
            self.pending = {}
            self.mode = "root"
        self.set_status(text, ok)
        self.rebuild()
        await self.message.edit(content=None, embed=self.embed(), view=self)

    async def on_timeout(self) -> None:
        self.mode = "expired"; self.rebuild()
        for child in self.children: child.disabled = True
        if self.message: await self.message.edit(content="This booster role menu expired. Run /boosterole menu to start again.", embed=self.embed(), view=self)
        self.stop()


async def setup(bot: commands.Bot) -> None: await bot.add_cog(BoosterRoles(bot))
