from __future__ import annotations

import asyncio
import os
import logging
import hashlib
import sqlite3
from contextlib import closing
from pathlib import Path
from urllib.parse import urlencode

import diner_pass
from city_perks_activity import ACTIVITY_LABELS, ActivityQueue
from city_perks_discord import CityPerksView, summary as city_perks_summary
from crew import MODES as CREW_MODES
from daily_bonus import DAYS as BONUS_DAYS, requirement as bonus_requirement, reward_label as bonus_label
from group_orders import packing_list

import discord
from discord import app_commands
from discord.ext import commands, tasks

from snr_core import (
    AVERAGE_DESSERT_COST,
    AVERAGE_DRINK_COST,
    AVERAGE_FOOD_COST,
    DEALS,
    SNRDatabase,
    VIP_LEVELS,
    birdy_post,
    normalize_name,
    vip_level_for_sales,
)
from web_portal import start_web_server
from reward_claims import ClaimStore
from raffles import RaffleStore
from customer_accounts import Accounts
from customer_services import ACTION_LABELS, CustomerServices
from delivery_orders import ACTIVE_STATUSES, DeliveryStore
from staff_shifts import StaffShifts
from alert_channels import AlertChannels, CHANNEL_TYPES
from staff_onboarding import StaffOnboarding


TOKEN = os.getenv("DISCORD_TOKEN")
GUILD_ID = int(os.getenv("GUILD_ID", "0"))
STAFF_ROLE_NAME = os.getenv("STAFF_ROLE_NAME", "SNR Staff")
MANAGER_ROLE_NAME = os.getenv("MANAGER_ROLE_NAME", "SNR Management")
OWNER_ROLE_NAME = os.getenv("OWNER_ROLE_NAME", "SNR Owner")
WEBSITE_URL = os.getenv("WEBSITE_URL", "https://worker-production-2c48.up.railway.app").rstrip("/")
DINER_NAME = "Casey’s Diner"
LOGO_URL = f"{WEBSITE_URL}/diner-icon.png?v=brand"
PREVIOUS_DATABASE = Path(os.getenv("DATABASE_PATH", "snr_staff_hub.db")).resolve()
DATABASE_PATH = Path(os.getenv(
    "CASEYS_DATABASE_PATH", str(PREVIOUS_DATABASE.with_name("caseys_diner.db"))
)).resolve()
if DATABASE_PATH == PREVIOUS_DATABASE:
    raise RuntimeError("Casey’s Diner requires a database path separate from the previous database.")
PORT = int(os.getenv("PORT", "8080"))

intents = discord.Intents.default()
# Enable the matching privileged intent in the Discord Developer Portal.
intents.members = True
bot = commands.Bot(command_prefix="!", intents=intents)
db = SNRDatabase(str(DATABASE_PATH))
onboarding = StaffOnboarding(db, STAFF_ROLE_NAME, MANAGER_ROLE_NAME, OWNER_ROLE_NAME)
db_lock = asyncio.Lock()
claims = ClaimStore(db)
claims.retire_pending()
accounts = Accounts(db)
orders = DeliveryStore(db)
shifts = StaffShifts(db)
raffles = RaffleStore(db)
services = CustomerServices(db)
alert_channels = AlertChannels(db)


def seed_discord_routes():
    """Copy channel destinations once, without copying any business records."""
    settings = {
        "web_delivery_settings": ("id", "channel_id", "guild_id"),
        "web_claim_settings": ("id", "channel_id", "guild_id"),
        "customer_account_notification_settings": ("id", "channel_id", "guild_id"),
        "discord_alert_channels": ("guild_id", "alert_type", "channel_id", "updated_at"),
    }
    with db.connect() as destination:
        destination.execute("CREATE TABLE IF NOT EXISTS caseys_setup (key TEXT PRIMARY KEY)")
        destination.execute("BEGIN IMMEDIATE")
        if destination.execute("SELECT 1 FROM caseys_setup WHERE key='discord_routes'").fetchone():
            return
        if PREVIOUS_DATABASE.is_file():
            with sqlite3.connect(f"{PREVIOUS_DATABASE.as_uri()}?mode=ro", uri=True) as source:
                for table, columns in settings.items():
                    if not source.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)).fetchone():
                        continue
                    names = ", ".join(columns)
                    placeholders = ", ".join("?" for _ in columns)
                    rows = source.execute(f"SELECT {names} FROM {table}")
                    if table == "discord_alert_channels":
                        rows = (row for row in rows if row[1] != "city_run_claims")
                    destination.executemany(
                        f"INSERT OR IGNORE INTO {table} ({names}) VALUES ({placeholders})", rows
                    )
        destination.execute("INSERT INTO caseys_setup VALUES ('discord_routes')")


seed_discord_routes()


def money(value: float | int) -> str:
    return f"£{float(value):,.2f}"


def has_role(interaction: discord.Interaction, role_name: str) -> bool:
    if not isinstance(interaction.user, discord.Member):
        return False
    if interaction.user.guild_permissions.administrator:
        return True
    return any(role.name == role_name for role in interaction.user.roles)


def is_staff(interaction: discord.Interaction) -> bool:
    return (has_role(interaction, STAFF_ROLE_NAME) or has_role(interaction, MANAGER_ROLE_NAME)
            or has_role(interaction, OWNER_ROLE_NAME)
            or (isinstance(interaction.user, discord.Member) and onboarding.is_staff(interaction.user)))


def is_owner(interaction: discord.Interaction) -> bool:
    return has_role(interaction, OWNER_ROLE_NAME)


async def require_owner(interaction: discord.Interaction) -> bool:
    if is_owner(interaction):
        return True
    message = "❌ This control is restricted to diner owners."
    if interaction.response.is_done():
        await interaction.followup.send(message, ephemeral=True)
    else:
        await interaction.response.send_message(message, ephemeral=True)
    return False


def city_perks_guild_id() -> int:
    if GUILD_ID:
        return GUILD_ID
    with closing(db.connect()) as conn:
        config = conn.execute("SELECT guild_id FROM web_delivery_settings WHERE id=1").fetchone()
    return int(config["guild_id"]) if config else 0


async def require_city_perks_owner(interaction: discord.Interaction) -> bool:
    guild_id = city_perks_guild_id()
    if not guild_id or interaction.guild_id != guild_id:
        await send_ephemeral(interaction, "Open City Perks in the configured Casey’s Diner server.")
        return False
    return await require_owner(interaction)


async def open_city_perks(interaction: discord.Interaction) -> None:
    if await require_city_perks_owner(interaction):
        store = orders.city_perks
        await send_ephemeral(interaction, embed=city_perks_summary(store),
                             view=CityPerksView(store, WEBSITE_URL, require_city_perks_owner))


def staff_ping(channel):
    role = discord.utils.get(channel.guild.roles, name=STAFF_ROLE_NAME)
    if not role:
        return None, discord.AllowedMentions.none()
    return role.mention, discord.AllowedMentions(roles=[role])


def management_ping(channel):
    role = (discord.utils.get(channel.guild.roles, name=MANAGER_ROLE_NAME)
            or discord.utils.get(channel.guild.roles, name=OWNER_ROLE_NAME))
    if not role:
        return None, discord.AllowedMentions.none()
    return role.mention, discord.AllowedMentions(roles=[role])


async def require_staff(interaction: discord.Interaction) -> bool:
    if is_staff(interaction):
        return True
    if interaction.response.is_done():
        await interaction.followup.send("❌ Casey’s Diner is staff-only.", ephemeral=True)
    else:
        await interaction.response.send_message("❌ Casey’s Diner is staff-only.", ephemeral=True)
    return False


async def routed_alert_channel(row, alert_type):
    """Use a dedicated owner-selected channel, with the record's old route as fallback."""
    guild_id = str(row.get("guild_id") or "")
    channel_id = alert_channels.channel_id(alert_type, guild_id, row.get("channel_id"))
    if not channel_id:
        return None
    channel = bot.get_channel(int(channel_id)) or await bot.fetch_channel(int(channel_id))
    if not isinstance(channel, discord.TextChannel) or str(channel.guild.id) != guild_id:
        return None
    return channel


def can_post_private_alert(channel, guild_id):
    if not isinstance(channel, discord.TextChannel) or str(channel.guild.id) != guild_id:
        return False
    member = channel.guild.me
    if member is None or channel.permissions_for(channel.guild.default_role).view_channel:
        return False
    permissions = channel.permissions_for(member)
    return permissions.view_channel and permissions.send_messages and permissions.embed_links


async def reward_alert_channels(row):
    """Prefer the configured route, then the guild's private reward channel."""
    guild_id = str(row["guild_id"])
    configured = alert_channels.channel_id("reward_requests", guild_id)
    guild = bot.get_guild(int(guild_id))
    named = []
    if guild:
        named = [
            channel for channel in guild.text_channels
            if channel.name.strip(" -_🎁️").casefold() in {
                "reward-requests", "caseys-reward-requests", "snr-reward-requests"
            } and can_post_private_alert(channel, guild_id)
        ]
    automatic = str(named[0].id) if len(named) == 1 else None
    for channel_id in dict.fromkeys((configured, automatic, row["channel_id"])):
        if not channel_id:
            continue
        try:
            channel = bot.get_channel(int(channel_id)) or await bot.fetch_channel(int(channel_id))
        except (discord.Forbidden, discord.NotFound):
            logging.warning("Cannot access Discord reward channel %s", channel_id)
            continue
        if can_post_private_alert(channel, guild_id):
            yield channel


async def send_reward_alert(row):
    async for channel in reward_alert_channels(row):
        mention, allowed = staff_ping(channel)
        if not mention:
            mention, allowed = management_ping(channel)
        try:
            message = await channel.send(
                content=mention, embed=custom_reward_embed(row),
                view=CustomRewardRequestView(row["id"]), allowed_mentions=allowed,
            )
        except (discord.Forbidden, discord.NotFound):
            logging.warning("Cannot send reward request %s to channel %s", row["id"], channel.id)
            continue
        services.reward_notified(row["id"], message.id)
        return
    logging.warning("No usable private Discord channel for reward request %s", row["id"])


def channel_setup_text(guild_id):
    lines = []
    for row in alert_channels.status(guild_id):
        if row["channel_id"]:
            destination = f"<#{row['channel_id']}>"
        elif row["alert_type"] == "city_perks":
            destination = "Auto-detects a private partnered-buisness channel"
        else:
            destination = "Not assigned — using existing fallback"
        lines.append(f"• **{row['label']}** → {destination}")
    return ("📂 **CASEY’S DINER CHANNEL ROUTING**\n"
            "Run this screen inside the destination channel, then tap what belongs there. "
            "Operational alerts must be private; **Owner Announcements** may be public.\n\n"
            + "\n".join(lines))


