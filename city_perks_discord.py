"""Owner controls for City Perks inside the staff hub."""
from urllib.parse import urlencode

import discord


def summary(store):
    offers = store.list()
    embed = discord.Embed(title="Casey’s City Perks", colour=0xBD9660)
    if not offers:
        embed.description = "No campaigns yet. Create a draft when you have your first partner."
        return embed
    embed.description = "Share the partner link or QR from the website dashboard. Visits are page opens."
    for offer in offers[:12]:
        embed.add_field(name=f'{offer["code"]} · {offer["state"].title()}',
                        value=f'{offer["name"]} · £{offer["amount"]:,} off £{offer["minimum"]:,}+\n'
                              f'{offer["visits"]:,} visits · {offer["first_orders"]:,} first paid · '
                              f'{offer["repeat_customers"]:,} returned online', inline=False)
    if len(offers) > 12:
        embed.set_footer(text="All campaigns and their QR downloads are on the website dashboard.")
    return embed


class CampaignEdit(discord.ui.Modal):
    code = discord.ui.TextInput(label="Campaign code", placeholder="CP-MECHANIC", max_length=20)
    business = discord.ui.TextInput(label="Partner business name", max_length=60)
    category = discord.ui.TextInput(label="Category", placeholder="Mechanic, Pawn Shop, Nightclub or Other", max_length=25)
    amount = discord.ui.TextInput(label="Discount in whole pounds", max_length=6, placeholder="100")
    minimum = discord.ui.TextInput(label="Minimum food subtotal in whole pounds", max_length=7, placeholder="500")

    def __init__(self, panel, create):
        super().__init__(title="Create partner draft" if create else "Edit a partner offer")
        self.panel = panel
        self.create = create

    async def on_submit(self, interaction):
        if not await self.panel.require_owner(interaction):
            return
        try:
            code = self.panel.store.save(self.code.value, self.business.value, self.category.value,
                                         self.amount.value, self.minimum.value, create=self.create)
        except ValueError as exc:
            await interaction.response.send_message(str(exc), ephemeral=True)
            return
        await interaction.response.edit_message(
            content=f"{code} saved. Drafts can be published using Change visibility.",
            embed=summary(self.panel.store), view=self.panel,
        )


class CampaignVisibility(discord.ui.Modal, title="Change campaign visibility"):
    code = discord.ui.TextInput(label="Campaign code", placeholder="CP-MECHANIC", max_length=20)
    state = discord.ui.TextInput(label="Visibility", placeholder="live, paused, draft or archived", max_length=10)

    def __init__(self, panel):
        super().__init__()
        self.panel = panel

    async def on_submit(self, interaction):
        if not await self.panel.require_owner(interaction):
            return
        try:
            self.panel.store.set_state(self.code.value, self.state.value.strip().lower())
        except ValueError as exc:
            await interaction.response.send_message(str(exc), ephemeral=True)
            return
        await interaction.response.edit_message(content=None, embed=summary(self.panel.store), view=self.panel)


class CityPerksView(discord.ui.View):
    def __init__(self, store, origin, require_owner):
        super().__init__(timeout=300)
        self.store = store
        self.origin = origin
        self.require_owner = require_owner

    @discord.ui.button(label="Create draft", style=discord.ButtonStyle.success)
    async def create(self, interaction, button):
        if await self.require_owner(interaction):
            await interaction.response.send_modal(CampaignEdit(self, True))

    @discord.ui.button(label="Edit offer", style=discord.ButtonStyle.secondary)
    async def edit(self, interaction, button):
        if await self.require_owner(interaction):
            await interaction.response.send_modal(CampaignEdit(self, False))

    @discord.ui.button(label="Change visibility", style=discord.ButtonStyle.secondary)
    async def visibility(self, interaction, button):
        if await self.require_owner(interaction):
            await interaction.response.send_modal(CampaignVisibility(self))

    @discord.ui.button(label="Open website dashboard", style=discord.ButtonStyle.primary)
    async def dashboard(self, interaction, button):
        if await self.require_owner(interaction):
            key = self.store.issue_access(interaction.user.id)
            url = f"{self.origin}/perks/manage?{urlencode({'key': key})}"
            view = discord.ui.View()
            view.add_item(discord.ui.Button(label="Manage City Perks", url=url))
            await interaction.response.send_message("This private link expires in five minutes and works once.",
                                                    view=view, ephemeral=True)

    @discord.ui.button(label="Refresh stats", style=discord.ButtonStyle.secondary)
    async def refresh(self, interaction, button):
        if await self.require_owner(interaction):
            await interaction.response.edit_message(content=None, embed=summary(self.store), view=self)
