"""Customer and owner pages for City Perks."""
from html import escape

from city_perks import CATEGORIES


def campaign_card(offer):
    return f'''<article class="perk-campaign">
      <p class="label">{escape(offer["category"])}</p>
      <h2>{escape(offer["name"])}</h2>
      <p><strong>£{offer["amount"]:,} off</strong> your first paid order with a
      food subtotal of £{offer["minimum"]:,} or more.</p>
      <a class="back" href="/perks/{offer["code"]}">View offer</a>
    </article>'''


def directory(offers):
    cards = "".join(campaign_card(offer) for offer in offers)
    return f'''<section class="card perks">
      <h1>Casey’s City Perks</h1>
      <p>First-order offers from Casey’s Diner and local businesses in Unmatched.</p>
      <div class="perk-grid">{cards or '<p class="notice">There are no live partner offers right now.</p>'}</div>
      <a class="back" href="/menu">View meal deals</a>
    </section>'''


def offer_page(offer):
    code = offer["code"]
    return f'''<section class="card perks">
      <p class="label">Casey’s City Perks · {escape(offer["category"])}</p>
      <h1>Casey’s × {escape(offer["name"])}</h1>
      <p class="perk-amount">£{offer["amount"]:,} off your first order</p>
      <p>Spend £{offer["minimum"]:,} or more on food for pickup or delivery.
        Available on an individual first purchase. Use this offer on its own.</p>
      <p>Checkout code <strong>{code}</strong></p>
      <div class="rush-actions"><a class="back" href="/perks/{code}/start">Use offer</a>
      <a class="back secondary" href="/menu">View meal deals</a>
      <a href="/perks">All City Perks</a></div>
    </section>'''


def campaign_fields(offer=None):
    values = dict(offer) if offer else {}
    options = "".join(
        f'<option {"selected" if category == values.get("category") else ""}>{category}</option>'
        for category in CATEGORIES
    )
    code = values.get("code", "")
    return f'''<div class="perk-fields">
      <label>Partner name <input name="name" required minlength="2" maxlength="60" value="{escape(values.get("name", ""))}"></label>
      <label>Category <select name="category">{options}</select></label>
      <label>Campaign code <input name="code" required maxlength="20" pattern="CP-[A-Z0-9][A-Z0-9-]{{1,16}}" value="{code}" placeholder="CP-MECHANIC" {"readonly" if code else ""}></label>
      <label>Discount (£) <input name="amount" required type="number" min="1" max="999999" value="{values.get("amount", "")}"></label>
      <label>Minimum food subtotal (£) <input name="minimum" required type="number" min="2" max="1000000" value="{values.get("minimum", "")}"></label>
    </div>'''


def dashboard(offers, token, origin, message=""):
    hidden = f'<input type="hidden" name="token" value="{escape(token)}">'
    cards = []
    for offer in offers:
        code = offer["code"]
        actions = (("live", "Publish"), ("paused", "Pause"), ("archived", "Remove from website"))
        buttons = "".join(
            f'<button class="secondary" name="state" value="{state}">{label}</button>'
            for state, label in actions
            if state != offer["state"] and (offer["state"] != "archived" or state == "live")
        )
        cards.append(f'''<article class="perk-campaign">
          <p class="label">{offer["state"].capitalize()} · {escape(offer["category"])}</p>
          <h2>{escape(offer["name"])}</h2>
          <p>{offer["visits"]:,} offer page visits · {offer["first_orders"]:,} first paid orders ·
            {offer["repeat_customers"]:,} customers with a repeat web order</p>
          <label>Share link <input readonly value="{escape(origin)}/perks/{code}"></label>
          <p><a href="/perks/{code}/qr.png" download="{code}.png">Download partner QR</a></p>
          <details><summary>Edit offer</summary>
          <form method="post" action="/perks/manage/edit">{hidden}{campaign_fields(offer)}
            <button type="submit">Save changes</button></form></details>
          <form method="post" class="rush-actions" action="/perks/manage/state">{hidden}
            <input type="hidden" name="code" value="{code}">{buttons}</form>
        </article>''')
    notice = f'<p class="notice" role="status">{escape(message)}</p>' if message else ""
    return f'''<section class="card perks">
      <p class="label">Casey’s Diner · Owner tools</p>
      <h1>Manage City Perks</h1>
      <p>Create a draft, download its QR and publish the offer when your partner is ready.</p>
      {notice}
      <details class="perk-campaign" {"open" if not cards else ""}><summary>Create a campaign</summary>
        <form method="post" action="/perks/manage/create">{hidden}{campaign_fields()}
          <button type="submit">Create draft</button></form>
      </details>
      <div class="perk-grid">{"".join(cards)}</div>
      <form method="post" action="/perks/manage/logout">{hidden}<button class="secondary">End owner session</button></form>
    </section>'''