class ChannelSetupView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=300)
        icons = {
            "announcements": "📣",
            "new_accounts": "👤", "active_orders": "🚗", "completed_orders": "✅",
            "raffle_requests": "🎟️", "customer_help": "💬",
            "reward_requests": "🎁", "reviews_issues": "⭐", "city_perks": "🏦",
        }
        for index, (alert_type, label) in enumerate((kind, label) for kind, label in CHANNEL_TYPES.items() if kind in icons):
            button = discord.ui.Button(label=label, emoji=icons[alert_type],
                                       style=discord.ButtonStyle.primary, row=index // 4)

            async def callback(interaction, chosen=alert_type, chosen_label=label):
                check_owner = require_city_perks_owner if chosen == "city_perks" else require_owner
                if not await check_owner(interaction):
                    return
                channel = interaction.channel
                if not isinstance(channel, discord.TextChannel):
                    await interaction.response.send_message("Use this inside a private Discord text channel.", ephemeral=True)
                    return
                permissions = channel.permissions_for(channel.guild.me)
                if not (permissions.view_channel and permissions.send_messages and permissions.embed_links):
                    await interaction.response.send_message(
                        "The bot needs permission to view this channel, send messages and embed links.",
                        ephemeral=True)
                    return
                if (chosen != "announcements"
                        and channel.permissions_for(channel.guild.default_role).view_channel):
                    await interaction.response.send_message(
                        "Operational alerts must use a private staff channel. Only **Owner Announcements** may use a public channel.",
                        ephemeral=True)
                    return
                alert_channels.configure(chosen, channel.id, channel.guild.id,
                                         interaction.user.id, str(interaction.user))
                # Keep the original feature setup working on installations that have not used the older commands.
                if chosen == "active_orders":
                    orders.configure(channel.id, channel.guild.id, interaction.user.id, str(interaction.user))
                elif chosen == "new_accounts":
                    accounts.configure_notifications(channel.id, channel.guild.id,
                                                     interaction.user.id, str(interaction.user))
                await interaction.response.edit_message(
                    content=f"✅ **{chosen_label}** will now go to {channel.mention}.\n\n"
                            + channel_setup_text(channel.guild.id),
                    view=ChannelSetupView(), embed=None)

            button.callback = callback
            self.add_item(button)


async def send_ephemeral(interaction: discord.Interaction, content=None, *, embed=None, view=None,
                         delete_after=None) -> None:
    """Replace a temporary menu, or send a fresh private response."""
    # Owner actions are an audit trail. Never schedule their bot response for deletion.
    if delete_after and is_owner(interaction):
        delete_after = None
    if interaction.response.is_done():
        await interaction.followup.send(
            content=content, embed=embed, view=view, ephemeral=True, delete_after=delete_after)
    elif interaction.message and interaction.message.flags.ephemeral:
        await interaction.response.edit_message(content=content, embed=embed, view=view)
        if delete_after:
            asyncio.create_task(delete_response_later(interaction, delete_after))
    else:
        await interaction.response.send_message(
            content=content, embed=embed, view=view, ephemeral=True, delete_after=delete_after)


async def delete_response_later(interaction: discord.Interaction, seconds: float) -> None:
    """Delete a temporary response without ever deleting a public source message."""
    await asyncio.sleep(seconds)
    response_type = getattr(interaction.response.type, "name", "")
    if (interaction.message and not interaction.message.flags.ephemeral
            and response_type in {"message_update", "deferred_message_update"}):
        logging.warning("Refused to delete a public Discord message during temporary-menu cleanup")
        return
    try:
        await interaction.delete_original_response()
    except (discord.NotFound, discord.HTTPException):
        pass


def branded_embed(**kwargs) -> discord.Embed:
    embed = discord.Embed(**kwargs)
    embed.set_thumbnail(url=LOGO_URL)
    return embed


profile_lock = asyncio.Lock()


async def sync_diner_profile(force=False):
    """Apply each profile image once per release, with a manual retry for owners."""
    async with profile_lock:
        if bot.user is None:
            return
        avatar = Path(__file__).with_name("diner-avatar.png").read_bytes()
        revision = hashlib.sha256(avatar).hexdigest()
        bot_key = f"discord_profile:{bot.user.id}:{revision}"
        app_key = f"discord_app_icon:{bot.user.id}:{revision}"
        with db.connect() as conn:
            applied = {row[0] for row in conn.execute(
                "SELECT key FROM caseys_setup WHERE key IN (?, ?)", (bot_key, app_key)
            )}
        if force or bot_key not in applied:
            changes = {}
            if force or bot_key not in applied:
                changes["avatar"] = avatar
            if bot.user.name != DINER_NAME:
                changes["username"] = DINER_NAME
            await bot.user.edit(**changes)
            with db.connect() as conn:
                conn.execute("INSERT OR IGNORE INTO caseys_setup VALUES (?)", (bot_key,))
        if force or app_key not in applied:
            info = await bot.application_info()
            await info.edit(icon=avatar)
            with db.connect() as conn:
                conn.execute("INSERT OR IGNORE INTO caseys_setup VALUES (?)", (app_key,))


def panel_embed() -> discord.Embed:
    embed = branded_embed(
        title="🍔 CASEY’S DINER — PRO STAFF HUB",
        description=(
            "Four clear starting points. Temporary menus replace themselves so this channel stays tidy.\n\n"
            "💷 **New Sale** — record a purchase\n"
            "🔔 **Live Queue** — every order and request waiting for staff\n"
            "👥 **Customers** — accounts and rewards\n"
            "🧰 **Staff & Tools** — clocking, reports, raffle and owner controls\n\n"
            "Customers do **not** need Discord."
        ),
        colour=discord.Colour.gold(),
    )
    embed.add_field(
        name="Express Sale",
        value="Tap **New Sale**, choose the customer, then tap their meal. Normal ×1 sales record immediately.",
        inline=False)
    embed.set_footer(text="Casey’s Diner • Staff access only • Owner controls require owner access")
    return embed


def customer_embed(customer: dict) -> discord.Embed:
    membership = customer["membership"]
    embed = branded_embed(
        title=f"🍔 {customer['display_name']}",
        colour=discord.Colour.orange(),
    )
    embed.add_field(name="Loyalty Points", value=f"**{customer['loyalty_points']}**", inline=True)
    embed.add_field(name="Sales", value=f"**{customer['lifetime_sales']}**", inline=True)
    embed.add_field(name="Revenue", value=f"**{money(customer['revenue'])}**", inline=True)
    embed.add_field(name="Production Cost", value=f"**{money(customer['production_cost'])}**", inline=True)
    embed.add_field(
        name="Gross Profit",
        value=f"**{money(customer['gross_profit'])}** ({customer['profit_margin']:.1f}%)",
        inline=True,
    )
    embed.add_field(
        name="Items Sold",
        value=f"**{customer['food_sold']} food • {customer['drinks_sold']} drinks**",
        inline=True,
    )
    embed.add_field(name="Website Account", value=f"**{accounts.status(customer['display_name'])}**", inline=True)
    birthday = orders.birthday_status(customer['customer_key'])
    birthday_value = ((f"**{birthday['date']}** • Rewards currently paused" if not birthday['active'] else
                       f"**{birthday['date']}** • {birthday['reward']}")
                      + ("\n🎂 **REWARD READY TODAY**" if birthday['eligible'] else "")
                      if birthday['saved'] else "Not added")
    embed.add_field(name="Birthday Reward", value=birthday_value, inline=True)
    progress = (f"{membership['remaining']} purchase(s) to {membership['next_level']}"
                if membership['next_level'] else ("Owner-set membership" if membership['manual'] else "Highest level reached"))
    embed.add_field(
        name=f"{membership['emoji']} Customer Membership",
        value=(f"**{membership['name']}**\n{progress}\n"
               f"Per purchase bonus: +{membership['bonus_points']} loyalty point(s)\n"
               f"Delivery: **{'FREE' if int(membership['delivery_fee']) == 0 else money(membership['delivery_fee'])}**"),
        inline=False,
    )
    fee = orders.outstanding_fee(customer['customer_key'])
    embed.add_field(
        name="⚠️ Delivery Account",
        value=(f"**{money(fee['amount'])} OWED — WASTED JOURNEY**" if fee else "**CLEAR**"),
        inline=False,
    )
    rewards = customer["unclaimed_rewards"]
    if rewards:
        lines = [f"`{r['reward_code']}` — {r['description']}" for r in rewards[:8]]
        embed.add_field(name="🎁 Unclaimed Rewards", value="\n".join(lines), inline=False)
    else:
        embed.add_field(name="🎁 Unclaimed Rewards", value="None", inline=False)
    return embed


def customer_leaderboard_embed() -> discord.Embed:
    board = db.monthly_leaderboard(limit=10)
    medals = {1: "🥇", 2: "🥈", 3: "🥉"}
    lines = []
    for row in board["rows"]:
        marker = medals.get(row["rank"], f"**#{row['rank']}**")
        lines.append(
            f"{marker} **{discord.utils.escape_markdown(row['display_name'])}** — "
            f"**{money(row['spend'])}** • {row['purchases']} purchase(s)"
        )
    embed = branded_embed(
        title="🏆 CASEY’S DINER CHAMPIONS — MONTHLY CUSTOMER CHASE",
        description=(
            f"**{board['period']} • {board['days_left']} days left**\n"
            "Every confirmed purchase moves customers up the table. The **#1 spender at month end** "
            "becomes Diner Champion and wins the monthly giveaway.\n\n"
            + ("\n".join(lines) if lines else "No qualifying purchases yet — the first customer takes the crown!")
        ),
        colour=discord.Colour.gold(),
    )
    embed.add_field(
        name="🎁 Monthly Giveaway",
        value="The final #1 customer qualifies for the monthly prize. Owner/staff confirm the winner and prize handover.",
        inline=False,
    )
    excluded = int(board.get("excluded_customers", 0))
    embed.set_footer(text=("Confirmed non-voided sales only • Automatically resets each calendar month"
                           + (f" • {excluded} owner-excluded" if excluded else "")))
    return embed


class LeaderboardManagementView(discord.ui.View):
    """Owner-only controls that keep test accounts out of the monthly chase."""

    def __init__(self):
        super().__init__(timeout=180)

    @discord.ui.button(label="Remove Person", emoji="➖", style=discord.ButtonStyle.danger)
    async def exclude_customer(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if await require_owner(interaction):
            await show_customer_picker(interaction, "leaderboard_exclude")

    @discord.ui.button(label="Put Person Back", emoji="➕", style=discord.ButtonStyle.success)
    async def restore_customer(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if not await require_owner(interaction):
            return
        if not db.leaderboard_customer_names(excluded=True):
            await send_ephemeral(
                interaction, "ℹ️ Nobody is currently removed from the leaderboard.",
                view=LeaderboardManagementView())
            return
        await show_customer_picker(interaction, "leaderboard_restore")

    @discord.ui.button(label="Refresh Table", emoji="🔄", style=discord.ButtonStyle.secondary)
    async def refresh(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if await require_owner(interaction):
            await send_ephemeral(
                interaction, embed=customer_leaderboard_embed(), view=LeaderboardManagementView())


def sale_embed(result: dict) -> discord.Embed:
    deal = result["deal"]
    customer = result["customer"]
    quantity = int(result.get("quantity", 1))
    total_price = deal.price * quantity
    total_cost = deal.production_cost * quantity
    total_profit = deal.gross_profit * quantity
    embed = branded_embed(
        title="✅ CASEY’S DINER SALE RECORDED",
        colour=discord.Colour.green(),
    )
    embed.add_field(name="Customer", value=f"**{customer['display_name']}**", inline=True)
    embed.add_field(name="Deal", value=f"**{deal.name} ×{quantity}**", inline=True)
    embed.add_field(name="Sale", value=f"**{money(total_price)}**", inline=True)
    embed.add_field(name="Items", value=deal.item_summary, inline=True)
    if deal.key == "mystery_box" and not total_cost:
        embed.add_field(name="Production Cost", value="Mystery Box cost pending", inline=True)
        profit_value = "Pending production cost"
    else:
        embed.add_field(name="Production Cost", value=f"**{money(total_cost)}**", inline=True)
        profit_value = f"**{money(total_profit)}** ({deal.profit_margin:.1f}%)"
    embed.add_field(
        name="Gross Profit",
        value=profit_value,
        inline=True,
    )
    awarded_points = int(result.get("loyalty_awarded", deal.loyalty_points))
    loyalty_value = f"+{awarded_points} earned · {customer['loyalty_points']} total"
    embed.add_field(name="Loyalty Points", value=loyalty_value, inline=True)
    membership = customer["membership"]
    embed.add_field(name="Membership", value=f"{membership['emoji']} **{membership['name']}**", inline=True)
    transaction_ids = result.get("transaction_ids") or [result["transaction_id"]]
    transaction_text = transaction_ids[0] if len(transaction_ids) == 1 else f"{transaction_ids[0]} to {transaction_ids[-1]}"
    embed.set_footer(text=f"Transaction {transaction_text}")
    return embed



def finance_embed(stats: dict, title: str) -> discord.Embed:
    embed = branded_embed(title=title, colour=discord.Colour.green())
    embed.add_field(name="Sales", value=f"**{stats['sales']}**", inline=True)
    embed.add_field(name="Revenue", value=f"**{money(stats['revenue'])}**", inline=True)
    embed.add_field(name="Production Cost", value=f"**{money(stats['production_cost'])}**", inline=True)
    embed.add_field(name="Gross Profit", value=f"**{money(stats['gross_profit'])}**", inline=True)
    embed.add_field(name="Profit Margin", value=f"**{stats['profit_margin']:.1f}%**", inline=True)
    embed.add_field(name="Food/Desserts", value=f"**{stats['food']}**", inline=True)
    embed.add_field(name="Drinks", value=f"**{stats['drinks']}**", inline=True)
    embed.add_field(name="Loyalty Points", value=f"**{stats['loyalty']}**", inline=True)
    breakdown = "\n".join(
        (
            f"• **{d['deal_name']} ×{d['quantity']}** — "
            f"Revenue {money(d['revenue'])} • Cost {money(d['production_cost'])} • "
            f"Profit {money(d['gross_profit'])} ({d['profit_margin']:.1f}%)"
        )
        for d in stats["deals"]
    ) or "No sales recorded for this period."
    embed.add_field(name="Deal Profit Breakdown", value=breakdown[:1024], inline=False)
    embed.set_footer(
        text=(
            f"Average costs: food {money(AVERAGE_FOOD_COST)} • drink {money(AVERAGE_DRINK_COST)} • "
            f"dessert {money(AVERAGE_DESSERT_COST)} • Excludes reward packs and overheads"
        )
    )
    return embed


def closing_report_embed(stats: dict, delivery: dict) -> discord.Embed:
    embed = branded_embed(title="🔒 CASEY’S DINER DAILY CLOSING REPORT", colour=discord.Colour.gold())
    embed.description = "Owner-only snapshot for today in UK time. This does not reset or delete anything."
    embed.add_field(name="Completed Sales", value=f"**{stats['sales']}**", inline=True)
    embed.add_field(name="Revenue", value=f"**{money(stats['revenue'])}**", inline=True)
    embed.add_field(name="Gross Profit", value=f"**{money(stats['gross_profit'])}**", inline=True)
    embed.add_field(name="Production Cost", value=f"**{money(stats['production_cost'])}**", inline=True)
    embed.add_field(name="Profit Margin", value=f"**{stats['profit_margin']:.1f}%**", inline=True)
    embed.add_field(name="Loyalty Points", value=f"**{stats['loyalty']}**", inline=True)
    embed.add_field(name="Website Orders", value=(f"**{delivery['orders']} paid**\n"
                    f"{delivery['deliveries']} delivery • {delivery['pickups']} pickup • {delivery.get('instore', 0)} in store"), inline=True)
    embed.add_field(name="Order Adjustments", value=(f"Delivery fees: **{money(delivery['delivery_fees'])}**\n"
                    f"Code discounts: **−{money(delivery['code_discounts'])}**\n"
                    f"Birthday rewards: **−{money(delivery['birthday_discounts'])}**"), inline=True)
    embed.add_field(name="Still Open", value=f"**{delivery['active_orders']} order(s)**", inline=True)
    embed.add_field(name="Wasted Journeys Today", value=(f"**{delivery['wasted_journeys']}** • "
                    f"{money(delivery['wasted_fees'])} charged"), inline=True)
    embed.add_field(name="Birthday Rewards Due", value=f"**{delivery['birthday_rewards_due']}**", inline=True)
    breakdown = "\n".join(f"• {row['deal_name']} ×{row['quantity']} — {money(row['revenue'])}"
                          for row in stats['deals']) or "No completed sales today."
    embed.add_field(name="Deals Sold", value=breakdown[:1024], inline=False)
    embed.set_footer(text="Run this again at any time for the latest totals • UK day")
    return embed


async def send_name_result(interaction: discord.Interaction, action: str, entered_name: str) -> None:
    exact = db.get_customer(entered_name)
    if exact:
        await continue_action(interaction, action, exact["display_name"])
        return
    suggestion = db.suggest_name(entered_name)
    if suggestion and normalize_name(suggestion) != normalize_name(entered_name):
        await send_ephemeral(
            interaction,
            f"Did you mean **{suggestion}**?",
            view=NameChoiceView(action, entered_name, suggestion),
        )
        return
    await continue_action(interaction, action, entered_name)


async def continue_action(interaction: discord.Interaction, action: str, name: str) -> None:
    if action == "sale":
        shown = ' '.join(p.capitalize() for p in name.split())
        message = (f"Customer: **{discord.utils.escape_markdown(shown)}**\n"
                   "Tap a meal to record **×1 immediately**, or choose **Multiple Items**.")
        await send_ephemeral(interaction, message, view=ExpressSaleView(name))
        return
    if action == "account_create":
        try:
            code = accounts.issue_setup(name, str(interaction.user.id), str(interaction.user))
            customer = db.get_customer(name)
            message = (
                f"✅ Website account created for **{discord.utils.escape_markdown(customer['display_name'])}**.\n"
                f"One-time setup code: `{code}`\n"
                "Give this code privately to that customer after checking their in-game identity. "
                "It expires after 24 hours. They use it once to choose their own password."
            )
        except ValueError as exc:
            message = f"❌ {exc}"
        await send_ephemeral(interaction, message)
        return
    customer = db.get_customer(name)
    if not customer:
        message = "ℹ️ Customer not found. Record their first sale to create them."
        await send_ephemeral(interaction, message, delete_after=5)
        return
    if action == "raffle_manual":
        await send_ephemeral(
            interaction,
            f"Customer: **{discord.utils.escape_markdown(customer['display_name'])}**\nContinue to enter the numbers they have paid for.",
            view=RaffleNumbersLaunchView(customer["display_name"]),
        )
        return
    if action == "account_reset":
        if not await require_owner(interaction):
            return
        message = (
            f"🔐 Reset the website password for **{discord.utils.escape_markdown(customer['display_name'])}**?\n"
            "This will immediately sign them out and disable their old password. "
            "You will receive a private, one-use reset link to give only to that customer."
        )
        await send_ephemeral(interaction, message, view=PasswordResetConfirmView(customer['display_name']))
    elif action in ("leaderboard_exclude", "leaderboard_restore"):
        if not await require_owner(interaction):
            return
        exclude = action == "leaderboard_exclude"
        try:
            updated = db.set_leaderboard_excluded(
                customer["display_name"], exclude, str(interaction.user.id), str(interaction.user))
        except ValueError as exc:
            await send_ephemeral(interaction, f"❌ {exc}")
            return
        verb = "removed from" if exclude else "restored to"
        await send_ephemeral(
            interaction,
            f"✅ **{discord.utils.escape_markdown(updated['display_name'])}** has been {verb} the monthly leaderboard.\n"
            "Their account, loyalty points, membership and sales history have not been changed.",
            view=LeaderboardManagementView(),
        )
    elif action == "check":
        await send_ephemeral(interaction, embed=customer_embed(customer))
    elif action == "vip":
        if not await require_owner(interaction):
            return
        message = (f"Manage membership for **{discord.utils.escape_markdown(customer['display_name'])}**.\n"
                   f"Current level: {customer['membership']['emoji']} **{customer['membership']['name']}**")
        view = VIPLevelView(customer['display_name'])
        await send_ephemeral(interaction, message, view=view)
    elif action == "redeem":
        rewards = customer["unclaimed_rewards"]
        if not rewards:
            message = f"ℹ️ **{customer['display_name']}** has no unclaimed rewards."
            await send_ephemeral(interaction, message, delete_after=5)
        else:
            message = f"Choose the reward being given to **{customer['display_name']}**:"
            view = RewardView(rewards)
            await send_ephemeral(interaction, message, view=view)


class NameModal(discord.ui.Modal):
    customer_name = discord.ui.TextInput(
        label="Customer character name",
        placeholder="Example: Cody Ortega",
        min_length=2,
        max_length=60,
    )

    def __init__(self, action: str):
        titles = {"sale": "Record Sale", "account_create": "Create Website Account",
                  "account_reset": "Reset Website Password", "raffle_manual": "Add Paid Raffle Entry",
                  "leaderboard_exclude": "Remove From Leaderboard",
                  "leaderboard_restore": "Restore To Leaderboard"}
        super().__init__(title=titles.get(action, "Find Customer"))
        self.action = action

    async def on_submit(self, interaction: discord.Interaction) -> None:
        if not await require_staff(interaction):
            return
        await send_name_result(interaction, self.action, str(self.customer_name))


class NameChoiceView(discord.ui.View):
    def __init__(self, action: str, entered: str, suggested: str):
        super().__init__(timeout=120)
        self.action = action
        self.entered = entered
        self.suggested = suggested

    @discord.ui.button(label="Use suggested customer", style=discord.ButtonStyle.success)
    async def use_suggestion(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if await require_staff(interaction):
            await continue_action(interaction, self.action, self.suggested)

    @discord.ui.button(label="Create as new", style=discord.ButtonStyle.secondary)
    async def use_new(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if await require_staff(interaction):
            await continue_action(interaction, self.action, self.entered)


class CustomerSelect(discord.ui.Select):
    def __init__(self, action, names, page, debts, memberships, *, row=0,
                 placeholder="Select a character name"):
        self.action = action
        start = page * 25
        options = [discord.SelectOption(
            label=((f"£{debts.get(normalize_name(name), 0):,} OWED — " if debts.get(normalize_name(name)) else "")
                   + f"{memberships[normalize_name(name)]['emoji']} {name}")[:100],
            value=name,
            description=("Wasted Journey fee outstanding" if debts.get(normalize_name(name))
                         else f"{memberships[normalize_name(name)]['name']} member"),
            emoji=("⚠️" if debts.get(normalize_name(name)) else "👤"),
        ) for name in names[start:start + 25]]
        super().__init__(placeholder=placeholder, options=options, row=row)

    async def callback(self, interaction):
        if await require_staff(interaction):
            await continue_action(interaction, self.action, self.values[0])


class CustomerPickerView(discord.ui.View):
    def __init__(self, action, page=0):
        super().__init__(timeout=180)
        self.action = action
        if action == "leaderboard_exclude":
            self.names = db.leaderboard_customer_names(excluded=False)
        elif action == "leaderboard_restore":
            self.names = db.leaderboard_customer_names(excluded=True)
        else:
            self.names = sorted(db.customer_names(), key=normalize_name)
        self.debts = orders.outstanding_debt_map()
        self.memberships = db.vip_membership_map()
        self.page = max(0, min(page, max(0, (len(self.names) - 1) // 25)))
        row = 0
        if action == "sale":
            recent = db.recent_customer_names(10)
            if recent:
                self.add_item(CustomerSelect(
                    action, recent, 0, self.debts, self.memberships, row=0,
                    placeholder="⚡ Recent customers — fastest",
                ))
                row = 1
        if self.names:
            self.add_item(CustomerSelect(
                action, self.names, self.page, self.debts, self.memberships, row=row,
                placeholder="All customers — alphabetical",
            ))

    @discord.ui.button(label="Previous Names", emoji="⬅️", style=discord.ButtonStyle.secondary, row=2)
    async def previous(self, interaction, button):
        if await require_staff(interaction):
            await interaction.response.edit_message(
                content="Choose a customer or type their name:",
                view=CustomerPickerView(self.action, self.page - 1),
            )

    @discord.ui.button(label="Next Names", emoji="➡️", style=discord.ButtonStyle.secondary, row=2)
    async def next(self, interaction, button):
        if await require_staff(interaction):
            await interaction.response.edit_message(
                content="Choose a customer or type their name:",
                view=CustomerPickerView(self.action, self.page + 1),
            )

    @discord.ui.button(label="Type / Suggest Name", emoji="✏️", style=discord.ButtonStyle.primary, row=2)
    async def type_name(self, interaction, button):
        if await require_staff(interaction):
            await interaction.response.send_modal(NameModal(self.action))


async def show_customer_picker(interaction, action):
    # A permanent-panel click must be acknowledged before database-backed
    # dropdowns are built, otherwise Discord shows "didn't respond in time".
    deferred = (not interaction.response.is_done()
                and not (interaction.message and interaction.message.flags.ephemeral))
    if deferred:
        # thinking=True forces a separate private response for a component
        # click. Without it, Discord defers an update to the public hub panel.
        await interaction.response.defer(ephemeral=True, thinking=True)
    try:
        view = CustomerPickerView(action)
        count = len(view.names)
        purpose = ({"leaderboard_exclude": "remove from the monthly leaderboard",
                    "leaderboard_restore": "put back on the monthly leaderboard"}.get(action, "select"))
        message = (
            f"Choose a customer to {purpose} ({count} available), or use **Type / Suggest Name**. "
            + ("Use **Recent customers** at the top for the quickest sale. " if action == "sale" else "") +
            "Use **Previous Names** and **Next Names** to move through every saved customer. "
            "Typed names still correct capitals and suggest close spellings."
        )
        if deferred:
            await interaction.edit_original_response(content=message, embed=None, view=view)
        else:
            await send_ephemeral(interaction, message, view=view)
    except Exception:
        logging.exception("Customer picker failed for action %s", action)
        if deferred:
            await interaction.edit_original_response(
                content="❌ The customer list could not be opened. Please try New Sale again.",
                embed=None, view=None)
        else:
            raise


class DealSelect(discord.ui.Select):
    def __init__(self, customer_name: str, mode: str):
        self.customer_name = customer_name
        self.mode = mode
        options = [
            discord.SelectOption(
                label=d.name,
                value=d.key,
                description=f"{d.item_summary} • £{d.price:,}",
                emoji="🍔",
            )
            for d in DEALS.values()
        ]
        super().__init__(placeholder="Choose the deal", options=options)

    async def callback(self, interaction: discord.Interaction) -> None:
        if not await require_staff(interaction):
            return
        deal_key = self.values[0]
        if self.mode == "birdy":
            post = birdy_post("deal", deal_key=deal_key)
            await interaction.response.edit_message(content=f"```text\n{post}\n```", view=None, embed=None)
            return
        deal = DEALS[deal_key]
        await interaction.response.edit_message(
            content=(f"Customer: **{discord.utils.escape_markdown(self.customer_name)}**\n"
                     f"Deal: **{deal.name}**\nChoose how many were sold:"),
            view=QuantityView(self.customer_name, deal_key), embed=None)


async def record_express_sale(interaction: discord.Interaction, customer_name: str,
                              deal_key: str, quantity: int = 1) -> None:
    """Record one staff action, show its receipt for ten seconds, and never double-submit."""
    await interaction.response.defer(ephemeral=True)
    await interaction.edit_original_response(content="⏳ Recording sale…", embed=None, view=None)
    try:
        async with db_lock:
            result = db.record_sale_quantity(
                customer_name, deal_key, quantity,
                str(interaction.user.id), str(interaction.user))
        receipt = sale_embed(result)
    except ValueError as exc:
        await interaction.edit_original_response(
            content=f"❌ Could not record this sale: {exc}", embed=None, view=None)
        asyncio.create_task(delete_response_later(interaction, 10))
        return
    except Exception:
        logging.exception("Express sale failed for %s ×%s", deal_key, quantity)
        await interaction.edit_original_response(
            content="❌ The sale could not be completed. Check the customer before trying again.",
            embed=None, view=None)
        return
    await interaction.edit_original_response(content=None, embed=receipt, view=None)
    asyncio.create_task(delete_response_later(interaction, 10))


class ExpressSaleView(discord.ui.View):
    def __init__(self, customer_name: str):
        super().__init__(timeout=180)
        self.customer_name = customer_name
        for index, deal in enumerate(DEALS.values()):
            button = discord.ui.Button(
                label=deal.name.removeprefix("Casey’s "), emoji="🍔",
                style=discord.ButtonStyle.success, row=0 if index < 3 else 1)

            async def callback(interaction, selected=deal.key):
                if await require_staff(interaction):
                    await record_express_sale(interaction, self.customer_name, selected, 1)

            button.callback = callback
            self.add_item(button)
        multiple = discord.ui.Button(label="Multiple Items", emoji="🧾",
                                     style=discord.ButtonStyle.primary, row=2)
        back = discord.ui.Button(label="Back to Customers", emoji="⬅️",
                                 style=discord.ButtonStyle.secondary, row=2)

        async def multiple_callback(interaction):
            if await require_staff(interaction):
                await interaction.response.edit_message(
                    content=(f"Customer: **{discord.utils.escape_markdown(self.customer_name)}**\n"
                             "Choose the meal you sold more than once:"),
                    embed=None, view=DealView(self.customer_name, "bulk_sale"))

        async def back_callback(interaction):
            if await require_staff(interaction):
                await interaction.response.edit_message(
                    content="Choose a customer or type their name:",
                    embed=None, view=CustomerPickerView("sale"))

        multiple.callback = multiple_callback
        back.callback = back_callback
        self.add_item(multiple)
        self.add_item(back)


class QuantitySelect(discord.ui.Select):
    def __init__(self, customer_name: str, deal_key: str):
        self.customer_name = customer_name
        self.deal_key = deal_key
        deal = DEALS[deal_key]
        options = [discord.SelectOption(
            label=f"×{amount}", value=str(amount),
            description=f"{amount} {deal.name} — {money(deal.price * amount)} total",
            emoji="🧾",
        ) for amount in range(1, 11)]
        super().__init__(placeholder="Choose amount: ×1 to ×10", options=options)

    async def callback(self, interaction: discord.Interaction) -> None:
        if not await require_staff(interaction):
            return
        quantity = int(self.values[0])
        await record_express_sale(interaction, self.customer_name, self.deal_key, quantity)


class QuantityView(discord.ui.View):
    def __init__(self, customer_name: str, deal_key: str):
        super().__init__(timeout=180)
        self.add_item(QuantitySelect(customer_name, deal_key))
        back = discord.ui.Button(label="Back to Meals", emoji="⬅️",
                                 style=discord.ButtonStyle.secondary, row=1)

        async def callback(interaction):
            if await require_staff(interaction):
                await interaction.response.edit_message(
                    content=(f"Customer: **{discord.utils.escape_markdown(customer_name)}**\n"
                             "Choose the meal you sold more than once:"),
                    embed=None, view=DealView(customer_name, "bulk_sale"))

        back.callback = callback
        self.add_item(back)


class DealView(discord.ui.View):
    def __init__(self, customer_name: str = "", mode: str = "sale"):
        super().__init__(timeout=180)
        self.add_item(DealSelect(customer_name, mode))
        if mode == "bulk_sale":
            back = discord.ui.Button(label="Back to Express Sale", emoji="⬅️",
                                     style=discord.ButtonStyle.secondary, row=1)

            async def callback(interaction):
                if await require_staff(interaction):
                    await interaction.response.edit_message(
                        content=(f"Customer: **{discord.utils.escape_markdown(customer_name)}**\n"
                                 "Tap a meal to record **×1 immediately**, or choose **Multiple Items**."),
                        embed=None, view=ExpressSaleView(customer_name))

            back.callback = callback
            self.add_item(back)


class RewardSelect(discord.ui.Select):
    def __init__(self, rewards: list[dict]):
        options = [
            discord.SelectOption(
                label=r["reward_code"],
                value=r["reward_code"],
                description=r["description"][:100],
                emoji="🎁",
            )
            for r in rewards[:25]
        ]
        super().__init__(placeholder="Choose the reward being given", options=options)

    async def callback(self, interaction: discord.Interaction) -> None:
        if not await require_staff(interaction):
            return
        async with db_lock:
            try:
                reward = db.claim_reward(self.values[0], str(interaction.user.id), str(interaction.user))
            except ValueError as exc:
                await interaction.response.send_message(f"❌ {exc}", ephemeral=True)
                return
        await interaction.response.edit_message(
            content=(
                f"✅ **Reward marked as claimed**\n"
                f"Customer: **{reward['customer_name']}**\n"
                f"Reward: **{reward['description']}**\n"
                f"Code: `{reward['reward_code']}`"
            ),
            view=None,
        )


class RewardView(discord.ui.View):
    def __init__(self, rewards: list[dict]):
        super().__init__(timeout=180)
        self.add_item(RewardSelect(rewards))


class BirdySelect(discord.ui.Select):
    def __init__(self):
        options = [
            discord.SelectOption(label="We’re Open", value="open", emoji="🍔"),
            discord.SelectOption(label="Promote a Deal", value="deal", emoji="🔥"),
            discord.SelectOption(label="Loyalty Points", value="loyalty", emoji="🏁"),
            discord.SelectOption(label="Delivery Service", value="delivery", emoji="🚗"),
            discord.SelectOption(label="Event Catering", value="catering", emoji="🎉"),
            discord.SelectOption(label="Hiring", value="hiring", emoji="📋"),
        ]
        super().__init__(placeholder="Choose the Birdy post", options=options)

    async def callback(self, interaction: discord.Interaction) -> None:
        if not await require_staff(interaction):
            return
        kind = self.values[0]
        if kind == "deal":
            await interaction.response.edit_message(
                content="Choose the deal to advertise:", view=DealView(mode="birdy"), embed=None
            )
            return
        try:
            post = birdy_post(kind)
        except ValueError as exc:
            await interaction.response.edit_message(content=f"ℹ️ {exc}", view=None, embed=None)
            return
        await interaction.response.edit_message(content=f"```text\n{post}\n```", view=None, embed=None)


class BirdyView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=180)
        self.add_item(BirdySelect())


class VIPLevelSelect(discord.ui.Select):
    def __init__(self, customer_name):
        self.customer_name = customer_name
        options = [discord.SelectOption(
            label="Automatic progression", value="Automatic", emoji="🔄",
            description="Use completed purchases to choose the level",
        )]
        for name, details in VIP_LEVELS.items():
            options.append(discord.SelectOption(
                label=name, value=name, emoji=details["emoji"],
                description=(f"+{details['bonus_points']} loyalty point(s) • "
                             f"£{details['delivery_fee']} delivery")[:100],
            ))
        super().__init__(placeholder="Set membership level", options=options)

    async def callback(self, interaction):
        if not await require_owner(interaction):
            return
        customer = db.set_vip_override(
            self.customer_name, self.values[0], str(interaction.user.id), str(interaction.user))
        await interaction.response.edit_message(
            content=(f"✅ **{discord.utils.escape_markdown(customer['display_name'])}** is now "
                     f"{customer['membership']['emoji']} **{customer['membership']['name']}**. "
                     f"Mode: {'manual owner override' if customer['membership']['manual'] else 'automatic progression'}."),
            view=None,
        )


class VIPLevelView(discord.ui.View):
    def __init__(self, customer_name):
        super().__init__(timeout=180)
        self.add_item(VIPLevelSelect(customer_name))


class OwnerClockOffSelect(discord.ui.Select):
    def __init__(self, active_staff):
        self.staff = {row['staff_id']: row for row in active_staff[:25]}
        options = [discord.SelectOption(label=row['staff_name'][:100], value=row['staff_id'], emoji="🔴",
                                        description="Manually clock this person off")
                   for row in active_staff[:25]]
        super().__init__(placeholder="Choose staff member to clock off", options=options)

    async def callback(self, interaction):
        if not await require_owner(interaction):
            return
        row = shifts.force_clock_out(self.values[0], interaction.user.id, str(interaction.user))
        remaining = len(shifts.active(interaction.guild_id))
        await interaction.response.edit_message(
            content=(f"🔴 **{discord.utils.escape_markdown(row['staff_name'])}** was manually clocked off. "
                     f"{remaining} delivery staff remain clocked in."),
            view=None,
        )


class OwnerClockOffView(discord.ui.View):
    def __init__(self, active_staff):
        super().__init__(timeout=180)
        self.add_item(OwnerClockOffSelect(active_staff))


class DiscountCodeModal(discord.ui.Modal, title="Create Delivery Discount Code"):
    code = discord.ui.TextInput(label="Code", placeholder="Example: DINER10", min_length=3, max_length=20)
    discount_type = discord.ui.TextInput(label="Type", placeholder="percent or fixed", min_length=5, max_length=7)
    amount = discord.ui.TextInput(label="Amount", placeholder="10 = 10% or £10", min_length=1, max_length=6)
    max_uses = discord.ui.TextInput(label="Maximum uses", placeholder="Leave blank for unlimited", required=False, max_length=5)
    expires_on = discord.ui.TextInput(label="Expiry date", placeholder="YYYY-MM-DD or leave blank", required=False, max_length=10)

    async def on_submit(self, interaction):
        if not await require_owner(interaction):
            return
        try:
            row = orders.create_discount_code(
                self.code.value, self.discount_type.value, self.amount.value, self.max_uses.value,
                self.expires_on.value, interaction.user.id, str(interaction.user))
        except (ValueError, TypeError) as exc:
            await interaction.response.send_message(f"❌ {exc}", ephemeral=True)
            return
        value = (f"{row['amount']}% off" if row['discount_type'] == 'percent'
                 else f"£{row['amount']:,} off")
        limit = f"{row['max_uses']} uses" if row['max_uses'] else "unlimited uses"
        expiry = row['expires_on'] or "no expiry"
        await interaction.response.send_message(
            f"✅ Discount code **{row['code']}** created: **{value}**, {limit}, {expiry}.",
            ephemeral=True)


class DiscountCodeSelect(discord.ui.Select):
    def __init__(self, rows):
        options = []
        for row in rows[:25]:
            value = (f"{row['amount']}%" if row['discount_type'] == 'percent'
                     else f"£{row['amount']:,}")
            options.append(discord.SelectOption(
                label=row['code'], value=row['code'], emoji="🏷️",
                description=f"{value} off • {row['uses']}/{row['max_uses'] or '∞'} used"[:100]))
        super().__init__(placeholder="Disable an active discount code", options=options)

    async def callback(self, interaction):
        if not await require_owner(interaction):
            return
        row = orders.disable_discount_code(self.values[0], interaction.user.id, str(interaction.user))
        await interaction.response.edit_message(
            content=f"✅ Discount code **{row['code']}** has been disabled.", view=None)


class DiscountCodesView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=180)
        active = orders.discount_codes(active_only=True)
        if active:
            self.add_item(DiscountCodeSelect(active))

    @discord.ui.button(label="Create Code", emoji="➕", style=discord.ButtonStyle.success, row=1)
    async def create_code(self, interaction, button):
        if await require_owner(interaction):
            await interaction.response.send_modal(DiscountCodeModal())


class BirthdayRewardModal(discord.ui.Modal, title="Configure Birthday Reward"):
    reward_type = discord.ui.TextInput(
        label="Type", placeholder="percent, fixed or off", min_length=3, max_length=7)
    amount = discord.ui.TextInput(
        label="Amount", placeholder="20 = 20% or £20 (use 150 for free Quick Fix)",
        required=False, max_length=6)

    async def on_submit(self, interaction):
        if not await require_owner(interaction):
            return
        try:
            row = orders.configure_birthday_reward(
                self.reward_type.value, self.amount.value, interaction.user.id, str(interaction.user))
        except (ValueError, TypeError) as exc:
            await interaction.response.send_message(f"❌ {exc}", ephemeral=True)
            return
        if not row['active']:
            message = "✅ Birthday rewards have been switched off. Saved customer birthdays remain protected."
        else:
            reward = (f"{row['amount']}% off one order" if row['reward_type'] == 'percent'
                      else f"£{row['amount']:,} off one order")
            message = f"✅ The annual birthday reward is now **{reward}**."
        await interaction.response.send_message(message, ephemeral=True)


class BirthdayCorrectionModal(discord.ui.Modal, title="Set or Correct Customer Birthday"):
    customer_name = discord.ui.TextInput(
        label="Customer character name", placeholder="Example: Cody Ortega", min_length=2, max_length=60)
    day = discord.ui.TextInput(label="Birthday day", placeholder="Example: 15", min_length=1, max_length=2)
    month = discord.ui.TextInput(label="Birthday month", placeholder="Example: 8", min_length=1, max_length=2)

    async def on_submit(self, interaction):
        if not await require_owner(interaction):
            return
        try:
            result = orders.set_birthday_by_owner(
                self.customer_name.value, self.month.value, self.day.value,
                interaction.user.id, str(interaction.user))
        except (ValueError, TypeError) as exc:
            await interaction.response.send_message(f"❌ {exc}", ephemeral=True)
            return
        await interaction.response.send_message(
            f"✅ Birthday for **{result['customer_name']}** set to **{result['date']}**.", ephemeral=True)


class UndoSaleConfirmView(discord.ui.View):
    def __init__(self, sale_batch):
        super().__init__(timeout=90)
        self.sale_batch = sale_batch

    @discord.ui.button(label="Yes — Undo Sale", emoji="↩️", style=discord.ButtonStyle.danger)
    async def confirm(self, interaction, button):
        if not await require_owner(interaction):
            return
        await interaction.response.defer(ephemeral=True)
        try:
            async with db_lock:
                result = db.undo_counter_sale_batch(
                    self.sale_batch["batch_ref"], self.sale_batch["sale_ids"],
                    str(interaction.user.id), str(interaction.user))
        except ValueError as exc:
            await interaction.edit_original_response(content=f"❌ {exc}", embed=None, view=None)
            asyncio.create_task(delete_response_later(interaction, 10))
            return
        await interaction.edit_original_response(
            content=(f"✅ **COUNTER SALE UNDONE**\n"
                     f"Customer: **{discord.utils.escape_markdown(result['customer']['display_name'])}**\n"
                     f"Reversed: **{self.sale_batch['deal_name']} ×{self.sale_batch['quantity']}**\n"
                     f"Finance, visits, loyalty points and customer ticket totals have been corrected."),
            embed=None, view=None)
        asyncio.create_task(delete_response_later(interaction, 10))

    @discord.ui.button(label="Keep Sale", emoji="✖️", style=discord.ButtonStyle.secondary)
    async def cancel(self, interaction, button):
        if await require_owner(interaction):
            await interaction.response.edit_message(content="No changes made.", embed=None, view=None)
            asyncio.create_task(delete_response_later(interaction, 3))


class RewardSettingsView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=180)
        for reward in services.catalog(enabled_only=False):
            enabled = bool(reward["enabled"])
            button = discord.ui.Button(
                label=("ON · " if enabled else "OFF · ") + reward["name"],
                emoji="✅" if enabled else "⏸️",
                style=discord.ButtonStyle.success if enabled else discord.ButtonStyle.secondary,
            )

            async def callback(interaction, code=reward["code"], turn_on=not enabled):
                if not await require_owner(interaction):
                    return
                services.set_reward_enabled(code, turn_on, interaction.user.id, str(interaction.user))
                await interaction.response.edit_message(
                    content="✨ **WEBSITE REWARD CHOICES**\nUpdated instantly. Tap another reward if needed.",
                    view=RewardSettingsView())

            button.callback = callback
            self.add_item(button)


class DiscordAnnouncementModal(discord.ui.Modal, title="Post Permanent Diner Announcement"):
    headline = discord.ui.TextInput(
        label="Announcement headline", placeholder="Example: Casey’s Diner is open", min_length=2, max_length=100)
    message = discord.ui.TextInput(
        label="Announcement message", placeholder="Write the full announcement here",
        style=discord.TextStyle.paragraph, min_length=2, max_length=1800)

    async def on_submit(self, interaction):
        if not await require_owner(interaction):
            return
        route = alert_channels.get("announcements", interaction.guild_id)
        if not route:
            await interaction.response.send_message(
                "❌ No announcements channel is selected yet. Go into the channel you want, run "
                "`/snrhub_channels`, then press **Owner Announcements**.", ephemeral=True)
            return
        await interaction.response.defer(ephemeral=True)
        try:
            channel = bot.get_channel(int(route["channel_id"])) or await bot.fetch_channel(int(route["channel_id"]))
            if not isinstance(channel, discord.TextChannel) or channel.guild.id != interaction.guild_id:
                raise ValueError("The configured announcements channel is no longer available in this server.")
            embed = branded_embed(
                title=f"📣 {str(self.headline).strip()}",
                description=str(self.message).strip(), colour=discord.Colour.gold(),
                timestamp=discord.utils.utcnow())
            embed.set_footer(text=f"Official Casey’s Diner announcement • Posted by {interaction.user.display_name}")
            posted = await channel.send(embed=embed, allowed_mentions=discord.AllowedMentions.none())
            alert_channels.record_owner_announcement(
                interaction.guild_id, channel.id, posted.id,
                interaction.user.id, str(interaction.user), str(self.headline))
            await interaction.edit_original_response(
                content=(f"✅ Permanent announcement posted in {channel.mention}.\n"
                         "It has **no automatic deletion timer** and will remain unless somebody manually deletes it."),
                embed=None, view=None)
        except (discord.HTTPException, ValueError) as exc:
            await interaction.edit_original_response(
                content=f"❌ The announcement could not be posted: {exc}", embed=None, view=None)


def crew_admin_embed():
    settings = orders.crew.settings()
    stats = orders.crew.counts()
    embed = branded_embed(title="Casey’s Crew", colour=discord.Colour.gold())
    embed.description = ("**Active**" if settings["active"] else "**Paused** · Existing credits can still be used.")
    embed.add_field(name="Diner credit per person", value=money(settings["reward"]))
    embed.add_field(name="Minimum paid food total", value=money(settings["minimum"]))
    embed.add_field(name="Eligible orders", value=", ".join(CREW_MODES[key] for key in settings["modes"].split(",")),
                    inline=False)
    embed.add_field(name="Referral results", value=(
        f'{stats["joined"]} joined · {stats["paid"]} made a first purchase · {stats["credited"]} earned credit'
    ), inline=False)
    return embed


class CrewSettingsModal(discord.ui.Modal, title="Edit Casey’s Crew"):
    def __init__(self):
        super().__init__()
        settings = orders.crew.settings()
        self.reward = discord.ui.TextInput(label="Credit for each person (£)", default=str(settings["reward"]), max_length=6)
        self.minimum = discord.ui.TextInput(label="Minimum paid food total (£)", default=str(settings["minimum"]), max_length=6)
        self.modes = discord.ui.TextInput(label="Eligible modes (pickup, delivery, group)", default=settings["modes"], max_length=35)
        for field in (self.reward, self.minimum, self.modes):
            self.add_item(field)

    async def on_submit(self, interaction):
        if not await require_owner(interaction):
            return
        try:
            orders.crew.configure(self.reward.value, self.minimum.value, self.modes.value,
                                  str(interaction.user.id), str(interaction.user))
        except ValueError as error:
            await send_ephemeral(interaction, str(error))
            return
        await send_ephemeral(interaction, "Crew settings saved.", embed=crew_admin_embed(), view=CrewAdminView())


class CrewAdminView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=180)
        active = bool(orders.crew.settings()["active"])
        toggle = discord.ui.Button(label="Pause Casey’s Crew" if active else "Resume Casey’s Crew",
                                   style=discord.ButtonStyle.danger if active else discord.ButtonStyle.success)

        async def change_activity(interaction):
            if not await require_owner(interaction):
                return
            orders.crew.set_active(not active, str(interaction.user.id), str(interaction.user))
            await interaction.response.edit_message(embed=crew_admin_embed(), view=CrewAdminView())

        toggle.callback = change_activity
        self.add_item(toggle)

    @discord.ui.button(label="Edit Credit & Eligibility", style=discord.ButtonStyle.primary)
    async def edit(self, interaction, button):
        if await require_owner(interaction):
            await interaction.response.send_modal(CrewSettingsModal())


def diner_pass_admin_embed():
    with db.connect() as conn:
        tiers = diner_pass.reward_tiers(conn)
        cost = diner_pass.point_cost(conn)
    embed = branded_embed(title="Diner Pass settings", colour=discord.Colour.gold())
    embed.description = f"**{cost} points** can be exchanged for **1 stamp**."
    for visit, tier in enumerate(tiers, 1):
        embed.add_field(name=f'Visit {visit} · {tier["item"]}',
                        value="\n".join((tier["title"], tier["contents"], f'Artwork · {tier["artwork"]}')), inline=False)
    return embed


class PassRewardEdit(discord.ui.Modal, title="Edit Diner Pass Reward"):
    def __init__(self, visit, tier):
        super().__init__()
        self.visit = visit
        self.item = discord.ui.TextInput(label="Visit card label", default=tier["item"], max_length=32)
        self.name = discord.ui.TextInput(label="Reward name", default=tier["title"], max_length=70)
        self.contents = discord.ui.TextInput(label="What staff hand out", default=tier["contents"], max_length=240)
        self.artwork = discord.ui.TextInput(label="Artwork (fries, milkshake, burger, dessert)",
                                           default=tier["artwork"], max_length=12)
        for field in (self.item, self.name, self.contents, self.artwork):
            self.add_item(field)

    async def on_submit(self, interaction):
        if not await require_owner(interaction):
            return
        try:
            with db.connect() as conn:
                diner_pass.save_reward(conn, self.visit, self.item.value, self.name.value,
                                       self.contents.value, self.artwork.value)
                orders.audit(conn, "diner_pass_reward_edited", f"visit={self.visit}",
                             str(interaction.user.id), str(interaction.user))
        except ValueError as error:
            await send_ephemeral(interaction, str(error))
            return
        await send_ephemeral(interaction, f"Visit {self.visit} saved.", embed=diner_pass_admin_embed(), view=PassAdminView())


class PassCostEdit(discord.ui.Modal, title="Diner Pass Exchange Rate"):
    points = discord.ui.TextInput(label="Points for one stamp (1–100)", max_length=3)

    async def on_submit(self, interaction):
        if not await require_owner(interaction):
            return
        try:
            amount = int(self.points.value)
            if not 1 <= amount <= 100:
                raise ValueError
        except ValueError:
            await send_ephemeral(interaction, "Enter a whole number from 1 to 100.")
            return
        with db.connect() as conn:
            conn.execute("UPDATE diner_pass_settings SET point_cost=? WHERE id=1", (amount,))
            orders.audit(conn, "diner_pass_rate_edited", f"cost={amount}",
                         str(interaction.user.id), str(interaction.user))
        await send_ephemeral(interaction, "Exchange rate saved.", embed=diner_pass_admin_embed(), view=PassAdminView())


class PassAdminView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=180)
        picker = discord.ui.Select(
            placeholder="Choose Visit 1, 2, 3 or 4", row=1,
            options=[discord.SelectOption(label=f"Visit {visit}", value=str(visit)) for visit in range(1, 5)],
        )

        async def edit(interaction):
            if not await require_owner(interaction):
                return
            visit = int(picker.values[0])
            with db.connect() as conn:
                tier = diner_pass.reward_tiers(conn)[visit - 1]
            await interaction.response.send_modal(PassRewardEdit(visit, tier))

        picker.callback = edit
        self.add_item(picker)

    @discord.ui.button(label="Edit Points Exchange", style=discord.ButtonStyle.secondary, row=0)
    async def exchange(self, interaction, button):
        if await require_owner(interaction):
            await interaction.response.send_modal(PassCostEdit())


class OwnerAdminView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=180)


    @discord.ui.button(label="Manage VIP Level", emoji="👑", style=discord.ButtonStyle.primary)
    async def manage_vip(self, interaction, button):
        if await require_owner(interaction):
            await show_customer_picker(interaction, "vip")

    @discord.ui.button(label="Clock Staff Off", emoji="🔴", style=discord.ButtonStyle.danger)
    async def clock_staff_off(self, interaction, button):
        if not await require_owner(interaction):
            return
        active = shifts.active(interaction.guild_id)
        if not active:
            await send_ephemeral(interaction, "ℹ️ Nobody is currently clocked in.", delete_after=5)
            return
        await send_ephemeral(
            interaction,
            "Choose the staff member you want to manually clock off:",
            view=OwnerClockOffView(active),
        )

    @discord.ui.button(label="Owner Dashboard", emoji="📊", style=discord.ButtonStyle.secondary)
    async def owner_dashboard(self, interaction, button):
        if not await require_owner(interaction):
            return
        counts = db.vip_counts()
        active = shifts.active(interaction.guild_id)
        fees = orders.outstanding_fees(interaction.guild_id)
        stats = db.report(today=True)
        monthly = db.monthly_leaderboard(limit=1)
        active_codes = orders.discount_codes(active_only=True)
        announcement = orders.customer_announcement()
        embed = branded_embed(title="👑 CASEY’S DINER OWNER DASHBOARD", colour=discord.Colour.gold())
        embed.description = "Private business overview and administration."
        embed.add_field(name="Today", value=f"{stats['sales']} sales • {money(stats['revenue'])} revenue • {money(stats['gross_profit'])} profit", inline=False)
        embed.add_field(name="Memberships", value="\n".join(f"{VIP_LEVELS[name]['emoji']} {name}: **{total}**" for name, total in counts.items()), inline=True)
        embed.add_field(name="Delivery Staff", value=f"**{len(active)} clocked in**", inline=True)
        embed.add_field(name="Fees Owed", value=f"**{len(fees)} • {money(sum(row['amount'] for row in fees))}**", inline=True)
        embed.add_field(name="Discount Codes", value=f"**{len(active_codes)} active**", inline=True)
        leader = monthly["leader"]
        embed.add_field(
            name="🏆 Monthly Customer Chase",
            value=(f"**#{leader['rank']} {discord.utils.escape_markdown(leader['display_name'])}** — "
                   f"{money(leader['spend'])}" if leader else "No qualifying purchases yet"),
            inline=False,
        )
        banner_text = (f"ON — {announcement['style'].title()}: {announcement['message']}"
                       if announcement['active'] else "OFF")
        embed.add_field(name="Customer Banner", value=f"**{discord.utils.escape_markdown(banner_text[:250])}**", inline=False)
        await send_ephemeral(interaction, embed=embed)

    @discord.ui.button(label="Discount Codes", emoji="🏷️", style=discord.ButtonStyle.success)
    async def discount_codes(self, interaction, button):
        if not await require_owner(interaction):
            return
        active = orders.discount_codes(active_only=True)
        lines = []
        for row in active[:20]:
            value = (f"{row['amount']}%" if row['discount_type'] == 'percent'
                     else f"£{row['amount']:,}")
            lines.append(f"• **{row['code']}** — {value} off • {row['uses']}/{row['max_uses'] or '∞'} used")
        await send_ephemeral(
            interaction,
            "🏷️ **Delivery Discount Codes**\n" + ("\n".join(lines) if lines else "No active codes yet."),
            view=DiscountCodesView())

    @discord.ui.button(label="Daily Closing Report", emoji="🔒", style=discord.ButtonStyle.primary, row=1)
    async def daily_closing(self, interaction, button):
        if not await require_owner(interaction):
            return
        await send_ephemeral(
            interaction,
            embed=closing_report_embed(db.report(today=True), orders.daily_summary(interaction.guild_id)),
        )

    @discord.ui.button(label="Birthday Reward", emoji="🎂", style=discord.ButtonStyle.success, row=1)
    async def birthday_reward(self, interaction, button):
        if not await require_owner(interaction):
            return
        config = orders.birthday_config()
        current = ("OFF" if not config['active'] else
                   f"{config['amount']}% off" if config['reward_type'] == 'percent'
                   else f"£{config['amount']:,} off")
        await interaction.response.send_message(
            f"🎂 Current annual birthday reward: **{current}**\n"
            "Choose `percent`, `fixed`, or `off`. A fixed £150 reward works like a free Quick Fix.",
            ephemeral=True,
            view=BirthdayRewardConfigView(),
        )

    @discord.ui.button(label="Website Service Mode", emoji="🚦", style=discord.ButtonStyle.primary, row=1)
    async def service_mode(self, interaction, button):
        if not await require_owner(interaction):
            return
        current = orders.service_mode()
        await send_ephemeral(
            interaction,
            f"🚦 Current website mode: **{current['label']}**\nChoose the mode customers should see now:",
            view=ServiceModeView(),
        )

    @discord.ui.button(label="Undo Last Counter Sale", emoji="↩️",
                       style=discord.ButtonStyle.danger, row=2)
    async def undo_sale(self, interaction, button):
        if not await require_owner(interaction):
            return
        latest = db.latest_counter_sale_batch()
        if not latest:
            await send_ephemeral(interaction, "ℹ️ There is no counter sale available to undo.", delete_after=5)
            return
        transaction = (latest["transaction_ids"][0] if latest["quantity"] == 1 else
                       f"{latest['transaction_ids'][0]} to {latest['transaction_ids'][-1]}")
        await send_ephemeral(
            interaction,
            f"⚠️ **UNDO THIS COUNTER SALE?**\n"
            f"Customer: **{discord.utils.escape_markdown(latest['customer_name'])}**\n"
            f"Sale: **{discord.utils.escape_markdown(latest['deal_name'])} ×{latest['quantity']}**\n"
            f"Value: **{money(latest['revenue'])}**\nTransaction: `{transaction}`\n\n"
            "This reverses finance, visits and loyalty points.",
            view=UndoSaleConfirmView(latest),
        )

    @discord.ui.button(label="Offers & Alerts", emoji="📣",
                       style=discord.ButtonStyle.primary, row=2)
    async def customer_banner(self, interaction, button):
        if not await require_owner(interaction):
            return
        current = orders.customer_announcement()
        status = (f"ON — **{current['style'].title()}**\n{discord.utils.escape_markdown(current['message'])}"
                  if current['active'] else "OFF — customers currently see no announcement")
        await send_ephemeral(
            interaction,
            f"📣 **Customer Offers & Alerts**\nCurrent banner: {status}\n\n"
            "Post an offer or service message here. Use Discount Codes in this same Owner screen when the offer needs a code, expiry or usage limit. Turning the banner off removes it from customer pages within about five seconds.",
            view=CustomerAnnouncementView(),
        )

    @discord.ui.button(label="Reward Choices", emoji="✨", style=discord.ButtonStyle.success, row=2)
    async def reward_choices(self, interaction, button):
        if not await require_owner(interaction):
            return
        await send_ephemeral(interaction, "✨ **WEBSITE REWARD CHOICES**\nTap a reward to turn it on or off.",
                             view=RewardSettingsView())

    @discord.ui.button(label="Audit Trail", emoji="🧾", style=discord.ButtonStyle.secondary, row=3)
    async def audit_trail(self, interaction, button):
        if not await require_owner(interaction):
            return
        rows = services.recent_audit(15)
        lines = [f"• **{row['action'].replace('_', ' ').title()}** — {discord.utils.escape_markdown(row['details'])[:140]}"
                 for row in rows]
        await send_ephemeral(interaction, "🧾 **LATEST CONTROL HISTORY**\n" + ("\n".join(lines) if lines else "No recorded changes."))

    @discord.ui.button(label="Channel Setup", emoji="📂", style=discord.ButtonStyle.primary, row=3)
    async def channel_setup(self, interaction, button):
        if not await require_owner(interaction):
            return
        await send_ephemeral(interaction, channel_setup_text(interaction.guild_id), view=ChannelSetupView())

    @discord.ui.button(label="Manage Leaderboard", emoji="🏆", style=discord.ButtonStyle.primary, row=3)
    async def manage_leaderboard(self, interaction, button):
        if await require_owner(interaction):
            await send_ephemeral(
                interaction, embed=customer_leaderboard_embed(), view=LeaderboardManagementView())

    @discord.ui.button(label="Manage Daily Bonus", emoji="🎁", style=discord.ButtonStyle.primary, row=4)
    async def daily_bonus_admin(self, interaction, button):
        if await require_owner(interaction):
            await send_ephemeral(interaction, embed=daily_bonus_schedule_embed(), view=DailyBonusView(True))

    @discord.ui.button(label="Manage Casey’s Crew", style=discord.ButtonStyle.primary, row=4)
    async def crew_admin(self, interaction, button):
        if await require_owner(interaction):
            await send_ephemeral(interaction, embed=crew_admin_embed(), view=CrewAdminView())

    @discord.ui.button(label="Manage Diner Pass", style=discord.ButtonStyle.primary, row=4)
    async def pass_admin(self, interaction, button):
        if await require_owner(interaction):
            await send_ephemeral(interaction, embed=diner_pass_admin_embed(), view=PassAdminView())

    @discord.ui.button(label="Post Announcement", emoji="📣", style=discord.ButtonStyle.success, row=4)
    async def post_announcement(self, interaction, button):
        if await require_owner(interaction):
            await interaction.response.send_modal(DiscordAnnouncementModal())

    @discord.ui.button(label="City Perks", style=discord.ButtonStyle.primary, row=4)
    async def city_perks(self, interaction, button):
        await open_city_perks(interaction)

    @discord.ui.button(label="Update Bot Branding", emoji="🖼️", style=discord.ButtonStyle.secondary)
    async def set_bot_logo(self, interaction, button):
        if not await require_owner(interaction):
            return
        await interaction.response.edit_message(content="🖼️ Updating the Casey’s Diner profile…", embed=None, view=None)
        try:
            await sync_diner_profile(force=True)
            await interaction.edit_original_response(
                content="✅ The Discord bot name and profile images now use the Casey’s Diner branding.")
        except (discord.HTTPException, OSError):
            logging.exception("Discord profile update failed")
            await interaction.edit_original_response(
                content="❌ Discord did not finish the profile update. Try again later.")
        asyncio.create_task(delete_response_later(interaction, 5))


class BirthdayRewardConfigView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=180)

    @discord.ui.button(label="Change Birthday Reward", emoji="⚙️", style=discord.ButtonStyle.primary)
    async def change(self, interaction, button):
        if await require_owner(interaction):
            await interaction.response.send_modal(BirthdayRewardModal())

    @discord.ui.button(label="Correct Customer Birthday", emoji="✏️", style=discord.ButtonStyle.secondary)
    async def correct(self, interaction, button):
        if await require_owner(interaction):
            await interaction.response.send_modal(BirthdayCorrectionModal())


class ServiceModeView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=180)
        modes = (
            ("Open", "open", "🟢", discord.ButtonStyle.success),
            ("Busy", "busy", "🟠", discord.ButtonStyle.primary),
            ("Pickup Only", "pickup_only", "🛍️", discord.ButtonStyle.secondary),
            ("Pause Deliveries", "delivery_paused", "⏸️", discord.ButtonStyle.secondary),
            ("Closed", "closed", "🔴", discord.ButtonStyle.danger),
        )
        for label, mode, emoji, style in modes:
            button = discord.ui.Button(label=label, emoji=emoji, style=style)

            async def callback(interaction, chosen=mode):
                if not await require_owner(interaction):
                    return
                result = orders.set_service_mode(
                    chosen, interaction.user.id, str(interaction.user))
                await interaction.response.edit_message(
                    content=f"✅ Website service mode changed to **{result['label']}**.", view=None)
                asyncio.create_task(delete_response_later(interaction, 5))

            button.callback = callback
            self.add_item(button)


class CustomerAnnouncementModal(discord.ui.Modal):
    message = discord.ui.TextInput(
        label="Message customers will see",
        placeholder="Example: Very busy — deliveries may take 15 minutes.",
        style=discord.TextStyle.paragraph,
        min_length=3,
        max_length=300,
    )

    def __init__(self, banner_style, title):
        super().__init__(title=title)
        self.banner_style = banner_style

    async def on_submit(self, interaction):
        if not await require_owner(interaction):
            return
        try:
            result = orders.set_customer_announcement(
                str(self.message), self.banner_style, interaction.user.id, str(interaction.user))
        except ValueError as exc:
            await interaction.response.send_message(f"❌ {exc}", ephemeral=True)
            return
        await interaction.response.edit_message(
            content=(f"✅ Customer banner is live as **{result['style'].title()}**:\n"
                     f"{discord.utils.escape_markdown(result['message'])}"),
            view=None,
        )
        asyncio.create_task(delete_response_later(interaction, 6))


class CustomerAnnouncementView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=180)
        options = (
            ("Post Update", "info", "ℹ️", discord.ButtonStyle.primary),
            ("Post Promotion", "promo", "🎉", discord.ButtonStyle.success),
            ("Post Urgent Notice", "urgent", "🚨", discord.ButtonStyle.danger),
        )
        for label, banner_style, emoji, style in options:
            button = discord.ui.Button(label=label, emoji=emoji, style=style)

            async def callback(interaction, chosen=banner_style, heading=label):
                if await require_owner(interaction):
                    await interaction.response.send_modal(
                        CustomerAnnouncementModal(chosen, heading))

            button.callback = callback
            self.add_item(button)

    @discord.ui.button(label="Turn Banner Off", emoji="✖️", style=discord.ButtonStyle.secondary)
    async def turn_off(self, interaction, button):
        if not await require_owner(interaction):
            return
        orders.clear_customer_announcement(interaction.user.id, str(interaction.user))
        await interaction.response.edit_message(
            content="✅ Customer website announcement turned off.", view=None)
        asyncio.create_task(delete_response_later(interaction, 5))


