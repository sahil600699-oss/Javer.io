import re
import discord
from discord.ext import commands

class CustomRoleCommands(commands.Cog):
    """Moderator-managed shortcuts that grant configured Discord roles."""

    def __init__(self, bot):
        self.bot = bot
        self.collection = None
        self._dynamic_names = set()

    async def cog_load(self):
        db = getattr(self.bot, "async_db", None)
        if db is not None:
            self.collection = db["custom_role_commands"]
        await self.reload_all()

    def cog_unload(self):
        for name in list(self._dynamic_names):
            self.bot.remove_command(name)
        self._dynamic_names.clear()

    @staticmethod
    def is_moderator(member):
        perms = getattr(member, "guild_permissions", None)
        return bool(perms and (perms.administrator or perms.manage_roles))

    async def moderator_only(self, ctx):
        if not ctx.guild:
            await ctx.send("❌ Ye command sirf server mein use ho sakti hai.")
            return False
        if not self.is_moderator(ctx.author):
            await ctx.send("❌ Sirf Admin ya Manage Roles permission wale moderators ye command use kar sakte hain.")
            return False
        return True

    async def get_config(self, guild_id):
        if self.collection is None:
            return {}
        doc = await self.collection.find_one({"guild_id": int(guild_id)})
        return (doc or {}).get("commands", {}) or {}

    async def save_config(self, guild_id, configs):
        if self.collection is None:
            return False
        await self.collection.update_one(
            {"guild_id": int(guild_id)},
            {"$set": {"commands": configs}},
            upsert=True
        )
        return True

    def validate_name(self, name):
        name = name.lower().strip()
        if not re.fullmatch(r"[a-z0-9_-]{2,32}", name):
            return None
        if name in {"command", "help"}:
            return None
        return name

    async def register_shortcut(self, guild_id, name):
        name = self.validate_name(name)
        if not name:
            return False
        existing = self.bot.get_command(name)
        if existing and name not in self._dynamic_names:
            return False
        if name in self._dynamic_names:
            return True

        async def shortcut_callback(ctx, member: discord.Member):
            if not await self.moderator_only(ctx):
                return
            configs = await self.get_config(ctx.guild.id)
            role_ids = configs.get(name, [])
            if not role_ids:
                return await ctx.send(f"❌ `!{name}` mein koi role add nahi hai. Moderator: `!command add role {name} @Role`")
            added, skipped, failed = [], [], []
            for role_id in role_ids:
                role = ctx.guild.get_role(int(role_id))
                if role is None:
                    skipped.append(f"`{role_id}` (role deleted)")
                    continue
                if role.is_default() or role.managed or role >= ctx.guild.me.top_role:
                    skipped.append(role.mention)
                    continue
                try:
                    if role in member.roles:
                        skipped.append(role.mention)
                    else:
                        await member.add_roles(role, reason=f"Custom role shortcut !{name} used by {ctx.author}")
                        added.append(role.mention)
                except discord.Forbidden:
                    failed.append(role.mention)
                except discord.HTTPException:
                    failed.append(role.mention)

            lines = []
            if added:
                lines.append("✅ Added: " + ", ".join(added))
            if skipped:
                lines.append("ℹ️ Already has / unavailable: " + ", ".join(skipped))
            if failed:
                lines.append("❌ Could not add: " + ", ".join(failed))
            if not lines:
                lines.append("ℹ️ Koi role add nahi hua.")
            await ctx.send(f"**{member.mention}**\n" + "\n".join(lines))

        cmd = commands.Command(shortcut_callback, name=name, help=f"Moderator shortcut to assign configured roles ({name}).")
        try:
            self.bot.add_command(cmd)
            self._dynamic_names.add(name)
            return True
        except commands.CommandRegistrationError:
            return False

    async def reload_all(self):
        if self.collection is None:
            return
        try:
            cursor = self.collection.find({})
            async for doc in cursor:
                guild_id = int(doc.get("guild_id", 0))
                for name in (doc.get("commands") or {}).keys():
                    await self.register_shortcut(guild_id, name)
        except Exception as exc:
            print(f"[CustomRoleCommands] Could not load saved shortcuts: {type(exc).__name__}: {exc}")

    @commands.group(name="command", invoke_without_command=True)
    async def command_group(self, ctx):
        await ctx.send(
            "**Custom Role Shortcuts**\n"
            "`!command create <name>` — shortcut banao\n"
            "`!command add role <name> @Role` — role add karo\n"
            "`!command remove role <name> @Role` — role remove karo\n"
            "`!command roles <name>` — roles dekho\n"
            "`!command delete <name>` — shortcut delete karo\n"
            "`!command list` — shortcuts ki list"
        )

    @command_group.command(name="create")
    async def create(self, ctx, name: str):
        if not await self.moderator_only(ctx):
            return
        name = self.validate_name(name)
        if not name:
            return await ctx.send("❌ Name 2-32 characters ka ho sakta hai (a-z, 0-9, _ , -). `command` aur `help` reserved hain.")
        configs = await self.get_config(ctx.guild.id)
        if name in configs:
            return await ctx.send(f"❌ `!{name}` pehle se bana hua hai.")
        if self.bot.get_command(name):
            return await ctx.send(f"❌ `!{name}` bot ka existing command hai. Dusra naam choose karo.")
        configs[name] = []
        if not await self.save_config(ctx.guild.id, configs):
            return await ctx.send("❌ MongoDB connected nahi hai. MONGO_URI check karo.")
        if not await self.register_shortcut(ctx.guild.id, name):
            configs.pop(name, None)
            await self.save_config(ctx.guild.id, configs)
            return await ctx.send("❌ Ye command name register nahi ho saka; dusra naam try karo.")
        await ctx.send(f"✅ Custom command `!{name}` create ho gaya. Ab roles add karo: `!command add role {name} @Role`")

    @command_group.command(name="add")
    async def add(self, ctx, action: str = None, name: str = None, role: discord.Role = None):
        if not await self.moderator_only(ctx):
            return
        if (action or "").lower() != "role" or not name or role is None:
            return await ctx.send("❌ Format: `!command add role cup @male`")
        name = name.lower()
        configs = await self.get_config(ctx.guild.id)
        if name not in configs:
            return await ctx.send(f"❌ `!{name}` custom command nahi mila.")
        if role.is_default() or role.managed:
            return await ctx.send("❌ Is role ko shortcut mein add nahi kar sakte.")
        if role.id in [int(x) for x in configs[name]]:
            return await ctx.send(f"ℹ️ {role.mention} pehle se `!{name}` mein added hai.")
        configs[name].append(role.id)
        if not await self.save_config(ctx.guild.id, configs):
            configs[name].remove(role.id)
            return await ctx.send("❌ MongoDB connected nahi hai.")
        await ctx.send(f"✅ {role.mention} role `!{name}` mein add ho gaya.")

    @command_group.command(name="remove")
    async def remove(self, ctx, action: str = None, name: str = None, role: discord.Role = None):
        if not await self.moderator_only(ctx):
            return
        if (action or "").lower() != "role" or not name or role is None:
            return await ctx.send("❌ Format: `!command remove role cup @male`")
        name = name.lower()
        configs = await self.get_config(ctx.guild.id)
        if name not in configs:
            return await ctx.send(f"❌ `!{name}` custom command nahi mila.")
        role_ids = [int(x) for x in configs[name]]
        if role.id not in role_ids:
            return await ctx.send(f"❌ {role.mention} `!{name}` mein added nahi hai.")
        configs[name] = [rid for rid in role_ids if rid != role.id]
        if not await self.save_config(ctx.guild.id, configs):
            return await ctx.send("❌ MongoDB connected nahi hai.")
        await ctx.send(f"✅ {role.mention} role `!{name}` se remove ho gaya.")

    @command_group.command(name="roles")
    async def roles(self, ctx, name: str):
        if not await self.moderator_only(ctx):
            return
        name = name.lower()
        configs = await self.get_config(ctx.guild.id)
        if name not in configs:
            return await ctx.send(f"❌ `!{name}` custom command nahi mila.")
        roles = [ctx.guild.get_role(int(rid)) for rid in configs[name]]
        mentions = [r.mention for r in roles if r]
        await ctx.send(f"**`!{name}` ke roles:**\n" + ("\n".join(mentions) if mentions else "Abhi koi role add nahi hai."))

    @command_group.command(name="delete")
    async def delete(self, ctx, name: str):
        if not await self.moderator_only(ctx):
            return
        name = name.lower()
        configs = await self.get_config(ctx.guild.id)
        if name not in configs:
            return await ctx.send(f"❌ `!{name}` custom command nahi mila.")
        configs.pop(name, None)
        if not await self.save_config(ctx.guild.id, configs):
            return await ctx.send("❌ MongoDB connected nahi hai.")
        self.bot.remove_command(name)
        self._dynamic_names.discard(name)
        await ctx.send(f"✅ Custom command `!{name}` delete ho gaya.")

    @command_group.command(name="list")
    async def list_commands(self, ctx):
        if not await self.moderator_only(ctx):
            return
        configs = await self.get_config(ctx.guild.id)
        if not configs:
            return await ctx.send("ℹ️ Is server mein abhi koi custom role command nahi hai.")
        lines = []
        for name, ids in sorted(configs.items()):
            live = sum(1 for rid in ids if ctx.guild.get_role(int(rid)))
            lines.append(f"• `!{name}` — **{live}** role(s)")
        await ctx.send("**Custom Role Commands**\n" + "\n".join(lines))

async def setup(bot):
    await bot.add_cog(CustomRoleCommands(bot))