def custom_reward_embed(row):
    colour = discord.Colour.gold() if row["status"] == "pending" else discord.Colour.green() if row["status"] == "approved" else discord.Colour.red()
    embed = branded_embed(title=f"✨ REWARD REQUEST #{row['id']}", colour=colour)
    embed.add_field(name="Customer", value=f"**{discord.utils.escape_markdown(row['customer_name'])}**", inline=True)
    embed.add_field(name="Reward", value=f"**{discord.utils.escape_markdown(row['reward_name'])}**", inline=True)
    embed.add_field(name="Points Cost", value=f"**{int(row['points_cost'])}**", inline=True)
    embed.add_field(name="Status", value=f"**{row['status'].upper()}**", inline=False)
    if row.get("remaining_points") is not None:
        embed.add_field(
            name="Points Balance",
            value=(f"**{int(row['points_used'])} points used** • "
                   f"**{int(row['remaining_points'])} remaining**"),
            inline=False,
        )
    if row.get("voucher_id"):
        voucher = next((item for item in services.vouchers(row["customer_key"]) if item["id"] == row["voucher_id"]), None)
        if voucher:
            embed.add_field(name="Customer Voucher", value=f"`{voucher['voucher_code']}`", inline=False)
    embed.set_footer(text="Points are deducted only when staff approve the reward")
    return embed


class CustomRewardRequestView(discord.ui.View):
    def __init__(self, request_id):
        super().__init__(timeout=None)
        self.request_id = int(request_id)
        for label, emoji, style, decision in (
            ("Approve & Issue", "✅", discord.ButtonStyle.success, "approved"),
            ("Decline", "✖️", discord.ButtonStyle.danger, "declined"),
        ):
            button = discord.ui.Button(label=label, emoji=emoji, style=style,
                                       custom_id=f"caseys:custom_reward:{self.request_id}:{decision}")

            async def callback(interaction, chosen=decision):
                if not await require_staff(interaction):
                    return
                try:
                    row = services.resolve_reward(self.request_id, chosen, interaction.user.id, str(interaction.user))
                except ValueError as exc:
                    await interaction.response.send_message(f"❌ {exc}", ephemeral=True)
                    return
                await interaction.response.edit_message(embed=custom_reward_embed(row), view=None)

            button.callback = callback
            self.add_item(button)


def live_action_embed(row):
    colour = discord.Colour.orange() if row["status"] == "pending" else discord.Colour.green() if row["status"] == "resolved" else discord.Colour.red()
    embed = branded_embed(title=f"🔔 LIVE ACTION #{row['id']}", colour=colour)
    embed.add_field(name="Customer", value=f"**{discord.utils.escape_markdown(row['customer_name'])}**", inline=True)
    embed.add_field(name="Request", value=f"**{ACTION_LABELS.get(row['action_type'], row['action_type'])}**", inline=True)
    if row.get("order_id"):
        embed.add_field(name="Order", value=f"**#{int(row['order_id'])}**", inline=True)
    if row.get("details"):
        embed.add_field(name="Customer Message", value=discord.utils.escape_markdown(row["details"]), inline=False)
    embed.add_field(name="Status", value=f"**{row['status'].upper()}**", inline=True)
    if row.get("staff_response"):
        embed.add_field(name="Staff Reply", value=discord.utils.escape_markdown(row["staff_response"]), inline=False)
    embed.set_footer(text="Sent from the customer’s logged-in website account")
    return embed


class LiveActionReplyModal(discord.ui.Modal, title="Reply to Customer"):
    response_text = discord.ui.TextInput(label="Message shown on their account", min_length=2, max_length=250,
                                         placeholder="Example: We are coming to the counter now.")

    def __init__(self, action_id):
        super().__init__()
        self.action_id = int(action_id)

    async def on_submit(self, interaction):
        if not await require_staff(interaction):
            return
        row = services.action(self.action_id)
        try:
            if row and row["action_type"] == "cancel_order" and row.get("order_id"):
                order = orders.get(row["order_id"])
                if order and order["status"] == "pending":
                    orders.resolve(row["order_id"], "cancelled", interaction.user.id, str(interaction.user), allow_override=True)
            row = services.resolve_action(self.action_id, "resolved", interaction.user.id,
                                          str(interaction.user), str(self.response_text))
        except ValueError as exc:
            await interaction.response.send_message(f"❌ {exc}", ephemeral=True)
            return
        await interaction.response.edit_message(embed=live_action_embed(row), view=None)


class LiveActionRequestView(discord.ui.View):
    def __init__(self, action_id):
        super().__init__(timeout=None)
        self.action_id = int(action_id)
        reply = discord.ui.Button(label="Reply & Resolve", emoji="💬", style=discord.ButtonStyle.success,
                                  custom_id=f"caseys:live_action:{self.action_id}:reply")
        decline = discord.ui.Button(label="Decline", emoji="✖️", style=discord.ButtonStyle.danger,
                                    custom_id=f"caseys:live_action:{self.action_id}:decline")

        async def reply_callback(interaction):
            if await require_staff(interaction):
                await interaction.response.send_modal(LiveActionReplyModal(self.action_id))

        async def decline_callback(interaction):
            if not await require_staff(interaction):
                return
            try:
                row = services.resolve_action(self.action_id, "declined", interaction.user.id,
                                              str(interaction.user), "diner staff could not approve this request.")
            except ValueError as exc:
                await interaction.response.send_message(f"❌ {exc}", ephemeral=True)
                return
            await interaction.response.edit_message(embed=live_action_embed(row), view=None)

        reply.callback = reply_callback
        decline.callback = decline_callback
        self.add_item(reply)
        self.add_item(decline)


class RedeemVoucherModal(discord.ui.Modal, title="Redeem Customer Voucher"):
    voucher_code = discord.ui.TextInput(label="Voucher code", placeholder="Enter the voucher code", min_length=8, max_length=20)

    async def on_submit(self, interaction):
        if not await require_staff(interaction):
            return
        try:
            row = services.redeem_voucher(str(self.voucher_code), interaction.user.id, str(interaction.user))
        except ValueError as exc:
            await interaction.response.send_message(f"❌ {exc}", ephemeral=True)
            return
        await interaction.response.send_message(
            f"✅ **{discord.utils.escape_markdown(row['title'])}** redeemed for "
            f"**{discord.utils.escape_markdown(row['customer_name'])}**. The wallet has updated.", ephemeral=True)


async def show_live_actions(interaction):
    await show_live_queue(interaction)


class CustomerToolsView(discord.ui.View):
    """Four customer routes; waiting requests themselves live in Live Queue."""

    @discord.ui.button(label="Check Customer", emoji="🔎", style=discord.ButtonStyle.primary)
    async def check_customer(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if await require_staff(interaction):
            await show_customer_picker(interaction, "check")

    @discord.ui.button(label="Redeem Reward", emoji="🎁", style=discord.ButtonStyle.success)
    async def redeem(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if await require_staff(interaction):
            await show_customer_picker(interaction, "redeem")

    @discord.ui.button(label="Redeem Voucher", emoji="🎫", style=discord.ButtonStyle.success)
    async def redeem_voucher(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if await require_staff(interaction):
            await interaction.response.send_modal(RedeemVoucherModal())

    @discord.ui.button(label="Account & Security", emoji="🔐", style=discord.ButtonStyle.secondary)
    async def account_security(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if await require_staff(interaction):
            await interaction.response.edit_message(
                content="🔐 **Account & Security**\nView account activity or reset a customer password.",
                embed=None, view=AccountSecurityView())


class AccountSecurityView(discord.ui.View):
    @discord.ui.button(label="Account Activity", emoji="👤", style=discord.ButtonStyle.primary)
    async def account_requests(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if await require_staff(interaction):
            await show_account_requests(interaction)

    @discord.ui.button(label="Reset Password", emoji="🔑", style=discord.ButtonStyle.danger)
    async def reset_password(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if await require_owner(interaction):
            await show_customer_picker(interaction, "account_reset")


class PasswordResetConfirmView(discord.ui.View):
    """Owner-only confirmation before invalidating a customer's login."""

    def __init__(self, customer_name: str):
        super().__init__(timeout=90)
        self.customer_name = customer_name

    @discord.ui.button(label="Create Secure Reset Link", emoji="🔐", style=discord.ButtonStyle.danger)
    async def confirm(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if not await require_owner(interaction):
            return
        await interaction.response.defer(ephemeral=True)
        try:
            code = accounts.issue_setup(
                self.customer_name, str(interaction.user.id), str(interaction.user), reset=True)
            query = urlencode({"name": self.customer_name, "code": code})
            link = f"{WEBSITE_URL}/staff-reset?{query}"
            await interaction.edit_original_response(
                content=(
                    f"✅ **Password reset started for {discord.utils.escape_markdown(self.customer_name)}**\n"
                    "Their old password and every active website session are now disabled.\n\n"
                    f"Send this private one-use link to the correct customer:\n{link}\n\n"
                    "The link expires after 24 hours and stops working as soon as they choose a new password."
                ),
                embed=None,
                view=None,
            )
        except ValueError as exc:
            await interaction.edit_original_response(content=f"❌ {exc}", embed=None, view=None)

    @discord.ui.button(label="Cancel", emoji="✖️", style=discord.ButtonStyle.secondary)
    async def cancel(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if await require_owner(interaction):
            await interaction.response.edit_message(content="No password changes were made.", embed=None, view=None)


class ShiftToolsView(discord.ui.View):
    """All delivery shift actions on one small screen."""

    @discord.ui.button(label="Clock In", emoji="🟢", style=discord.ButtonStyle.success)
    async def clock_in(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if not await require_staff(interaction):
            return
        changed = shifts.clock_in(interaction.user.id, str(interaction.user), interaction.guild_id)
        await send_ephemeral(
            interaction,
            "🟢 You are clocked in for website pickup and delivery."
            if changed else "ℹ️ You are already clocked in.", delete_after=5)

    @discord.ui.button(label="Clock Off", emoji="🔴", style=discord.ButtonStyle.danger)
    async def clock_out(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if not await require_staff(interaction):
            return
        changed = shifts.clock_out(interaction.user.id)
        remaining = len(shifts.active(interaction.guild_id))
        await send_ephemeral(
            interaction,
            (f"🔴 You are clocked off. {remaining} staff member(s) remain on duty for website orders."
             if changed and remaining else "🔴 You are clocked off. Website pickup and delivery are paused."
             if changed else "ℹ️ You were not clocked in."), delete_after=5)

    @discord.ui.button(label="Who’s Clocked In", emoji="🕒", style=discord.ButtonStyle.secondary)
    async def shift_status(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if not await require_staff(interaction):
            return
        active = shifts.active(interaction.guild_id)
        message = "\n".join(f"• {row['staff_name']} — since {row['clocked_in_at']}" for row in active)
        await send_ephemeral(
            interaction,
            "🟢 **Clocked in for delivery**\n" + message if active else "🔴 No delivery staff are clocked in.",
            delete_after=5)


class StaffCommandView(ShiftToolsView):
    """One compact route to shifts, reports, promotions and owner controls."""

    @discord.ui.button(label="Reports & Admin", emoji="🧰", style=discord.ButtonStyle.primary, row=1)
    async def reports_admin(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if await require_staff(interaction):
            await interaction.response.edit_message(
                content="🧰 **Reports, Promotions & Admin**\nChoose the area you need.",
                embed=None, view=MoreToolsView())


def review_leaderboard_embed(guild_id, days):
    rows = orders.review_leaderboard(guild_id, days)
    title = "THIS WEEK" if days == 7 else "THIS MONTH"
    embed = branded_embed(
        title=f"⭐ CASEY’S DINER STAFF RATINGS — {title}", colour=discord.Colour.gold())
    if not rows:
        embed.description = "No customer ratings have been submitted in this period yet."
    else:
        lines = []
        medals = ("🥇", "🥈", "🥉")
        for index, row in enumerate(rows[:15]):
            medal = medals[index] if index < len(medals) else f"**{index + 1}.**"
            average = float(row["average_rating"] or 0)
            lines.append(
                f'{medal} **{discord.utils.escape_markdown(row["staff_name"])}** — '
                f'**{average:.2f}/5** from {int(row["reviews"])} review(s) '
                f'• {int(row["five_star_reviews"])} five-star '
                f'• {int(row["deliveries"])} delivery / {int(row["pickups"])} pickup / {int(row.get("instore", 0))} in store')
        embed.description = "\n".join(lines)
    embed.set_footer(text="Ranked by average stars, then number of reviews • Verified completed orders only")
    return embed


def customer_review_embed(row):
    stars = "★" * int(row["rating"]) + "☆" * (5 - int(row["rating"]))
    mode = "In-store experience" if row["fulfillment_type"] == "instore" else "Pickup experience" if row["fulfillment_type"] == "pickup" else "Delivery driver"
    embed = branded_embed(title=f"⭐ NEW CUSTOMER RATING — ORDER #{row['order_id']}",
                          colour=discord.Colour.gold())
    embed.add_field(name="Customer", value=discord.utils.escape_markdown(row["customer_name"]), inline=True)
    embed.add_field(name=mode, value=discord.utils.escape_markdown(row["staff_name"]), inline=True)
    embed.add_field(name="Rating", value=f"**{stars} ({int(row['rating'])}/5)**", inline=False)
    if row.get("comment"):
        embed.add_field(name="Customer comment",
                        value=discord.utils.escape_markdown(row["comment"]), inline=False)
    if int(row["rating"]) <= 2:
        issue_labels = {"food_quality": "Food quality", "delivery_time": "Delivery time",
                        "driver_behaviour": "Driver behaviour", "missing_items": "Missing items",
                        "other": "Other"}
        embed.colour = discord.Colour.red()
        embed.title = f"🚨 LOW RATING — ORDER #{row['order_id']}"
        embed.add_field(name="What went wrong",
                        value=f"**{issue_labels.get(row.get('issue_category'), 'Not provided')}**",
                        inline=False)
        embed.add_field(name="Management action", value="Please contact the customer and resolve this case.", inline=False)
    embed.set_footer(text="Verified: linked to the customer’s own completed and paid order")
    return embed


class LowRatingView(discord.ui.View):
    def __init__(self, review_id):
        super().__init__(timeout=None)
        self.review_id = int(review_id)
        button = discord.ui.Button(label="Mark Customer Helped", emoji="✅",
                                   style=discord.ButtonStyle.success,
                                   custom_id=f"caseys:low-rating:{self.review_id}:resolved")

        async def callback(interaction):
            if not (has_role(interaction, MANAGER_ROLE_NAME) or is_owner(interaction)):
                await interaction.response.send_message("Managers or a diner owner can close this case.", ephemeral=True)
                return
            row = orders.resolve_low_review(self.review_id, interaction.user.id, str(interaction.user))
            embed = customer_review_embed(row)
            embed.add_field(name="Resolution", value=f"✅ Resolved by **{discord.utils.escape_markdown(str(interaction.user))}**", inline=False)
            await interaction.response.edit_message(embed=embed, view=None)

        button.callback = callback
        self.add_item(button)


def support_request_embed(row):
    labels = {"food_quality": "Food quality", "delivery_time": "Delivery time",
              "driver_behaviour": "Driver behaviour", "missing_items": "Missing items",
              "other": "Other"}
    embed = branded_embed(title=f"🆘 ORDER PROBLEM — ORDER #{row['order_id']}",
                          colour=discord.Colour.red())
    embed.add_field(name="Customer", value=discord.utils.escape_markdown(row["customer_name"]), inline=True)
    embed.add_field(name="Problem", value=labels.get(row["issue_type"], row["issue_type"]), inline=True)
    embed.add_field(name="Status", value=row["status"].upper(), inline=True)
    if row.get("details"):
        embed.add_field(name="Customer message", value=discord.utils.escape_markdown(row["details"]), inline=False)
    embed.set_footer(text="Submitted from the customer’s verified web account")
    return embed


class SupportRequestView(discord.ui.View):
    def __init__(self, support_id):
        super().__init__(timeout=None)
        self.support_id = int(support_id)
        button = discord.ui.Button(label="Mark Problem Resolved", emoji="✅",
                                   style=discord.ButtonStyle.success,
                                   custom_id=f"caseys:support:{self.support_id}:resolved")

        async def callback(interaction):
            if not await require_staff(interaction):
                return
            row = orders.resolve_support(self.support_id, interaction.user.id, str(interaction.user))
            await interaction.response.edit_message(embed=support_request_embed(row), view=None)

        button.callback = callback
        self.add_item(button)


class ReviewPeriodView(discord.ui.View):
    @discord.ui.button(label="Weekly Ratings", emoji="📅", style=discord.ButtonStyle.primary)
    async def weekly(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if await require_staff(interaction):
            await send_ephemeral(interaction, embed=review_leaderboard_embed(interaction.guild_id, 7))

    @discord.ui.button(label="Monthly Ratings", emoji="🗓️", style=discord.ButtonStyle.secondary)
    async def monthly(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if await require_staff(interaction):
            await send_ephemeral(interaction, embed=review_leaderboard_embed(interaction.guild_id, 30))


def raffle_embed(raffle: dict | None, *, title="🎟️ CASEY’S DINER RAFFLE CENTRE") -> discord.Embed:
    embed = branded_embed(title=title, colour=discord.Colour.gold())
    if not raffle:
        embed.description = "No raffle has been created yet. An owner can create one below."
        return embed
    status = {"open": "🟢 OPEN", "closed": "🟠 ENTRIES CLOSED", "drawn": "🏆 DRAWN",
              "cancelled": "🔴 CANCELLED"}.get(raffle["status"], raffle["status"].upper())
    embed.description = (f"**{discord.utils.escape_markdown(raffle['title'])}**\n"
                         f"Prize: **{discord.utils.escape_markdown(raffle['prize'])}**\n"
                         f"Entry: **£{int(raffle['entry_price']):,} per number**\n"
                         f"Status: **{status}**")
    embed.add_field(name="Paid Numbers", value=f"**{int(raffle['confirmed_numbers'])}/100**", inline=True)
    embed.add_field(name="Awaiting Payment", value=f"**{int(raffle['pending_numbers'])}**", inline=True)
    embed.add_field(name="Raffle Revenue", value=f"**£{int(raffle['revenue']):,}**", inline=True)
    if raffle["status"] == "drawn":
        embed.add_field(name="🏆 WINNER", value=(f"**{discord.utils.escape_markdown(raffle['winner_name'])}**\n"
                        f"Winning number: **{int(raffle['winning_number'])}**"), inline=False)
    embed.set_footer(text="Raffle entries are separate from meal sales and loyalty points")
    return embed


def raffle_request_embed(row: dict) -> discord.Embed:
    colours = {"pending": discord.Colour.orange(), "confirmed": discord.Colour.green(),
               "rejected": discord.Colour.red(), "cancelled": discord.Colour.dark_grey()}
    embed = branded_embed(title=f"🎟️ RAFFLE REQUEST #{int(row['id'])}",
                          colour=colours.get(row["status"], discord.Colour.gold()))
    numbers = ", ".join(str(number) for number in row["numbers"])
    embed.description = (f"Customer: **{discord.utils.escape_markdown(row['customer_name'])}**\n"
                         f"Raffle: **{discord.utils.escape_markdown(row['title'])}**\n"
                         f"Numbers: **{numbers}**\n"
                         f"Amount to collect: **£{int(row['total_price']):,}**\n"
                         f"Status: **{row['status'].upper()}**")
    embed.add_field(name="Staff action", value=("Collect payment, then press **Confirm Payment**. "
                    "Rejecting releases every number in this request." if row["status"] == "pending"
                    else f"Resolved by **{discord.utils.escape_markdown(row.get('resolved_by_name') or 'staff')}**."), inline=False)
    embed.set_footer(text="Only confirmed paid entries can win")
    return embed


class RaffleRequestView(discord.ui.View):
    def __init__(self, request_id):
        super().__init__(timeout=None)
        self.request_id = int(request_id)
        confirm = discord.ui.Button(label="Confirm Payment", emoji="✅", style=discord.ButtonStyle.success,
                                    custom_id=f"caseys:raffle:{self.request_id}:confirm")
        reject = discord.ui.Button(label="Reject & Release", emoji="↩️", style=discord.ButtonStyle.danger,
                                   custom_id=f"caseys:raffle:{self.request_id}:reject")

        async def resolve(interaction, approve):
            if not await require_staff(interaction):
                return
            try:
                async with db_lock:
                    row = raffles.resolve(self.request_id, approve, interaction.user.id, str(interaction.user))
            except ValueError as exc:
                await interaction.response.send_message(f"ℹ️ {exc}", ephemeral=True)
                return
            await interaction.response.edit_message(embed=raffle_request_embed(row), view=None)

        async def confirm_callback(interaction):
            await resolve(interaction, True)

        async def reject_callback(interaction):
            await resolve(interaction, False)

        confirm.callback, reject.callback = confirm_callback, reject_callback
        self.add_item(confirm)
        self.add_item(reject)


class RaffleCreateModal(discord.ui.Modal, title="Create New Diner Raffle"):
    raffle_title = discord.ui.TextInput(label="Raffle title", placeholder="Example: Diner Summer Raffle", min_length=3, max_length=80)
    prize = discord.ui.TextInput(label="Prize", placeholder="Example: £10,000 cash", min_length=2, max_length=120)
    price = discord.ui.TextInput(label="Price per number", placeholder="Example: 100", min_length=1, max_length=10)

    async def on_submit(self, interaction):
        if not await require_owner(interaction):
            return
        try:
            row = raffles.create(self.raffle_title.value, self.prize.value, self.price.value,
                                  interaction.user.id, str(interaction.user))
        except ValueError as exc:
            await interaction.response.send_message(f"❌ {exc}", ephemeral=True)
            return
        await interaction.response.send_message(embed=raffle_embed(row, title="✅ RAFFLE CREATED"), ephemeral=True)


class RaffleEditModal(discord.ui.Modal, title="Edit Current Diner Raffle"):
    def __init__(self, raffle):
        super().__init__()
        self.raffle_title = discord.ui.TextInput(label="Raffle title", default=raffle["title"], min_length=3, max_length=80)
        self.prize = discord.ui.TextInput(label="Prize", default=raffle["prize"], min_length=2, max_length=120)
        self.price = discord.ui.TextInput(label="Price per number", default=str(raffle["entry_price"]), min_length=1, max_length=10)
        self.add_item(self.raffle_title)
        self.add_item(self.prize)
        self.add_item(self.price)

    async def on_submit(self, interaction):
        if not await require_owner(interaction):
            return
        try:
            row = raffles.update(self.raffle_title.value, self.prize.value, self.price.value,
                                  interaction.user.id, str(interaction.user))
        except ValueError as exc:
            await interaction.response.send_message(f"❌ {exc}", ephemeral=True)
            return
        await interaction.response.send_message(embed=raffle_embed(row, title="✅ RAFFLE UPDATED"), ephemeral=True)


class RaffleManualNumbersModal(discord.ui.Modal, title="Add Paid Raffle Numbers"):
    numbers = discord.ui.TextInput(label="Paid numbers", placeholder="Example: 4, 17, 82", min_length=1, max_length=40)

    def __init__(self, customer_name):
        super().__init__()
        self.customer_name = customer_name

    async def on_submit(self, interaction):
        if not await require_staff(interaction):
            return
        try:
            async with db_lock:
                row = raffles.request(
                    normalize_name(self.customer_name), self.numbers.value,
                    f"staff:{interaction.guild_id}:{interaction.id}", source="staff", confirmed=True,
                    staff_id=interaction.user.id, staff_name=str(interaction.user))
        except ValueError as exc:
            await interaction.response.send_message(f"❌ {exc}", ephemeral=True)
            return
        await interaction.response.send_message(embed=raffle_request_embed(row), ephemeral=True)


class RaffleNumbersLaunchView(discord.ui.View):
    def __init__(self, customer_name):
        super().__init__(timeout=120)
        self.customer_name = customer_name

    @discord.ui.button(label="Enter Paid Numbers", emoji="🎟️", style=discord.ButtonStyle.success)
    async def enter(self, interaction, button):
        if await require_staff(interaction):
            await interaction.response.send_modal(RaffleManualNumbersModal(self.customer_name))


class RaffleConfirmView(discord.ui.View):
    def __init__(self, action):
        super().__init__(timeout=90)
        self.action = action

    @discord.ui.button(label="Yes — Continue", emoji="✅", style=discord.ButtonStyle.danger)
    async def confirm(self, interaction, button):
        if not await require_owner(interaction):
            return
        try:
            if self.action == "close":
                row = raffles.close(interaction.user.id, str(interaction.user))
                title = "🔒 RAFFLE ENTRIES CLOSED"
            elif self.action == "draw":
                row = raffles.draw(interaction.user.id, str(interaction.user))
                title = "🏆 CASEY’S DINER RAFFLE WINNER"
            elif self.action == "reopen":
                row = raffles.reopen(interaction.user.id, str(interaction.user))
                title = "🟢 RAFFLE REOPENED"
            else:
                row = raffles.cancel(interaction.user.id, str(interaction.user))
                title = "🔴 RAFFLE CANCELLED"
        except ValueError as exc:
            await interaction.response.edit_message(content=f"❌ {exc}", embed=None, view=None)
            return
        embed = raffle_embed(row, title=title)
        await interaction.response.edit_message(content=None, embed=embed, view=None)
        if self.action == "draw":
            try:
                await interaction.channel.send(embed=embed)
            except discord.HTTPException:
                logging.exception("Raffle winner was saved but the announcement could not be posted")


class RaffleOwnerView(discord.ui.View):
    @discord.ui.button(label="Create New", emoji="➕", style=discord.ButtonStyle.success)
    async def create(self, interaction, button):
        if await require_owner(interaction):
            await interaction.response.send_modal(RaffleCreateModal())

    @discord.ui.button(label="Edit", emoji="✏️", style=discord.ButtonStyle.primary)
    async def edit(self, interaction, button):
        if not await require_owner(interaction):
            return
        row = raffles.current(include_latest=False)
        if not row:
            await interaction.response.send_message("ℹ️ There is no active raffle to edit.", ephemeral=True)
        else:
            await interaction.response.send_modal(RaffleEditModal(row))

    async def ask(self, interaction, action, message):
        if await require_owner(interaction):
            await send_ephemeral(interaction, message, view=RaffleConfirmView(action))

    @discord.ui.button(label="Close Entries", emoji="🔒", style=discord.ButtonStyle.secondary)
    async def close(self, interaction, button):
        await self.ask(interaction, "close", "Close entries now? All payment requests must be resolved first.")

    @discord.ui.button(label="Draw Winner", emoji="🏆", style=discord.ButtonStyle.danger)
    async def draw(self, interaction, button):
        await self.ask(interaction, "draw", "Draw one secure random winner from confirmed paid numbers? This cannot be undone.")

    @discord.ui.button(label="Reopen", emoji="🔓", style=discord.ButtonStyle.primary)
    async def reopen(self, interaction, button):
        await self.ask(interaction, "reopen", "Reopen the closed raffle for more entries?")

    @discord.ui.button(label="Cancel Raffle", emoji="✖️", style=discord.ButtonStyle.danger, row=1)
    async def cancel(self, interaction, button):
        await self.ask(interaction, "cancel", "Cancel the current raffle? Pending requests will be cancelled and no winner will be drawn.")


class RaffleCentreView(discord.ui.View):
    @discord.ui.button(label="View Board", emoji="🎟️", style=discord.ButtonStyle.primary)
    async def board(self, interaction, button):
        if await require_staff(interaction):
            await send_ephemeral(interaction, embed=raffle_embed(raffles.current()))

    @discord.ui.button(label="Pending Payments", emoji="💷", style=discord.ButtonStyle.success)
    async def pending(self, interaction, button):
        if not await require_staff(interaction):
            return
        rows = [row for row in raffles.pending() if row["guild_id"] == str(interaction.guild_id)]
        if not rows:
            await send_ephemeral(interaction, "✅ No raffle payments are waiting.", delete_after=5)
            return
        await send_ephemeral(interaction, f"🎟️ **{len(rows)} raffle payment request(s) waiting.**")
        for row in rows[:10]:
            await interaction.followup.send(embed=raffle_request_embed(row), view=RaffleRequestView(row["id"]), ephemeral=True)

    @discord.ui.button(label="Add Paid Entry", emoji="➕", style=discord.ButtonStyle.success)
    async def manual(self, interaction, button):
        if await require_staff(interaction):
            await show_customer_picker(interaction, "raffle_manual")

    @discord.ui.button(label="Owner Controls", emoji="👑", style=discord.ButtonStyle.danger)
    async def owner(self, interaction, button):
        if await require_owner(interaction):
            history = raffles.history(5)
            lines = "\n".join(f"• #{row['id']} {row['title']} — {row['status'].upper()}"
                              for row in history) or "No raffle history yet."
            await send_ephemeral(interaction, f"👑 **Raffle Owner Controls**\n{lines}",
                                 embed=raffle_embed(raffles.current()), view=RaffleOwnerView())






def daily_bonus_schedule_embed():
    embed = branded_embed(title="Casey’s Daily Bonus", colour=discord.Colour.gold())
    today = orders.daily_bonus.today()
    offline = today["state"] == "offline"
    embed.description = "**Website hidden** · New claims are off." if offline else "**Website enabled**"
    for offer in orders.daily_bonus.week():
        day = offer["weekday"]
        title = discord.utils.escape_markdown(offer["title"])
        if not offer["visible"]:
            status = "Hidden"
        elif not offer["claim_limit"]:
            status = "Paused · Set a daily cap to activate"
        else:
            status = f'{offer["opens"]}–{offer["closes"]} UK · {offer["claim_limit"]} per day'
        embed.add_field(name=f"{BONUS_DAYS[day]} · {title}",
                        value=f"{bonus_label(offer)}\n{bonus_requirement(offer)}\n**{status}**", inline=False)
    if today["state"] == "open":
        embed.set_footer(text=f'Today · {today["remaining"]} slots remaining')
    return embed


def daily_bonus_day_embed(offer):
    embed = branded_embed(title=f'{BONUS_DAYS[offer["weekday"]]} · {offer["title"]}', colour=discord.Colour.gold())
    embed.description = bonus_requirement(offer)
    embed.add_field(name="Reward", value=bonus_label(offer))
    embed.add_field(name="Hours", value=f'{offer["opens"]}–{offer["closes"]} UK')
    embed.add_field(name="Daily cap", value=str(offer["claim_limit"]))
    labels = ["Shown" if offer["visible"] else "Hidden"]
    if not offer["claim_limit"]:
        labels.append("Paused until the cap is above zero")
    if not orders.daily_bonus.visible():
        labels.append("All Daily Bonus offers hidden from the website")
    embed.add_field(name="Visibility", value=" · ".join(labels), inline=False)
    return embed


async def refresh_bonus_day(interaction, weekday, *, content=None):
    offer = orders.daily_bonus.week()[weekday]
    kwargs = {"content": content, "embed": daily_bonus_day_embed(offer), "view": DailyBonusDayView(offer)}
    if interaction.message:
        await interaction.response.edit_message(**kwargs)
    else:
        await send_ephemeral(interaction, **kwargs)


class DailyBonusQualification(discord.ui.Modal, title="Change Qualifying Deal"):
    def __init__(self, offer, deal_key):
        super().__init__()
        self.weekday = offer["weekday"]
        self.deal_key = deal_key
        self.fulfilment = discord.ui.TextInput(label="Fulfilment (both, pickup or delivery)",
                                              default=offer["fulfilment"], max_length=8)
        self.add_item(self.fulfilment)
        self.members = None
        self.spend = None
        if deal_key == "group":
            self.members = discord.ui.TextInput(label="Minimum group members", default=str(offer["min_group_members"]), max_length=1)
            self.spend = discord.ui.TextInput(label="Minimum food subtotal (£)", default=str(offer["min_group_spend"]), max_length=5)
            self.add_item(self.members)
            self.add_item(self.spend)

    async def on_submit(self, interaction):
        if not await require_owner(interaction):
            return
        group = {"members": self.members.value.strip(), "spend": self.spend.value.strip()} if self.members else {}
        try:
            orders.daily_bonus.edit_qualification(self.weekday, self.deal_key, self.fulfilment.value.strip().lower(),
                                                  interaction.user.id, str(interaction.user), **group)
        except ValueError as error:
            await send_ephemeral(interaction, str(error))
            return
        await refresh_bonus_day(interaction, self.weekday, content="Qualifying deal saved.")


class DailyBonusDayView(discord.ui.View):
    def __init__(self, offer):
        super().__init__()
        self.weekday = offer["weekday"]
        self.show_day = not offer["visible"]
        visibility = discord.ui.Button(label="Restore This Day" if self.show_day else "Hide This Day",
                                       style=discord.ButtonStyle.success if self.show_day else discord.ButtonStyle.danger,
                                       row=0)
        visibility.callback = self.change_visibility
        self.add_item(visibility)
        deal_picker = discord.ui.Select(
            placeholder="Change qualifying deal", row=1,
            options=[discord.SelectOption(label=deal.name, value=key) for key, deal in DEALS.items()]
            + [discord.SelectOption(label="Order With Friends", value="group")],
        )

        async def qualify(interaction):
            if await require_owner(interaction):
                offer = orders.daily_bonus.week()[self.weekday]
                await interaction.response.send_modal(DailyBonusQualification(offer, deal_picker.values[0]))

        deal_picker.callback = qualify
        self.add_item(deal_picker)

    async def change_visibility(self, interaction):
        if await require_owner(interaction):
            orders.daily_bonus.set_visibility(self.show_day, interaction.user.id, str(interaction.user), weekday=self.weekday)
            await refresh_bonus_day(interaction, self.weekday,
                                    content="Day restored to the schedule." if self.show_day else "Day hidden from the website.")

    @discord.ui.button(label="Edit Reward, Hours & Cap", style=discord.ButtonStyle.primary, row=0)
    async def edit_reward(self, interaction, button):
        if await require_owner(interaction):
            await interaction.response.send_modal(DailyBonusEdit(orders.daily_bonus.week()[self.weekday]))

    @discord.ui.button(label="Back to Schedule", style=discord.ButtonStyle.secondary, row=0)
    async def back(self, interaction, button):
        if await require_owner(interaction):
            await interaction.response.edit_message(content=None, embed=daily_bonus_schedule_embed(), view=DailyBonusView(True))


class DailyBonusEdit(discord.ui.Modal, title="Edit Daily Bonus"):
    def __init__(self, offer):
        super().__init__()
        self.weekday = offer["weekday"]
        self.offer_title = discord.ui.TextInput(label="Offer name", default=offer["title"], max_length=60)
        self.hours = discord.ui.TextInput(label="UK hours (HH:MM-HH:MM)",
                                         default=f'{offer["opens"]}-{offer["closes"]}', max_length=20)
        self.cap = discord.ui.TextInput(label="Daily cap (0 pauses this day)", default=str(offer["claim_limit"]), max_length=3)
        self.perk = discord.ui.TextInput(label="Perk and amount", placeholder="cash:50 or pack:1",
                                        default=f'{offer["reward_kind"]}:{offer["amount"]}', max_length=24)
        for field in (self.offer_title, self.hours, self.cap, self.perk):
            self.add_item(field)

    async def on_submit(self, interaction):
        if not await require_owner(interaction):
            return
        try:
            orders.daily_bonus.edit(self.weekday, self.offer_title.value, self.hours.value,
                                    self.cap.value, self.perk.value, interaction.user.id, str(interaction.user))
        except ValueError as error:
            await send_ephemeral(interaction, str(error))
            return
        await refresh_bonus_day(interaction, self.weekday, content="Schedule saved. Existing claims keep their original perk.")


class DailyBonusView(discord.ui.View):
    def __init__(self, editable):
        super().__init__()
        if editable:
            edit_day = discord.ui.Select(placeholder="Manage a weekday", row=1,
                                          options=[discord.SelectOption(label=day, value=str(index))
                                                   for index, day in enumerate(BONUS_DAYS)])

            async def edit(interaction):
                if await require_owner(interaction):
                    await refresh_bonus_day(interaction, int(edit_day.values[0]))

            edit_day.callback = edit
            self.add_item(edit_day)

            show_website = not orders.daily_bonus.visible()
            website = discord.ui.Button(
                label="Restore On Website" if show_website else "Hide From Website", row=0,
                style=discord.ButtonStyle.success if show_website else discord.ButtonStyle.danger,
            )

            async def change_website(interaction):
                if not await require_owner(interaction):
                    return
                orders.daily_bonus.set_visibility(show_website, interaction.user.id, str(interaction.user))
                notice = "Daily Bonus is back on the website." if show_website else (
                    "Daily Bonus is hidden from the website. Existing claims and credits can still be fulfilled.")
                await interaction.response.edit_message(
                    content=notice, embed=daily_bonus_schedule_embed(), view=DailyBonusView(True))

            website.callback = change_website
            self.add_item(website)

    @discord.ui.button(label="Awaiting Handout", style=discord.ButtonStyle.primary)
    async def handouts(self, interaction, button):
        if not await require_staff(interaction):
            return
        rows = orders.daily_bonus.awaiting(str(interaction.guild_id), 5)
        await interaction.response.defer(ephemeral=True)
        if not rows:
            await interaction.followup.send("No paid cash or item bonuses are awaiting handout.", ephemeral=True)
        for row in rows:
            await interaction.followup.send(
                f'**Order #{row["order_id"]}** · {discord.utils.escape_markdown(row["customer_name"])}\n'
                f'{bonus_label(row)}. Confirm after handing it out in-city.',
                view=BonusHandoutView(row["order_id"]), ephemeral=True,
                allowed_mentions=discord.AllowedMentions.none())

    @discord.ui.button(label="Last 7 Days", style=discord.ButtonStyle.secondary)
    async def results(self, interaction, button):
        if not await require_staff(interaction):
            return
        report = orders.daily_bonus.report(interaction.guild_id)
        lines = [f'{r["offer_date"]} · {r["placed"]} placed · {r["paid"]} paid · '
                 f'{r["handed"]} handed out · {r["credits"]} credits issued' for r in report]
        await send_ephemeral(interaction, "**Daily Bonus results**\n" + ("\n".join(lines) or "No bonus orders yet."))


class BonusHandoutView(discord.ui.View):
    def __init__(self, order_id):
        super().__init__(timeout=None)
        self.order_id = int(order_id)
        handout = discord.ui.Button(label="Mark Bonus Handed Out", style=discord.ButtonStyle.success,
                                    custom_id=f"caseys:bonus:{self.order_id}:handed")
        handout.callback = self.handout
        self.add_item(handout)

    async def handout(self, interaction):
        if not await require_staff(interaction):
            return
        try:
            orders.daily_bonus.hand_out(self.order_id, interaction.guild_id, interaction.user.id, str(interaction.user))
        except ValueError as error:
            await send_ephemeral(interaction, str(error))
            return
        await interaction.response.defer(ephemeral=True)
        try:
            if interaction.message and interaction.message.embeds:
                await interaction.message.edit(embed=delivery_order_embed(orders.get(self.order_id)), view=None)
            elif interaction.message:
                await interaction.message.edit(view=None)
        except discord.HTTPException:
            logging.exception("Daily Bonus handout saved but order ticket could not be refreshed: %s", self.order_id)
        await interaction.followup.send("Bonus marked handed out.", ephemeral=True)


class MoreToolsView(discord.ui.View):
    """Occasional staff tools, kept off the everyday hub."""

    @discord.ui.button(label="Finance Today", emoji="📊", style=discord.ButtonStyle.primary)
    async def report(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if not await require_staff(interaction):
            return
        stats = db.report(today=True)
        await send_ephemeral(
            interaction, embed=finance_embed(stats, "💷 CASEY’S DINER — TODAY’S FINANCE CHECK"))

    @discord.ui.button(label="Birdy Post", emoji="📱", style=discord.ButtonStyle.secondary)
    async def birdy(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if await require_staff(interaction):
            await send_ephemeral(
                interaction, "Choose the post you want to copy into Birdy:", view=BirdyView())

    @discord.ui.button(label="Staff Ratings", emoji="⭐", style=discord.ButtonStyle.primary)
    async def staff_ratings(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if await require_staff(interaction):
            await send_ephemeral(
                interaction,
                "⭐ **Verified Driver & Experience Ratings**\nChoose the period you want to check.",
                view=ReviewPeriodView())


    @discord.ui.button(label="Daily Bonus", emoji="🎁", style=discord.ButtonStyle.primary, row=2)
    async def daily_bonus(self, interaction, button):
        if not await require_staff(interaction):
            return
        await send_ephemeral(interaction, embed=daily_bonus_schedule_embed(), view=DailyBonusView(is_owner(interaction)))

    @discord.ui.button(label="Owner Admin", emoji="👑", style=discord.ButtonStyle.danger, row=1)
    async def owner_admin(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if await require_owner(interaction):
            await send_ephemeral(
                interaction,
                "👑 **Casey’s Diner Owner Controls**\nManage memberships, shifts, finances and branding.",
                view=OwnerAdminView(),
            )

    @discord.ui.button(label="Raffle Centre", emoji="🎟️", style=discord.ButtonStyle.success, row=1)
    async def raffle_centre(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if await require_staff(interaction):
            await send_ephemeral(interaction, embed=raffle_embed(raffles.current()), view=RaffleCentreView())

    @discord.ui.button(label="Customer Leaderboard", emoji="🏆", style=discord.ButtonStyle.primary, row=1)
    async def customer_leaderboard(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if await require_staff(interaction):
            await send_ephemeral(
                interaction, embed=customer_leaderboard_embed(),
                view=LeaderboardManagementView() if is_owner(interaction) else None)


def live_queue_snapshot(guild_id):
    """Build one prioritised list instead of posting a message for every waiting job."""
    guild_key = str(guild_id)
    pending_orders = [row for row in orders.pending() if row["guild_id"] == guild_key]
    support = [row for row in orders.pending_support(limit=50) if row["guild_id"] == guild_key]
    raffle = [row for row in raffles.pending(limit=50) if row["guild_id"] == guild_key]
    rewards = [row for row in services.pending_rewards(limit=50) if row["guild_id"] == guild_key]
    actions = [row for row in services.pending_actions(limit=50) if row["guild_id"] == guild_key]
    accounts_waiting = [row for row in accounts.pending() if row["guild_id"] == guild_key]
    fees = [row for row in orders.outstanding_fees(guild_id, 50) if row["guild_id"] == guild_key]
    items = []

    def add(kind, row, label, description, emoji, priority):
        items.append({"kind": kind, "id": int(row["id"]), "row": row,
                      "label": label[:100], "description": description[:100],
                      "emoji": emoji, "priority": priority})

    fulfilment_names = {"delivery": "Delivery", "pickup": "Collection", "instore": "In-store"}
    for row in pending_orders:
        health = orders.order_health(row)
        fulfilment = row.get("fulfillment_type") or "delivery"
        priority = 0 if int(health["level"]) >= 2 else 1 if int(health["level"]) == 1 else 2
        add("order", row,
            f"Order #{row['id']} • {fulfilment_names.get(fulfilment, 'Order')} • {row['customer_name']}",
            f"{str(row['status']).replace('_', ' ').title()} • {health['label']} • {money(row['price'])}",
            "🚗" if fulfilment == "delivery" else "🛍️" if fulfilment == "pickup" else "💳", priority)
    for row in support:
        add("support", row, f"Order problem #{row['order_id']} • {row['customer_name']}",
            str(row["issue_type"]).replace("_", " ").title(), "🆘", 0)
    for row in actions:
        add("action", row, f"Customer help #{row['id']} • {row['customer_name']}",
            ACTION_LABELS.get(row["action_type"], row["action_type"]), "💬", 1)
    for row in rewards:
        add("reward", row, f"Reward request #{row['id']} • {row['customer_name']}",
            f"{row['reward_name']} • {int(row['points_cost'])} points", "🎁", 3)
    for row in raffle:
        add("raffle", row, f"Raffle payment #{row['id']} • {row['customer_name']}",
            f"Numbers {row['numbers']} • {money(row['total_price'])}", "🎟️", 3)
    for row in accounts_waiting:
        add("account", row, f"Account request #{row['id']} • {row['customer_name']}",
            str(row["request_type"]).replace("_", " ").title(), "👤", 2)
    for row in fees:
        add("fee", row, f"Journey fee #{row['id']} • {row['customer_name']}",
            f"{money(row['amount'])} owed", "⚠️", 1)

    items.sort(key=lambda item: (item["priority"], item["id"]))
    return {
        "items": items,
        "counts": {
            "orders": len(pending_orders), "help": len(support) + len(actions),
            "rewards": len(city_claims) + len(rewards), "raffle": len(raffle),
            "accounts": len(accounts_waiting), "fees": len(fees),
        },
        "total": len(items),
        "overdue": sum(1 for row in pending_orders if int(orders.order_health(row)["level"]) >= 2),
        "drivers": len(shifts.active(guild_id)),
    }


def live_queue_embed(snapshot):
    counts = snapshot["counts"]
    total = int(snapshot["total"])
    embed = branded_embed(
        title=f"🔔 CASEY’S DINER LIVE QUEUE — {total} WAITING",
        description=("Choose one job from the dropdown. Only that job opens, keeping Discord clean."
                     if total else "✅ Everything is clear. There are no staff actions waiting."),
        colour=discord.Colour.red() if snapshot["overdue"] else
               discord.Colour.orange() if total else discord.Colour.green(),
    )
    embed.add_field(name="Orders", value=f"**{counts['orders']}**", inline=True)
    embed.add_field(name="Customer Help", value=f"**{counts['help']}**", inline=True)
    embed.add_field(name="Rewards", value=f"**{counts['rewards']}**", inline=True)
    embed.add_field(name="Raffle", value=f"**{counts['raffle']}**", inline=True)
    embed.add_field(name="Accounts / Fees", value=f"**{counts['accounts']} / {counts['fees']}**", inline=True)
    embed.add_field(name="Drivers On", value=f"**{snapshot['drivers']}**", inline=True)
    if snapshot["overdue"]:
        embed.add_field(name="🚨 Needs attention", value=f"**{snapshot['overdue']} overdue order(s)** are placed first.", inline=False)
    shown = min(total, 25)
    embed.set_footer(text=(f"Showing the {shown} highest-priority job(s) • Refresh after completing a job"
                           if total else "Use Refresh to check again"))
    return embed


class LiveQueueDetailView(discord.ui.View):
    """Adds a route back to the queue without changing the existing action handlers."""

    def __init__(self, action_view):
        super().__init__(timeout=180)
        for child in list(action_view.children):
            action_view.remove_item(child)
            self.add_item(child)
        back = discord.ui.Button(label="Back to Live Queue", emoji="⬅️",
                                 style=discord.ButtonStyle.secondary, row=4)

        async def back_callback(interaction):
            if not await require_staff(interaction):
                return
            snapshot = live_queue_snapshot(interaction.guild_id)
            await interaction.response.edit_message(
                content=None, embed=live_queue_embed(snapshot), view=LiveQueueView(snapshot))

        back.callback = back_callback
        self.add_item(back)


class LiveQueueSelect(discord.ui.Select):
    def __init__(self, items):
        options = [discord.SelectOption(
            label=item["label"], value=f"{item['kind']}:{item['id']}",
            description=item["description"], emoji=item["emoji"])
            for item in items[:25]]
        super().__init__(placeholder="Choose the next job to handle", options=options)

    async def callback(self, interaction):
        if not await require_staff(interaction):
            return
        snapshot = live_queue_snapshot(interaction.guild_id)
        chosen = self.values[0]
        item = next((entry for entry in snapshot["items"] if
                     f"{entry['kind']}:{entry['id']}" == chosen), None)
        if not item:
            await interaction.response.edit_message(
                content="✅ That job has already been completed. The queue has been refreshed.",
                embed=live_queue_embed(snapshot), view=LiveQueueView(snapshot))
            return
        row, kind = item["row"], item["kind"]
        if kind == "order":
            embed, view = delivery_order_embed(row), DeliveryOrderView(row["id"])
        elif kind == "support":
            embed, view = support_request_embed(row), SupportRequestView(row["id"])
        elif kind == "raffle":
            embed, view = raffle_request_embed(row), RaffleRequestView(row["id"])
        elif kind == "reward":
            embed, view = custom_reward_embed(row), CustomRewardRequestView(row["id"])
        elif kind == "action":
            embed, view = live_action_embed(row), LiveActionRequestView(row["id"])
        elif kind == "account":
            embed, view = account_request_embed(row), AccountRequestView(row["id"])
        else:
            embed, view = delivery_fee_embed(row), DeliveryFeeView(row["id"])
        await interaction.response.edit_message(
            content=None, embed=embed, view=LiveQueueDetailView(view))


class LiveQueueView(discord.ui.View):
    def __init__(self, snapshot):
        super().__init__(timeout=180)
        if snapshot["items"]:
            self.add_item(LiveQueueSelect(snapshot["items"]))
        refresh = discord.ui.Button(label="Refresh", emoji="🔄", style=discord.ButtonStyle.primary, row=1)

        async def refresh_callback(interaction):
            if not await require_staff(interaction):
                return
            updated = live_queue_snapshot(interaction.guild_id)
            await interaction.response.edit_message(
                content=None, embed=live_queue_embed(updated), view=LiveQueueView(updated))

        refresh.callback = refresh_callback
        self.add_item(refresh)


async def show_live_queue(interaction):
    if not await require_staff(interaction):
        return
    snapshot = live_queue_snapshot(interaction.guild_id)
    await send_ephemeral(interaction, embed=live_queue_embed(snapshot), view=LiveQueueView(snapshot))


class StaffPanel(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=None)

    @discord.ui.button(label="New Sale", emoji="💷", style=discord.ButtonStyle.success, custom_id="snr:record_sale")
    async def record_sale(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if await require_staff(interaction):
            await show_customer_picker(interaction, "sale")

    @discord.ui.button(label="Live Queue", emoji="🔔", style=discord.ButtonStyle.primary,
                       custom_id="snr:live_actions")
    async def live_actions(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await show_live_queue(interaction)

    @discord.ui.button(label="Customers", emoji="👥", style=discord.ButtonStyle.primary, custom_id="snr:customers")
    async def customers(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if await require_staff(interaction):
            await interaction.response.send_message(
                "👥 **Customer Tools**\nCheck an account, hand over a reward, or view requests.",
                view=CustomerToolsView(), ephemeral=True)

    @discord.ui.button(label="Staff & Tools", emoji="🧰", style=discord.ButtonStyle.secondary,
                       custom_id="snr:staff_tools")
    async def staff_tools(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if await require_staff(interaction):
            await interaction.response.send_message(
                "🧰 **Staff & Tools**\nClock in or open reports, promotions and owner controls.",
                view=StaffCommandView(), ephemeral=True)


class LegacyStaffPanel(discord.ui.View):
    """Keep buttons on the previous posted panel working until the owner reposts it."""

    def __init__(self):
        super().__init__(timeout=None)

    @discord.ui.button(label="Clock In", custom_id="snr:home_clock_in")
    async def clock_in(self, interaction, button):
        if await require_staff(interaction):
            changed = shifts.clock_in(interaction.user.id, str(interaction.user), interaction.guild_id)
            await send_ephemeral(interaction, "🟢 You are clocked in." if changed else "ℹ️ You are already clocked in.", delete_after=5)

    @discord.ui.button(label="Clock Out", custom_id="snr:home_clock_out")
    async def clock_out(self, interaction, button):
        if await require_staff(interaction):
            changed = shifts.clock_out(interaction.user.id)
            await send_ephemeral(interaction, "🔴 You are clocked off." if changed else "ℹ️ You were not clocked in.", delete_after=5)

    @discord.ui.button(label="Deliveries", custom_id="snr:delivery_orders")
    async def deliveries(self, interaction, button):
        await show_live_queue(interaction)

    @discord.ui.button(label="Staff Shift", custom_id="snr:staff_shift")
    async def staff_shift(self, interaction, button):
        if await require_staff(interaction):
            await interaction.response.send_message(
                "🧰 **Staff & Tools**", view=StaffCommandView(), ephemeral=True)

    @discord.ui.button(label="More Tools", emoji="🧰", style=discord.ButtonStyle.secondary, custom_id="snr:more_tools")
    async def more_tools(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if await require_staff(interaction):
            await interaction.response.send_message(
                "🧰 **Staff & Tools**", view=StaffCommandView(), ephemeral=True)






def pack_claim_embed(row):
    embed = branded_embed(title=f"🎴 PACK REQUEST #{row['id']}", colour=discord.Colour.gold())
    embed.description = (f"Customer: **{discord.utils.escape_markdown(row['customer_name'])}**\n"
                         "Reward: **1 pack containing 2 trading cards**\n"
                         f"Status: **{row['status']}**\n"
                         "The customer’s points stay unchanged while pending. Hand over the reward first, then confirm. "
                         "Confirming deducts **4 points only**. Extra points are kept. Cancelling leaves their points unchanged.")
    return embed


class PackClaimView(discord.ui.View):
    def __init__(self, claim_id):
        super().__init__(timeout=None)
        self.claim_id = claim_id
        for status, label, style in [('fulfilled', 'Handed Over', discord.ButtonStyle.success),
                                     ('cancelled', 'Cancel & Keep Stickers', discord.ButtonStyle.danger)]:
            button = discord.ui.Button(label=label, style=style, custom_id=f'caseys:pack:{claim_id}:{status}')
            async def callback(interaction, target=status):
                if not await require_staff(interaction):
                    return
                row = claims.get(self.claim_id)
                if not row or str(interaction.guild_id) != row['guild_id']:
                    await interaction.response.send_message('This request belongs to another server.', ephemeral=True)
                    return
                await interaction.response.defer(ephemeral=True)
                try:
                    async with db_lock:
                        row = claims.resolve(self.claim_id, target, str(interaction.user.id), str(interaction.user))
                except ValueError as exc:
                    await interaction.followup.send(str(exc), ephemeral=True)
                    return
                await interaction.followup.send(
                    (f"Reward marked as handed over. **{int(row['points_used'])} points used** and "
                     f"**{int(row['remaining_points'])} points remain**."
                     if target == 'fulfilled' else
                     'Cancelled. The customer’s points were not changed.'), ephemeral=True)
                # Also update the canonical alert if this action came from the pending-request list.
                try:
                    await interaction.message.edit(embed=pack_claim_embed(row), view=None)
                    if row['message_id'] and str(interaction.message.id) != row['message_id']:
                        channel = bot.get_channel(int(row['channel_id'])) or await bot.fetch_channel(int(row['channel_id']))
                        canonical = channel.get_partial_message(int(row['message_id']))
                        await canonical.edit(embed=pack_claim_embed(row), view=None)
                    # Pack requests are permanent audit records. The resolved status stays visible.
                except discord.HTTPException:
                    logging.exception('Claim resolved but alert refresh failed: %s', self.claim_id)
            button.callback = callback
            self.add_item(button)


async def show_pack_requests(interaction):
    if not await require_staff(interaction):
        return
    rows = [r for r in claims.pending() if r['guild_id']==str(interaction.guild_id)]
    await send_ephemeral(
        interaction,
        f'{len(rows)} pending pack request(s). Showing the oldest 10; reopen after processing to see more.',
        delete_after=5)
    for row in rows[:10]:
        await interaction.followup.send(embed=pack_claim_embed(row), view=PackClaimView(row['id']),
                                        ephemeral=True, allowed_mentions=discord.AllowedMentions.none())


def delivery_order_embed(row):
    fulfillment = row.get('fulfillment_type') or 'delivery'
    colours = {
        'pending': discord.Colour.orange(),
        'accepted': discord.Colour.blue(),
        'on_way': discord.Colour.purple(),
        'arrived': discord.Colour.teal(),
        'ready_for_pickup': discord.Colour.green(),
        'processing': discord.Colour.gold(),
        'paid': discord.Colour.green(),
        'cancelled': discord.Colour.red(),
        'wasted_journey': discord.Colour.red(),
    }
    status = {
        'pending': 'WAITING FOR DRIVER',
        'accepted': 'ACCEPTED — PREPARING',
        'on_way': 'DRIVER ON THE WAY',
        'arrived': 'DRIVER HAS ARRIVED',
        'ready_for_pickup': 'READY FOR COLLECTION',
        'processing': 'PROCESSING',
        'paid': 'DELIVERED & PAID — SALE RECORDED',
        'cancelled': 'CANCELLED',
        'wasted_journey': 'WASTED JOURNEY — £500 FEE OWED',
    }.get(row['status'], str(row['status']).upper())
    if fulfillment == 'pickup' and row['status'] == 'pending':
        status = 'WAITING FOR STAFF TO ACCEPT'
    elif fulfillment == 'pickup' and row['status'] == 'paid':
        status = 'COLLECTED & PAID — SALE RECORDED'
    icon = '🛍️' if fulfillment == 'pickup' else '🚗'
    order_type = 'PICKUP' if fulfillment == 'pickup' else 'DELIVERY'
    if fulfillment == 'instore':
        icon, order_type = '💳', 'IN-STORE'
        status = 'PAYMENT CONFIRMED — SALE RECORDED' if row['status'] == 'paid' else 'CUSTOMER AT COUNTER — CONFIRM PAYMENT' if row['status'] == 'pending' else status
    if row.get("pickup_bay"):
        icon, order_type = "🚘", "VEHICLE PICKUP"
    if row["price"] == 0 and row["status"] == "paid":
        status = "COLLECTED — NO PAYMENT REQUIRED" if fulfillment == "pickup" else "COMPLETED — NO PAYMENT REQUIRED"
    embed = branded_embed(title=f"{icon} {order_type} ORDER #{row['id']}", colour=colours.get(row['status'], discord.Colour.orange()))
    embed.add_field(name='Customer', value=f"**{discord.utils.escape_markdown(row['customer_name'])}**", inline=True)
    embed.add_field(name='Total Owed', value=f"**{money(row['price'])}**", inline=True)
    embed.add_field(name='Status', value=f"**{status}**", inline=True)
    if row.get("pickup_bay"):
        if row["status"] == "paid":
            arrival = "Vehicle pickup completed."
        elif row["status"] == "cancelled":
            arrival = "Vehicle pickup cancelled."
        else:
            arrival = ("Customer checked in. Bring the order to their vehicle."
                       if row.get("bay_arrived_at") else "Awaiting customer check-in.")
        embed.add_field(name=f'Outside · Bay {row["pickup_bay"]}', value=arrival, inline=False)
    if fulfillment == 'instore':
        embed.description = 'Check the customer name and basket, collect the total owed, then press **Confirm Payment** once. Rewards are added automatically.'
    if row['status'] in ACTIVE_STATUSES:
        health = orders.order_health(row)
        health_icon = {'green': '🟢', 'orange': '🟠', 'red': '🔴'}[health['colour']]
        embed.add_field(name='Order Health', value=f"**{health_icon} {health['label']}**", inline=True)
    customer = db.get_customer(row['customer_key'])
    if customer:
        membership = customer['membership']
        embed.add_field(name='Membership', value=f"{membership['emoji']} **{membership['name']}**", inline=True)
    items = orders.items(row)
    lines = []
    loyalty = 0
    projected_sales = int(customer['lifetime_sales']) if customer else 0
    for item in items:
        deal = DEALS.get(item['key'])
        included = " · 1 free with City Perks" if item.get("city_perks_free_unit") else ""
        lines.append(f"**{item['quantity']} × {discord.utils.escape_markdown(item['name'])}** — {money(item['line_total'])}{included}")
        if deal:
            for unit in range(int(item['quantity'])):
                projected_sales += 1
                if unit == 0 and item.get("city_perks_free_unit"):
                    continue
                projected_vip = vip_level_for_sales(
                    projected_sales, customer.get('vip_override') if customer else None)
                loyalty += deal.loyalty_points + int(projected_vip['bonus_points'])
    if any(item["key"] == "blue_light" for item in items):
        embed.add_field(name="Blue Light ID required",
                        value="Check Police, UHS or Fire Service ID before handing over this order.",
                        inline=False)
    people = packing_list(items)
    if people:
        for person in people:
            embed.add_field(
                name=f'{discord.utils.escape_markdown(person["name"])} · {money(person["total"])}',
                value=discord.utils.escape_markdown("\n".join(person["meals"])), inline=False)
        if len(people) >= 3:
            embed.add_field(name="Group reward", value="Add one free box of fries to share.", inline=False)
    else:
        embed.add_field(name='Order Items', value="\n".join(lines)[:1024] or row['deal_name'], inline=False)
    reward = diner_pass.order_reward(row)
    if reward:
        reward_state = {"paid": "Redeemed", "cancelled": "Released", "wasted_journey": "Released"}.get(row["status"], "Include with order")
        embed.add_field(name=f"🎟️ Diner Pass · {reward_state}", value=reward.contents, inline=False)
    claim = orders.daily_bonus.claim(row["id"])
    if claim:
        if row["status"] in ("cancelled", "wasted_journey"):
            bonus_state = "Released"
        elif row["status"] != "paid":
            bonus_state = "Reserved · confirm payment first"
        elif claim["reward_kind"] in ("credit", "pickup_credit"):
            bonus_state = "Credit issued to the customer"
        else:
            bonus_state = "Handed out" if claim["handed_at"] else "Hand out in-city to the named customer"
        embed.add_field(name="Daily Bonus", value=f"{bonus_label(claim)} · {bonus_state}", inline=False)
    subtotal = int(row.get('subtotal') or row['price'])
    fee = int(row.get('delivery_fee') or 0)
    discount = int(row.get('discount_amount') or 0)
    birthday_discount = int(row.get('birthday_discount') or 0)
    voucher_discount = int(row.get('voucher_discount') or 0)
    breakdown = [f"Food: **{money(subtotal)}**"]
    if discount:
        discount_code = row.get("discount_code") or ""
        label = "City Perks promo" if discount_code.startswith("CP-") else "Code"
        breakdown.append(f"{label} **{discord.utils.escape_markdown(discount_code)}**: **−{money(discount)}**")
    if birthday_discount:
        breakdown.append(f"🎂 Birthday reward: **−{money(birthday_discount)}**")
    if row.get('voucher_code'):
        breakdown.append(f"🎫 Voucher **{discord.utils.escape_markdown(row['voucher_code'])}**: **−{money(voucher_discount)}**")
    fee_label = 'In-store charge' if fulfillment == 'instore' else 'Pickup charge' if fulfillment == 'pickup' else f"{row.get('membership_level') or 'Regular'} delivery"
    breakdown.append(f"{fee_label}: **{'FREE' if fee == 0 else money(fee)}**")
    breakdown.append(f"Final total: **{money(row['price'])}**")
    embed.add_field(name='Price Breakdown', value="\n".join(breakdown), inline=False)
    embed.add_field(name='Rewards After Payment',
                    value=f"{loyalty} loyalty point(s) added when payment is confirmed.",
                    inline=True)
    if fulfillment == 'instore':
        embed.add_field(name='💳 In Store', value='**Customer is ordering at the Casey’s Diner counter**', inline=False)
    elif fulfillment == 'pickup':
        embed.add_field(name='🛍️ Collection', value='**Customer will collect from Casey’s Diner**', inline=False)
    else:
        embed.add_field(
            name='📍 Postal / Delivery Location',
            value=f"**{discord.utils.escape_markdown(row['postal'])}**",
            inline=False,
        )
    if row.get('assigned_driver_name'):
        handler_label = 'Counter Staff' if fulfillment == 'instore' else 'Handling Staff' if fulfillment == 'pickup' else 'Driver'
        embed.add_field(name=handler_label, value=f"**{discord.utils.escape_markdown(row['assigned_driver_name'])}**", inline=True)
    if row.get('notes'):
        embed.add_field(name='📝 Customer Notes', value=discord.utils.escape_markdown(row['notes'])[:1024], inline=False)
    if row.get('sale_transaction_id'):
        embed.set_footer(text=f"Sale {row['sale_transaction_id']} • Confirmed by staff")
    else:
        embed.set_footer(text='Confirm payment only after the customer has paid')
    return embed


def late_order_embed(row):
    health = orders.order_health(row)
    urgent = int(row.get('late_level') or health['level']) >= 2
    icon = '🔴' if urgent else '🟠'
    stage = str(row['status']).replace('_', ' ').title()
    embed = branded_embed(
        title=f"{icon} {'OVERDUE' if urgent else 'ORDER TIME WARNING'} — ORDER #{row['id']}",
        colour=discord.Colour.red() if urgent else discord.Colour.orange(),
    )
    embed.description = ("This order needs attention now." if urgent
                         else "This order is approaching its stage time limit.")
    embed.add_field(name='Customer', value=f"**{discord.utils.escape_markdown(row['customer_name'])}**", inline=True)
    embed.add_field(name='Current Stage', value=f"**{stage}**", inline=True)
    embed.add_field(name='Time in Stage', value=f"**{health['minutes']} minutes**", inline=True)
    if row.get('assigned_driver_name'):
        embed.add_field(name='Assigned To', value=f"**{discord.utils.escape_markdown(row['assigned_driver_name'])}**", inline=True)
    embed.set_footer(text='The alert resets automatically when staff advance the order')
    return embed


def delivery_fee_embed(row):
    colour = discord.Colour.red() if row['status'] == 'owed' else discord.Colour.green()
    status = {'owed': 'OWED', 'paid': 'PAID', 'waived': 'WAIVED'}.get(row['status'], row['status'].upper())
    embed = branded_embed(title=f"⚠️ DELIVERY FEE #{row['id']}", colour=colour)
    embed.add_field(name='Customer', value=f"**{discord.utils.escape_markdown(row['customer_name'])}**", inline=True)
    embed.add_field(name='Amount', value=f"**{money(row['amount'])}**", inline=True)
    embed.add_field(name='Status', value=f"**{status}**", inline=True)
    embed.add_field(name='Reason', value='Wasted delivery journey', inline=False)
    embed.add_field(name='Original Order', value=f"**#{row['order_id']}**", inline=True)
    embed.set_footer(text=('New website deliveries are blocked until this is paid or waived'
                           if row['status'] == 'owed' else 'Resolved and fully recorded in the audit log'))
    return embed


class DeliveryFeeView(discord.ui.View):
    def __init__(self, fee_id):
        super().__init__(timeout=None)
        self.fee_id = int(fee_id)
        for label, emoji, style, target in (
            ('Fee Paid', '💷', discord.ButtonStyle.success, 'paid'),
            ('Waive Fee', '🕊️', discord.ButtonStyle.secondary, 'waived'),
        ):
            button = discord.ui.Button(label=label, emoji=emoji, style=style,
                                       custom_id=f'caseys:delivery_fee:{self.fee_id}:{target}')

            async def callback(interaction, chosen=target):
                if not await require_staff(interaction):
                    return
                fee = orders.fee_get(self.fee_id)
                if not fee or fee['guild_id'] != str(interaction.guild_id):
                    await interaction.response.send_message('This fee belongs to another server.', ephemeral=True)
                    return
                await interaction.response.defer(ephemeral=True)
                try:
                    async with db_lock:
                        fee = orders.resolve_fee(self.fee_id, chosen, str(interaction.user.id), str(interaction.user))
                except ValueError as exc:
                    await interaction.followup.send(f'❌ {exc}', ephemeral=True)
                    return
                await interaction.followup.send(
                    ('✅ The £500 fee is marked paid. This customer can order deliveries again.'
                     if chosen == 'paid' else '✅ The £500 fee was waived. This customer can order deliveries again.'),
                    ephemeral=True,
                )
                try:
                    # Keep resolved fee records visible for owner and staff review.
                    await interaction.message.edit(embed=delivery_fee_embed(fee), view=None)
                except discord.HTTPException:
                    logging.exception('Fee resolved but Discord message refresh failed: %s', self.fee_id)

            button.callback = callback
            self.add_item(button)


class DeliveryOrderView(discord.ui.View):
    def __init__(self, order_id):
        super().__init__(timeout=None)
        self.order_id = int(order_id)
        row = orders.get(self.order_id)
        status = row['status'] if row else 'pending'
        fulfillment = (row.get('fulfillment_type') or 'delivery') if row else 'delivery'
        if fulfillment == 'instore':
            action = discord.ui.Button(label='Confirm Payment', emoji='💳', style=discord.ButtonStyle.success,
                                       custom_id=f'caseys:delivery:{self.order_id}:paid')
            target = 'paid'
        elif status == 'pending':
            accept_label = 'Accept Pickup Order' if fulfillment == 'pickup' else 'Accept Delivery'
            action = discord.ui.Button(label=accept_label, emoji='✅', style=discord.ButtonStyle.primary,
                                       custom_id=f'caseys:delivery:{self.order_id}:accepted')
            target = 'accepted'
        elif status == 'accepted':
            if fulfillment == 'pickup':
                action = discord.ui.Button(label='Ready for Collection', emoji='🛍️', style=discord.ButtonStyle.success,
                                           custom_id=f'caseys:delivery:{self.order_id}:ready_for_pickup')
                target = 'ready_for_pickup'
            else:
                action = discord.ui.Button(label='Driver On The Way', emoji='🚗', style=discord.ButtonStyle.primary,
                                           custom_id=f'caseys:delivery:{self.order_id}:on_way')
                target = 'on_way'
        elif status == 'on_way':
            action = discord.ui.Button(label='Driver Has Arrived', emoji='📍', style=discord.ButtonStyle.primary,
                                       custom_id=f'caseys:delivery:{self.order_id}:arrived')
            target = 'arrived'
        else:
            if row and row["price"] == 0:
                paid_label = "Mark Collected · £0" if fulfillment == "pickup" else "Mark Delivered · £0"
            else:
                paid_label = 'Collected & Customer Paid' if fulfillment == 'pickup' else 'Delivered & Customer Paid'
            action = discord.ui.Button(label=paid_label, emoji='💷', style=discord.ButtonStyle.success,
                                       custom_id=f'caseys:delivery:{self.order_id}:paid')
            target = 'paid'
        cancel = discord.ui.Button(
            label='Cancel Order', emoji='✖️', style=discord.ButtonStyle.danger,
            custom_id=f'caseys:delivery:{self.order_id}:cancelled',
        )

        async def action_callback(interaction, chosen=target):
            await self._update(interaction, chosen)

        async def cancel_callback(interaction):
            await self._update(interaction, 'cancelled')

        action.callback = action_callback
        cancel.callback = cancel_callback
        self.add_item(action)
        self.add_item(cancel)
        if status == 'arrived' and fulfillment == 'delivery':
            wasted = discord.ui.Button(label='Wasted Journey — Charge £500', emoji='⚠️',
                                       style=discord.ButtonStyle.danger,
                                       custom_id=f'caseys:delivery:{self.order_id}:wasted_journey')

            async def wasted_callback(interaction):
                await self._update(interaction, 'wasted_journey')

            wasted.callback = wasted_callback
            self.add_item(wasted)

    async def _update(self, interaction, target):
        if not await require_staff(interaction):
            return
        row = orders.get(self.order_id)
        if not row or str(interaction.guild_id) != row['guild_id']:
            await interaction.response.send_message('This order belongs to another server.', ephemeral=True)
            return
        await interaction.response.defer(ephemeral=True)
        try:
            async with db_lock:
                can_override_driver = has_role(interaction, MANAGER_ROLE_NAME) or is_owner(interaction)
                if target == 'accepted':
                    if ((row.get('fulfillment_type') or 'delivery') == 'delivery'
                            and not any(entry['staff_id'] == str(interaction.user.id)
                                        for entry in shifts.active(interaction.guild_id))):
                        raise ValueError('Clock in before accepting a delivery so the customer knows a driver is available.')
                    row = orders.advance(self.order_id, target, str(interaction.user.id), str(interaction.user))
                    sales = []
                elif target in ('on_way', 'arrived', 'ready_for_pickup'):
                    row = orders.advance(
                        self.order_id, target, str(interaction.user.id), str(interaction.user),
                        allow_override=can_override_driver)
                    sales = []
                elif target == 'wasted_journey':
                    row, fee = orders.charge_wasted_journey(
                        self.order_id, str(interaction.user.id), str(interaction.user),
                        allow_override=can_override_driver)
                    sales = []
                else:
                    row, sales = orders.resolve(
                        self.order_id, target, str(interaction.user.id), str(interaction.user),
                        allow_override=can_override_driver)
        except ValueError as exc:
            await interaction.followup.send(f'❌ {exc}', ephemeral=True)
            # Replace a stale menu with the real current step. This commonly
            # happens when two drivers press Accept at almost the same time.
            current = orders.get(self.order_id)
            if current and current['status'] in ACTIVE_STATUSES:
                try:
                    await interaction.message.edit(
                        embed=delivery_order_embed(current), view=DeliveryOrderView(self.order_id))
                except discord.HTTPException:
                    logging.exception('Could not refresh stale delivery menu: %s', self.order_id)
            return
        except Exception:
            logging.exception('Delivery order processing failed: %s', self.order_id)
            await interaction.followup.send(
                '❌ The order could not be processed. Nothing was counted twice; please try again.',
                ephemeral=True,
            )
            return
        if target == 'accepted':
            response = ('✅ Pickup order accepted and assigned to you. Mark it ready when the food can be collected.'
                        if (row.get('fulfillment_type') or 'delivery') == 'pickup' else
                        '✅ Delivery accepted and assigned to you. The customer’s webpage has been updated.')
        elif target == 'on_way':
            response = '🚗 Marked Driver On The Way. The customer’s webpage is notifying them now.'
        elif target == 'arrived':
            response = '📍 Marked Driver Has Arrived. The customer’s webpage is alerting them that you are outside.'
        elif target == 'ready_for_pickup':
            response = '🛍️ Marked Ready for Collection. The customer’s webpage is alerting them to come to Casey’s Diner.'
        elif target == 'paid':
            completed_word = ('Served in store' if row.get('fulfillment_type') == 'instore' else 'Collected' if (row.get('fulfillment_type') or 'delivery') == 'pickup'
                              else 'Delivered')
            if row["price"] == 0:
                response = f"✅ {completed_word}. No payment was required. The sale has been recorded."
            else:
                response = (f'✅ {completed_word} and payment confirmed for {sum(item["quantity"] for item in orders.items(row))} deal(s). '
                            'Sales, finance and eligible loyalty points are updated.')
        elif target == 'wasted_journey':
            response = ('⚠️ Wasted Journey recorded. £500 is now owed on the customer’s webpage and name, '
                        'and new deliveries are blocked. No sale or loyalty points were added.')
        else:
            response = 'Order cancelled. No sale or rewards were added. The customer’s webpage has been updated.'
        await interaction.followup.send(response, ephemeral=True)
        finished = target in ('paid', 'cancelled', 'wasted_journey')
        next_view = (DeliveryFeeView(fee['id']) if target == 'wasted_journey'
                     else None if finished else DeliveryOrderView(self.order_id))
        if target == 'paid':
            bonus = orders.daily_bonus.claim(self.order_id)
            if bonus and bonus["reward_kind"] in ("cash", "pack") and not bonus["handed_at"]:
                next_view = BonusHandoutView(self.order_id)
        next_embed = delivery_fee_embed(orders.fee_get(fee['id'])) if target == 'wasted_journey' else delivery_order_embed(row)
        if finished:
            try:
                completed_channel = await routed_alert_channel(row, "completed_orders")
                if not completed_channel:
                    raise RuntimeError("Completed-delivery channel is unavailable")
                if completed_channel.permissions_for(completed_channel.guild.default_role).view_channel:
                    raise RuntimeError("Completed-delivery channel must be private")
                content, allowed = (staff_ping(completed_channel) if target == 'wasted_journey'
                                    else (None, discord.AllowedMentions.none()))
                await completed_channel.send(content=content, embed=next_embed, view=next_view,
                                             allowed_mentions=allowed)
                original_ids = {str(interaction.message.id)}
                try:
                    await interaction.message.delete()
                except discord.HTTPException:
                    logging.exception('Could not remove finished order menu: %s', self.order_id)
                if row.get('message_id') and str(row['message_id']) not in original_ids:
                    active_channel = await routed_alert_channel(row, "active_orders")
                    if active_channel:
                        try:
                            await active_channel.get_partial_message(int(row['message_id'])).delete()
                        except discord.HTTPException:
                            logging.exception('Could not remove canonical active order: %s', self.order_id)
                return
            except Exception:
                logging.exception('Order completed but could not be moved to completed channel: %s', self.order_id)
                await interaction.followup.send(
                    '⚠️ The order was completed correctly, but its Discord completion card could not be moved. '
                    'Ask the owner to check Channel Setup.', ephemeral=True)
        try:
            await interaction.message.edit(embed=next_embed, view=next_view)
            if row['message_id'] and str(interaction.message.id) != row['message_id']:
                channel = bot.get_channel(int(row['channel_id'])) or await bot.fetch_channel(int(row['channel_id']))
                canonical = channel.get_partial_message(int(row['message_id']))
                await canonical.edit(embed=next_embed, view=next_view)
                if finished and target != 'wasted_journey':
                    await canonical.delete(delay=12 * 3600)
            elif finished and target != 'wasted_journey':
                await interaction.message.delete(delay=12 * 3600)
        except discord.HTTPException:
            logging.exception('Order updated but Discord message refresh failed: %s', self.order_id)


def delivery_dashboard_embed(guild_id):
    counts = orders.status_counts(guild_id)
    fulfilment = orders.fulfillment_counts(guild_id)
    active_staff = shifts.active(guild_id)
    stats = db.report(today=True)
    fees = orders.outstanding_fees(guild_id)
    service = orders.service_mode()
    health = orders.health_counts(guild_id)
    problems = [row for row in orders.pending_support() if row['guild_id'] == str(guild_id)]
    embed = branded_embed(title='🚗 CASEY’S DINER DELIVERY DASHBOARD', colour=discord.Colour.orange())
    embed.add_field(name='Waiting', value=f"**{counts['pending']}**", inline=True)
    embed.add_field(name='Accepted', value=f"**{counts['accepted']}**", inline=True)
    embed.add_field(name='On The Way', value=f"**{counts['on_way']}**", inline=True)
    embed.add_field(name='Arrived', value=f"**{counts['arrived']}**", inline=True)
    embed.add_field(name='Ready for Pickup', value=f"**{counts['ready_for_pickup']}**", inline=True)
    embed.add_field(name='Active Types', value=f"**{fulfilment['delivery']} delivery • {fulfilment['pickup']} pickup**", inline=True)
    embed.add_field(name='Wasted Journey Fees', value=f"**{len(fees)} • {money(sum(row['amount'] for row in fees))} owed**", inline=True)
    embed.add_field(name='Website Mode', value=f"**{service['label']}**", inline=True)
    embed.add_field(name='Order Health', value=(f"🟢 **{health['green']}**  🟠 **{health['orange']}**  "
                                               f"🔴 **{health['red']}**"), inline=True)
    embed.add_field(name='Customer Problems', value=f"**{len(problems)} open**", inline=True)
    embed.add_field(name='Drivers Clocked In', value=f"**{len(active_staff)}**", inline=True)
    embed.add_field(name='Today’s Revenue', value=f"**{money(stats['revenue'])}**", inline=True)
    embed.add_field(name='Today’s Gross Profit', value=f"**{money(stats['gross_profit'])}**", inline=True)
    drivers = '\n'.join(f"• {discord.utils.escape_markdown(row['staff_name'])}" for row in active_staff)
    embed.add_field(name='Available Drivers', value=drivers or 'Nobody is clocked in', inline=False)
    embed.set_footer(text='Orders below are shown oldest first')
    return embed


async def show_delivery_orders(interaction):
    if not await require_staff(interaction):
        return
    rows = [row for row in orders.pending() if row['guild_id'] == str(interaction.guild_id)]
    rank = {name: index for index, name in enumerate(VIP_LEVELS)}
    rows.sort(key=lambda row: (-rank.get((db.get_customer(row['customer_key']) or {'membership': {'name': 'Regular'}})['membership']['name'], 0), row['id']))
    fees = orders.outstanding_fees(interaction.guild_id, 10)
    problems = [row for row in orders.pending_support(unsent=False, limit=10)
                if row['guild_id'] == str(interaction.guild_id)]
    await interaction.response.send_message(embed=delivery_dashboard_embed(interaction.guild_id), ephemeral=True)
    for row in rows[:10]:
        await interaction.followup.send(
            embed=delivery_order_embed(row), view=DeliveryOrderView(row['id']),
            ephemeral=True, allowed_mentions=discord.AllowedMentions.none(),
        )
    for fee in fees:
        await interaction.followup.send(
            embed=delivery_fee_embed(fee), view=DeliveryFeeView(fee['id']),
            ephemeral=True, allowed_mentions=discord.AllowedMentions.none(),
        )
    for row in problems:
        await interaction.followup.send(
            embed=support_request_embed(row), view=SupportRequestView(row['id']),
            ephemeral=True, allowed_mentions=discord.AllowedMentions.none(),
        )


def account_request_embed(row):
    status = str(row['status']).upper()
    request_label = 'PASSWORD RESET' if row['request_type'] == 'reset' else 'NEW ACCOUNT'
    colour = {
        'pending': discord.Colour.orange(),
        'approved': discord.Colour.green(),
        'rejected': discord.Colour.red(),
    }.get(row['status'], discord.Colour.orange())
    embed = branded_embed(title=f"👤 WEBSITE ACCOUNT REQUEST #{row['id']}", colour=colour)
    embed.add_field(
        name='Customer',
        value=f"**{discord.utils.escape_markdown(row['customer_name'])}**",
        inline=True,
    )
    embed.add_field(name='Request', value=f'**{request_label}**', inline=True)
    embed.add_field(name='Status', value=f'**{status}**', inline=True)
    embed.description = (
        'Confirm that this is the correct in-game customer before approving. '
        'Their password is securely stored and is never shown to staff.'
    )
    if row['request_type'] == 'reset':
        embed.set_footer(text='Approving this reset signs out all old website sessions')
    else:
        embed.set_footer(text='Approval unlocks this customer’s Casey’s Diner loyalty card')
    return embed


def account_created_embed(row):
    embed = branded_embed(title=f"👤 NEW CASEY’S DINER ACCOUNT #{row['id']}", colour=discord.Colour.green())
    embed.add_field(name='Customer', value=f"**{discord.utils.escape_markdown(row['customer_name'])}**", inline=True)
    embed.add_field(name='Status', value='**ACTIVE NOW**', inline=True)
    embed.description = (
        'The customer created their own Casey’s Diner account on the website. '
        'No staff approval is needed and the account starts with zero loyalty points.'
    )
    embed.set_footer(text='Password and memorable answer are securely hashed and never shown')
    return embed


class AccountRequestView(discord.ui.View):
    def __init__(self, request_id):
        super().__init__(timeout=None)
        self.request_id = int(request_id)
        approve = discord.ui.Button(
            label='Approve Account', emoji='✅', style=discord.ButtonStyle.success,
            custom_id=f'caseys:account:{self.request_id}:approved',
        )
        reject = discord.ui.Button(
            label='Reject', emoji='✖️', style=discord.ButtonStyle.danger,
            custom_id=f'caseys:account:{self.request_id}:rejected',
        )

        async def approve_callback(interaction):
            await self._resolve(interaction, 'approved')

        async def reject_callback(interaction):
            await self._resolve(interaction, 'rejected')

        approve.callback = approve_callback
        reject.callback = reject_callback
        self.add_item(approve)
        self.add_item(reject)

    async def _resolve(self, interaction, decision):
        if not await require_staff(interaction):
            return
        row = accounts.get_request(self.request_id)
        if not row or str(interaction.guild_id) != row['guild_id']:
            await interaction.response.send_message('This request belongs to another server.', ephemeral=True)
            return
        try:
            async with db_lock:
                row = accounts.resolve_request(
                    self.request_id, decision, str(interaction.user.id), str(interaction.user)
                )
        except ValueError as exc:
            await interaction.response.send_message(f'❌ {exc}', ephemeral=True)
            return
        message = (
            '✅ Account approved. The customer can now log in using the password they chose.'
            if decision == 'approved'
            else 'Account request rejected. No password or account access was changed.'
        )
        await interaction.response.send_message(message, ephemeral=True)
        try:
            await interaction.message.edit(embed=account_request_embed(row), view=None)
            if row['message_id'] and str(interaction.message.id) != row['message_id']:
                channel = bot.get_channel(int(row['channel_id'])) or await bot.fetch_channel(int(row['channel_id']))
                canonical = channel.get_partial_message(int(row['message_id']))
                await canonical.edit(embed=account_request_embed(row), view=None)
            # Account requests remain as a permanent audit record after resolution.
        except discord.HTTPException:
            logging.exception('Account request resolved but message refresh failed: %s', self.request_id)


async def show_account_requests(interaction):
    if not await require_staff(interaction):
        return
    rows = [row for row in accounts.pending() if row['guild_id'] == str(interaction.guild_id)]
    recent = [row for row in accounts.created_notifications(limit=10)
              if row['guild_id'] == str(interaction.guild_id)]
    summary = "\n".join(f"• **{discord.utils.escape_markdown(row['customer_name'])}** — active"
                         for row in recent) or "No recently created accounts."
    await send_ephemeral(
        interaction,
        f'**Recent account activity**\n{summary}\n\n'
        f'{len(rows)} older approval request(s) still waiting.', delete_after=8)
    for row in rows[:10]:
        await interaction.followup.send(
            embed=account_request_embed(row), view=AccountRequestView(row['id']),
            ephemeral=True, allowed_mentions=discord.AllowedMentions.none(),
        )




def city_perks_default_channel(guild):
    names = {"partnered-buisness", "partnered-business"}
    matches = [channel for channel in guild.text_channels
               if channel.name.casefold().lstrip("🏦\ufe0f- ") in names]
    return matches[0] if len(matches) == 1 else None


async def send_city_perks_activity(channel, queue):
    events = queue.pending()
    if not events:
        return
    embed = branded_embed(title="🏦 City Perks activity", colour=discord.Colour.gold())
    for event in events:
        label = ACTIVITY_LABELS[event["kind"]]
        partner = discord.utils.escape_markdown(event["name"])
        details = event["details"] or f'{event["quantity"]:,} · window ended <t:{event["available_at"]}:R>'
        embed.add_field(name=f'{label} · {event["code"]}', value=f'**{partner}**\n{details}', inline=False)
    embed.set_footer(text="City Perks · QR opens and taps are anonymous and grouped by two-minute windows")
    await channel.send(embed=embed, allowed_mentions=discord.AllowedMentions.none())
    queue.delivered(events)


@tasks.loop(seconds=20)
async def notify_city_perks_activity():
    if not bot.is_ready():
        return
    guild_id = city_perks_guild_id()
    guild = bot.get_guild(guild_id) if guild_id else None
    if guild is None:
        return
    try:
        if alert_channels.channel_id("city_perks", guild_id):
            channel = await routed_alert_channel({"guild_id": guild_id}, "city_perks")
        else:
            channel = city_perks_default_channel(guild)
        if can_post_private_alert(channel, str(guild_id)):
            await send_city_perks_activity(channel, ActivityQueue(db))
    except Exception:
        logging.exception("City Perks activity could not be sent and will retry")


@tasks.loop(seconds=10)
async def notify_delivery_orders():
    if not bot.is_ready():
        return
    for row in orders.pending(unsent=True)[:20]:
        try:
            channel = await routed_alert_channel(row, "active_orders")
            if not channel:
                continue
            if channel.permissions_for(channel.guild.default_role).view_channel:
                logging.warning('Delivery channel is public; awaiting a private channel: %s', row['id'])
                continue
            mention, allowed = staff_ping(channel)
            message = await channel.send(content=mention, embed=delivery_order_embed(row),
                                         view=DeliveryOrderView(row['id']), allowed_mentions=allowed)
            orders.notified(row['id'], message.id)
        except Exception:
            logging.exception('Delivery alert failed; will retry: %s', row['id'])

    for row in orders.pending_bay_alerts():
        try:
            channel = await routed_alert_channel(row, "active_orders")
            if not channel or channel.permissions_for(channel.guild.default_role).view_channel:
                continue
            mention, allowed = staff_ping(channel)
            name = discord.utils.escape_markdown(row["customer_name"])
            arrival = f'🚘 **Vehicle check-in · Bay {row["pickup_bay"]}** · Order #{row["id"]} · {name}'
            await channel.send(content=f"{mention} {arrival}" if mention else arrival, allowed_mentions=allowed)
            orders.bay_alerted(row["id"])
            try:
                message = channel.get_partial_message(int(row["message_id"]))
                await message.edit(embed=delivery_order_embed(orders.get(row["id"])))
            except discord.HTTPException:
                logging.warning("Vehicle check-in sent, but the active ticket could not be refreshed: %s", row["id"])
        except Exception:
            logging.exception("Vehicle check-in alert failed; will retry: %s", row["id"])


@tasks.loop(seconds=30)
async def notify_late_orders():
    if not bot.is_ready():
        return
    for row in orders.late_alerts()[:20]:
        try:
            channel = await routed_alert_channel(row, "active_orders")
            if not channel:
                continue
            if channel.permissions_for(channel.guild.default_role).view_channel:
                logging.warning('Late-order channel is public; waiting for a private channel: %s', row['id'])
                continue
            mention, allowed = staff_ping(channel)
            message = await channel.send(
                content=mention or '⏱️ **Casey’s Diner order timing alert**',
                embed=late_order_embed(row), allowed_mentions=allowed)
            orders.mark_late_alert(row['id'], row['late_level'])
            asyncio.create_task(message.delete(delay=30 * 60))
        except Exception:
            logging.exception('Late-order alert failed; will retry: %s', row['id'])


@tasks.loop(seconds=10)
async def notify_customer_reviews():
    if not bot.is_ready():
        return
    for row in orders.unnotified_reviews(20):
        try:
            channel = await routed_alert_channel(row, "reviews_issues")
            if not channel:
                continue
            if channel.permissions_for(channel.guild.default_role).view_channel:
                logging.warning('Review notification channel is public; waiting for a private channel: %s', row['id'])
                continue
            mention, allowed = (management_ping(channel) if int(row['rating']) <= 2 else staff_ping(channel))
            message = await channel.send(
                content=mention, embed=customer_review_embed(row),
                view=LowRatingView(row['id']) if int(row['rating']) <= 2 else None,
                allowed_mentions=allowed)
            orders.review_notified(row['id'], message.id)
        except Exception:
            logging.exception('Customer review alert failed; will retry: %s', row['id'])


@tasks.loop(seconds=10)
async def notify_support_requests():
    if not bot.is_ready():
        return
    for row in orders.pending_support(unsent=True, limit=20):
        try:
            channel = await routed_alert_channel(row, "customer_help")
            if not channel:
                continue
            if channel.permissions_for(channel.guild.default_role).view_channel:
                logging.warning('Support alert channel is public; waiting for a private channel: %s', row['id'])
                continue
            mention, allowed = staff_ping(channel)
            message = await channel.send(content=mention, embed=support_request_embed(row),
                                         view=SupportRequestView(row['id']), allowed_mentions=allowed)
            orders.support_notified(row['id'], message.id)
        except Exception:
            logging.exception('Order-problem alert failed; will retry: %s', row['id'])


@tasks.loop(seconds=10)
async def notify_account_requests():
    if not bot.is_ready():
        return
    for row in accounts.created_notifications(unsent=True):
        try:
            channel = await routed_alert_channel(row, "new_accounts")
            if not channel:
                continue
            if channel.permissions_for(channel.guild.default_role).view_channel:
                logging.warning('Account notification channel is public; waiting for a private channel: %s', row['id'])
                continue
            mention, allowed = staff_ping(channel)
            message = await channel.send(content=mention, embed=account_created_embed(row), allowed_mentions=allowed)
            accounts.request_notified(row['id'], message.id)
            # New-account notifications are important and remain in their configured channel.
        except Exception:
            logging.exception('Account-created notification failed; will retry: %s', row['id'])
    for row in accounts.pending(unsent=True)[:20]:
        try:
            channel = await routed_alert_channel(row, "new_accounts")
            if not channel:
                continue
            if channel.permissions_for(channel.guild.default_role).view_channel:
                logging.warning('Account approval channel is public; waiting for a private channel: %s', row['id'])
                continue
            mention, allowed = staff_ping(channel)
            message = await channel.send(content=mention, embed=account_request_embed(row),
                                         view=AccountRequestView(row['id']), allowed_mentions=allowed)
            accounts.request_notified(row['id'], message.id)
        except Exception:
            logging.exception('Account approval alert failed; will retry: %s', row['id'])


@tasks.loop(seconds=10)
async def notify_raffle_requests():
    if not bot.is_ready():
        return
    for row in raffles.pending(unsent=True, limit=20):
        try:
            channel = await routed_alert_channel(row, "raffle_requests")
            if not channel:
                continue
            if channel.permissions_for(channel.guild.default_role).view_channel:
                logging.warning('Raffle alert channel is public; waiting for a private channel: %s', row['id'])
                continue
            mention, allowed = staff_ping(channel)
            message = await channel.send(content=mention, embed=raffle_request_embed(row),
                                         view=RaffleRequestView(row['id']), allowed_mentions=allowed)
            raffles.notified(row['id'], message.id)
        except Exception:
            logging.exception('Raffle request alert failed; will retry: %s', row['id'])


@tasks.loop(seconds=10)
async def notify_customer_services():
    if not bot.is_ready():
        return
    for row in services.pending_actions(unsent=True, limit=20):
        try:
            channel = await routed_alert_channel(row, "customer_help")
            if not channel:
                continue
            if channel.permissions_for(channel.guild.default_role).view_channel:
                logging.warning('Live Actions channel is public; waiting for a private channel: %s', row['id'])
                continue
            mention, allowed = staff_ping(channel)
            message = await channel.send(content=mention, embed=live_action_embed(row),
                                         view=LiveActionRequestView(row['id']), allowed_mentions=allowed)
            services.action_notified(row['id'], message.id)
        except Exception:
            logging.exception('Customer Live Action alert failed; will retry: %s', row['id'])
    for row in services.pending_rewards(unsent=True, limit=20):
        try:
            await send_reward_alert(row)
        except Exception:
            logging.exception('Custom reward alert failed; will retry: %s', row['id'])


@bot.event
async def on_member_join(member: discord.Member):
    try:
        await onboarding.assign(member)
    except (discord.HTTPException, ValueError):
        logging.exception("New Staff role assignment failed for member %s in guild %s", member.id, member.guild.id)


@bot.event
async def on_guild_channel_create(channel):
    try:
        await onboarding.channel_changed(channel)
    except (discord.HTTPException, ValueError):
        logging.exception("New Staff permissions failed for channel %s", channel.id)


@bot.event
async def on_guild_channel_update(before, after):
    if before.category_id != after.category_id or before.overwrites != after.overwrites:
        await on_guild_channel_create(after)


@bot.tree.command(name="snrhub_new_staff_setup", description="Owner: set automatic New Staff access to staff channels and general chat.")
@app_commands.guild_only()
@app_commands.describe(staff_category="The diner staff category", general_chat="General chat new staff can read and write in", new_staff_role="Choose your New Staff role, or omit to create/reuse New Staff")
async def new_staff_setup(interaction: discord.Interaction, staff_category: discord.CategoryChannel,
                          general_chat: discord.TextChannel, new_staff_role: discord.Role | None = None):
    if not await require_owner(interaction):
        return
    await interaction.response.defer(ephemeral=True)
    try:
        role, count = await onboarding.configure(interaction.guild, staff_category, general_chat, new_staff_role)
    except (ValueError, discord.HTTPException) as exc:
        await interaction.followup.send(f"Could not finish New Staff setup: {exc}", ephemeral=True)
        return
    await interaction.followup.send(
        f"New Staff onboarding is enabled. New human members receive {role.mention}. "
        f"They can use staff controls and chat in {general_chat.mention}. "
        f"Staff category: {staff_category.mention}. {count} channel/category entries allowed. "
        "Owner controls remain restricted. Other roles or member-specific permission grants may add access; "
        "do not auto-assign broader roles to new staff.", ephemeral=True,
        allowed_mentions=discord.AllowedMentions.none())


@bot.event
async def on_ready() -> None:
    print(f"Logged in as {bot.user} ({bot.user.id})")
    for guild in bot.guilds:
        try:
            await onboarding.reconcile(guild)
        except (discord.HTTPException, ValueError):
            logging.exception("Could not recover missed New Staff joins for server %s", guild.id)
    if not notify_delivery_orders.is_running():
        notify_delivery_orders.start()
    if not notify_city_perks_activity.is_running():
        notify_city_perks_activity.start()
    if not notify_late_orders.is_running():
        notify_late_orders.start()
    if not notify_customer_reviews.is_running():
        notify_customer_reviews.start()
    if not notify_support_requests.is_running():
        notify_support_requests.start()
    if not notify_account_requests.is_running():
        notify_account_requests.start()
    if not notify_raffle_requests.is_running():
        notify_raffle_requests.start()
    if not notify_customer_services.is_running():
        notify_customer_services.start()

    try:
        await sync_diner_profile()
    except (discord.HTTPException, OSError):
        logging.exception("Casey’s Diner profile branding did not finish")


@bot.event
async def setup_hook() -> None:
    bot.add_view(StaffPanel())
    bot.add_view(LegacyStaffPanel())
    for row in orders.pending():
        bot.add_view(DeliveryOrderView(row['id']))
    for row in orders.daily_bonus.awaiting():
        bot.add_view(BonusHandoutView(row["order_id"]))
    for row in orders.outstanding_fees():
        bot.add_view(DeliveryFeeView(row['id']))
    for row in orders.open_low_reviews():
        bot.add_view(LowRatingView(row['id']))
    for row in orders.pending_support():
        bot.add_view(SupportRequestView(row['id']))
    for row in accounts.pending():
        bot.add_view(AccountRequestView(row['id']))
    for row in raffles.pending():
        bot.add_view(RaffleRequestView(row['id']))
    for row in services.pending_actions():
        bot.add_view(LiveActionRequestView(row['id']))
    for row in services.pending_rewards():
        bot.add_view(CustomRewardRequestView(row['id']))
    if GUILD_ID:
        guild = discord.Object(id=GUILD_ID)
        bot.tree.copy_global_to(guild=guild)
        await bot.tree.sync(guild=guild)
    else:
        await bot.tree.sync()


def is_staff_panel(message):
    return (
        bot.user is not None and message.author.id == bot.user.id
        and any(getattr(button, "custom_id", None) == "snr:record_sale"
                for row in message.components for button in row.children)
    )


@bot.tree.command(name="snrhub_panel", description="Owner: refresh or post the Casey’s Diner staff panel.")
@app_commands.describe(message_id="Optional ID of an older staff panel in this channel")
async def snr_panel(interaction: discord.Interaction, message_id: str | None = None) -> None:
    if not await require_owner(interaction):
        return
    await interaction.response.defer(ephemeral=True)
    channel = interaction.channel
    if not isinstance(channel, discord.TextChannel):
        await interaction.followup.send("Use this in the staff panel’s text channel.", ephemeral=True)
        return
    try:
        if message_id:
            existing = await channel.fetch_message(int(message_id))
            if not is_staff_panel(existing):
                await interaction.followup.send("That message is not this bot’s staff panel.", ephemeral=True)
                return
        else:
            existing = next((message for message in await channel.pins() if is_staff_panel(message)), None)
            if existing is None:
                async for message in channel.history(limit=100):
                    if is_staff_panel(message):
                        existing = message
                        break
        if existing:
            await existing.edit(embed=panel_embed(), view=StaffPanel())
        else:
            await channel.send(embed=panel_embed(), view=StaffPanel())
    except (ValueError, discord.HTTPException):
        await interaction.followup.send(
            "Could not refresh the staff panel. Check the message ID and the bot’s channel permissions.",
            ephemeral=True,
        )
        return
    await interaction.followup.send(
        "✅ Casey’s Diner staff panel updated." if existing else "✅ Casey’s Diner staff panel posted.",
        ephemeral=True,
    )


@bot.tree.command(name="snrhub_owner", description="Open the private Casey’s Diner owner control centre.")
async def snr_owner(interaction: discord.Interaction) -> None:
    if not await require_owner(interaction):
        return
    await interaction.response.send_message(
        "👑 **Casey’s Diner Owner Controls**\nManage memberships, shifts, finances and branding.",
        view=OwnerAdminView(), ephemeral=True,
    )


@bot.tree.command(name="snrhub_city_perks", description="Owner: manage Casey’s City Perks partner offers.")
async def snr_city_perks(interaction: discord.Interaction) -> None:
    await open_city_perks(interaction)


@bot.tree.command(name="snrhub_channels", description="Owner: route each Casey’s Diner alert to this private channel.")
async def snr_channels(interaction: discord.Interaction) -> None:
    if not await require_owner(interaction):
        return
    await interaction.response.send_message(
        channel_setup_text(interaction.guild_id), view=ChannelSetupView(), ephemeral=True)


@bot.tree.command(name="snrhub_create_channels", description="Owner: create and wire the Casey’s Diner alert channels automatically.")
async def snr_create_channels(interaction: discord.Interaction) -> None:
    """Create one destination per alert type, reusing an existing same-name channel."""
    if not await require_owner(interaction):
        return
    guild = interaction.guild
    if guild is None:
        await interaction.response.send_message("Use this command inside the Casey’s Diner Discord server.", ephemeral=True)
        return
    await interaction.response.defer(ephemeral=True)
    names = {
        "announcements": "snr-announcements",
        "new_accounts": "snr-new-accounts",
        "active_orders": "snr-active-deliveries",
        "completed_orders": "snr-completed-deliveries",
        "raffle_requests": "snr-raffle-requests",
        "customer_help": "snr-customer-help",
        "reward_requests": "snr-reward-requests",
        "reviews_issues": "snr-reviews-problems",
    }
    me = guild.me
    created = []
    for alert_type, channel_name in names.items():
        channel = discord.utils.get(guild.text_channels, name=channel_name)
        if channel is None:
            overwrites = None
            if alert_type != "announcements" and me is not None:
                overwrites = {
                    guild.default_role: discord.PermissionOverwrite(view_channel=False),
                    me: discord.PermissionOverwrite(view_channel=True, send_messages=True, embed_links=True),
                }
            channel = await guild.create_text_channel(channel_name, overwrites=overwrites,
                                                      reason="Casey’s Diner alert channel setup")
            created.append(channel.mention)
        alert_channels.configure(alert_type, channel.id, guild.id, interaction.user.id, str(interaction.user))
        if alert_type == "active_orders":
            orders.configure(channel.id, guild.id, interaction.user.id, str(interaction.user))
        elif alert_type == "new_accounts":
            accounts.configure_notifications(channel.id, guild.id, interaction.user.id, str(interaction.user))
    made = ", ".join(created) if created else "No new channels were needed; existing diner channels were reused."
    await interaction.followup.send(
        "✅ **Casey’s Diner channels are ready and linked.**\n" + made +
        "\n\nDelivery, account, raffle, reward and review alerts now route separately.",
        ephemeral=True,
    )




@bot.tree.command(name='snrhub_orders_setup', description='Owner: use this private channel for website delivery orders.')
async def orders_setup(interaction: discord.Interaction):
    if not is_owner(interaction):
        await interaction.response.send_message('Diner owners only.', ephemeral=True)
        return
    channel = interaction.channel
    if not isinstance(channel, discord.TextChannel) or (GUILD_ID and interaction.guild_id != GUILD_ID):
        await interaction.response.send_message('Use a private text channel in your configured staff server.', ephemeral=True)
        return
    permissions = channel.permissions_for(channel.guild.me)
    if channel.permissions_for(channel.guild.default_role).view_channel or not (
        permissions.view_channel and permissions.send_messages and permissions.embed_links
    ):
        await interaction.response.send_message(
            'Choose a private staff orders channel where this bot can view, send messages and embed links.',
            ephemeral=True,
        )
        return
    orders.configure(channel.id, channel.guild.id, interaction.user.id, str(interaction.user))
    await interaction.response.send_message(
        '✅ This is now the fallback website-orders channel. For fully separated alerts, run '
        '`/snrhub_channels` in each private destination channel and choose its category. '
        'Confirm payments only after collecting the correct amount.',
        ephemeral=True,
    )


@bot.tree.command(name='snrhub_accounts_setup', description='Owner: use this private channel for new-account alerts.')
async def accounts_setup(interaction: discord.Interaction):
    if not is_owner(interaction):
        await interaction.response.send_message('Diner owners only.', ephemeral=True)
        return
    channel = interaction.channel
    if not isinstance(channel, discord.TextChannel) or (GUILD_ID and interaction.guild_id != GUILD_ID):
        await interaction.response.send_message(
            'Use this command inside a private New Accounts Created text channel in your configured staff server.',
            ephemeral=True)
        return
    permissions = channel.permissions_for(channel.guild.me)
    if channel.permissions_for(channel.guild.default_role).view_channel or not (
        permissions.view_channel and permissions.send_messages and permissions.embed_links
    ):
        await interaction.response.send_message(
            'Choose a private staff channel where this bot can view, send messages and embed links.',
            ephemeral=True)
        return
    accounts.configure_notifications(
        channel.id, channel.guild.id, interaction.user.id, str(interaction.user))
    await interaction.response.send_message(
        '✅ New-account notifications are now separated. New Casey’s Diner accounts will appear only in this channel, not Delivery Orders.',
        ephemeral=True)


@bot.tree.command(name='snrhub_accounts_pending', description='Review recent account activity and older pending requests.')
async def accounts_pending(interaction: discord.Interaction):
    await show_account_requests(interaction)






@bot.tree.command(name='snrhub_orders_pending', description='Review website delivery orders awaiting payment.')
async def orders_pending(interaction: discord.Interaction):
    await show_live_queue(interaction)


@bot.tree.command(name='snrhub_raffle', description='Open the integrated Casey’s Diner raffle centre.')
async def raffle_centre_command(interaction: discord.Interaction):
    if await require_staff(interaction):
        await interaction.response.send_message(
            embed=raffle_embed(raffles.current()), view=RaffleCentreView(), ephemeral=True)


@bot.tree.command(name="snrhub_sale", description="Record a Casey’s Diner sale using only the customer name.")
@app_commands.describe(name="Customer character name")
async def sale(interaction: discord.Interaction, name: str) -> None:
    if await require_staff(interaction):
        await send_name_result(interaction, "sale", name)


@bot.tree.command(name="snrhub_customer", description="Check a customer by character name.")
@app_commands.describe(name="Customer character name")
async def customer(interaction: discord.Interaction, name: str) -> None:
    if await require_staff(interaction):
        await send_name_result(interaction, "check", name)


@bot.tree.command(name="snrhub_birdy", description="Generate a ready-to-copy Birdy post.")
async def birdy(interaction: discord.Interaction) -> None:
    if await require_staff(interaction):
        await interaction.response.send_message(
            "Choose the post you want to copy into Birdy:", view=BirdyView(), ephemeral=True
        )


@bot.tree.command(name="snrhub_report", description="Show a full Casey’s Diner sales report.")
@app_commands.choices(period=[
    app_commands.Choice(name="Today (UK time)", value=-1),
    app_commands.Choice(name="Last 7 days", value=7),
    app_commands.Choice(name="Last 30 days", value=30),
    app_commands.Choice(name="All time", value=0),
])
async def report(interaction: discord.Interaction, period: app_commands.Choice[int]) -> None:
    if not await require_staff(interaction):
        return
    stats = db.report(today=period.value == -1, days=period.value if period.value > 0 else None)
    await interaction.response.send_message(
        embed=finance_embed(stats, f"💷 CASEY’S DINER FINANCE — {period.name.upper()}"),
        ephemeral=True,
    )


@bot.tree.command(name="snrhub_ratings", description="Show verified weekly or monthly staff ratings.")
@app_commands.choices(period=[
    app_commands.Choice(name="This week — last 7 days", value=7),
    app_commands.Choice(name="This month — last 30 days", value=30),
])
async def ratings(interaction: discord.Interaction, period: app_commands.Choice[int]) -> None:
    if not await require_staff(interaction):
        return
    await interaction.response.send_message(
        embed=review_leaderboard_embed(interaction.guild_id, period.value), ephemeral=True)


async def main() -> None:
    if not TOKEN:
        raise RuntimeError("DISCORD_TOKEN is missing. Add it to your environment variables.")
    server = start_web_server(db, PORT)
    print(f"Casey’s Diner Members website listening on port {PORT}")
    try:
        await bot.start(TOKEN)
    finally:
        server.shutdown()
        server.server_close()


if __name__ == "__main__":
    asyncio.run(main())
