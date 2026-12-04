"""Customer and owner pages for City Perks."""
from html import escape

from city_perks import CATEGORIES, DEFAULT_CLAIMS, FIXED, FLYER_ONLY_CODE, FLYER_REQUIRED, FREE_MEAL, MAX_FREE_MEAL, use_policy


def headline(offer):
    amount = offer["amount"]
    is_first = offer["first_order_only"]
    if offer["kind"] == FREE_MEAL:
        return f'{"First meal free" if is_first else "Free meal deal"} up to £{amount:,}'
    return f'£{amount:,} off {"your first order" if is_first else "a qualifying order"}'


def brand_art(offer, css_class):
    if offer["partner_package"] != "premium":
        return ""
    if offer["has_brand_art"]:
        source = f'/perks/{offer["code"]}/brand.webp'
        modifier = ""
    elif offer["brand_preset"] == "tuning-bar":
        source = "/tuning-bar-brand.jpg"
        modifier = " tuning-bar-art"
    else:
        return ""
    return f'<div class="{css_class}{modifier}" aria-hidden="true"><img src="{source}" alt=""></div>'


def partner_spotlight(offer):
    if offer["partner_package"] != "premium":
        return ""
    fields = [escape(offer["brand_description"])] if offer["brand_description"] else []
    if offer["partner_service"]:
        fields.append(f'<strong>{escape(offer["partner_service"])}</strong> · Postal {escape(offer["partner_postal"])}')
    if offer["partner_contact"]:
        fields.append(f'Book with {escape(offer["partner_contact"])} and mention <strong>CASEYS</strong>.')
    details = "".join(f"<p>{field}</p>" for field in fields)
    return f'''<aside class="perk-spotlight">
      <p class="label">Partner spotlight</p>
      <h2>{escape(offer["name"])}</h2>{details}
    </aside>'''


def campaign_card(offer):
    name = escape(offer["name"])
    if offer["partner_package"] != "premium":
        return f'<article class="perk-campaign perk-standard"><h2>{name}</h2></article>'
    art = brand_art(offer, "perk-brand-art")
    description = escape(offer["brand_description"])
    return f'''<article class="perk-campaign perk-branded">
      {art}<div class="perk-brand-copy">
        <p class="label">{escape(offer["category"])}</p>
        <h2>{name}</h2>
        {f"<p>{description}</p>" if description else ""}
        <p><strong>{headline(offer)}</strong></p>
        <a class="back" href="/perks/{offer["code"]}">View offer</a>
      </div>
    </article>'''


def directory(offers):
    cards = "".join(campaign_card(offer) for offer in sorted(offers, key=lambda offer: offer["partner_package"] != "premium"))
    return f'''<section class="card perks">
      <h1>Casey’s City Perks</h1>
      <p>Offers from Casey’s Diner and local businesses in Unmatched.</p>
      <div class="perk-grid">{cards or '<p class="notice">There are no live partner offers right now.</p>'}</div>
      <a class="back" href="/menu">View meal deals</a>
    </section>'''


def offer_page(offer, *, unlocked=False, signed_in=False, scan_notice=""):
    code = offer["code"]
    locked = code == FLYER_ONLY_CODE and not unlocked
    if offer["kind"] == FREE_MEAL:
        terms = ("One eligible meal deal per qualifying order. We take the highest-priced eligible meal off your basket. "
                 "Click & Collect is free. Delivery and extra meals are charged normally.")
    else:
        terms = f'Spend £{offer["minimum"]:,} or more on food for pickup or delivery.'
    left = max(0, offer["claim_limit"] - offer["claimed"]) if offer["claim_limit"] is not None else None
    availability = ""
    if left is not None:
        availability = f'<p role="status">{left:,} claims available</p>' if left else '<p class="notice">All claims are currently taken.</p>'
    claim = ""
    if left != 0:
        claim = ('<button type="button" class="secondary" disabled>Use offer</button>' if locked
                 else f'<a class="back" href="/perks/{code}/start">Use offer</a>')
    access_notice = (f'<p class="notice">{FLYER_REQUIRED}</p>' if locked
                     else f'<p>Checkout code <strong>{code}</strong></p>')
    perk_query = "" if locked or left == 0 else f"?perk={code}"
    home_url = "/account" if signed_in else f"/home{perk_query}"
    signup_url = f"/login?tab=register&amp;perk={code}" if perk_query else "/login?tab=register"
    account_links = ("" if signed_in else f'<a class="back secondary" href="/login{perk_query}">Log in</a>'
                     f'<a class="back secondary" href="{signup_url}">Sign up</a>')
    scan_feedback = f'<p class="notice" role="status">{escape(scan_notice)}</p>' if scan_notice else ""
    art = brand_art(offer, "perk-brand-art")
    return f'''<section class="card perks">
      <nav class="rush-actions" aria-label="Casey’s Diner">
        <a class="back secondary" href="{home_url}">Home</a>{account_links}
      </nav>
      {f'<div class="perk-brand-banner">{art}</div>' if art else ""}
      <p class="label">Casey’s City Perks · {escape(offer["category"])}</p>
      <h1>Casey’s × {escape(offer["name"])}</h1>
      <p class="perk-amount">{headline(offer)}</p>
      <p>{terms} {use_policy(offer)}. Use this offer on its own.</p>{availability}
      {scan_feedback}{access_notice}
      <div class="rush-actions">{claim}
      <a class="back secondary" href="/menu{perk_query}">View meal deals</a>
      <a href="/perks">All City Perks</a></div>
      {partner_spotlight(offer)}
    </section>'''


def campaign_fields(offer=None, kind=FIXED):
    values = dict(offer) if offer else {}
    options = "".join(
        f'<option {"selected" if category == values.get("category") else ""}>{category}</option>'
        for category in CATEGORIES
    )
    code = values.get("code", "")
    kind = values.get("kind", kind)
    if kind == FREE_MEAL:
        pricing = f'''<label>Maximum free meal value (£)
          <input name="amount" required type="number" min="1" max="{MAX_FREE_MEAL}" value="{values.get("amount", MAX_FREE_MEAL)}"></label>
          <label>Claim limit <input name="claim_limit" required type="number" min="1" max="1000"
          value="{values.get("claim_limit", DEFAULT_CLAIMS)}"></label>'''
    else:
        pricing = f'''<label>Discount (£) <input name="amount" required type="number" min="1" max="999999" value="{values.get("amount", "")}"></label>
          <label>Minimum food subtotal (£) <input name="minimum" required type="number" min="2" max="1000000" value="{values.get("minimum", "")}"></label>'''

    return f'''<div class="perk-fields">
      <label>Partner name <input name="name" required minlength="2" maxlength="60" value="{escape(values.get("name", ""))}"></label>
      <label>Category <select name="category">{options}</select></label>
      <label>Campaign code <input name="code" required maxlength="20" pattern="CP-[A-Z0-9][A-Z0-9-]{{1,16}}" value="{code}" placeholder="CP-MECHANIC" {"readonly" if code else ""}></label>
      <input type="hidden" name="kind" value="{kind}">{pricing}
    </div>'''


def dashboard(offers, token, origin, message=""):
    hidden = f'<input type="hidden" name="token" value="{escape(token)}">'
    cards = []
    for offer in offers:
        code = offer["code"]
        flyer_note = (f'<p class="notice">{FLYER_REQUIRED} Re-download and print the flyer to use the private QR. '
                      'The share link and Birdy image open the public offer page.</p>' if code == FLYER_ONLY_CODE else "")
        actions = (("live", "Publish"), ("paused", "Pause"), ("archived", "Remove from website"))
        buttons = "".join(
            f'<button class="secondary" name="state" value="{state}">{label}</button>'
            for state, label in actions
            if state != offer["state"] and (offer["state"] != "archived" or state == "live")
        )
        stats = (f'{offer["free_completed"]:,} free meals completed' if offer["kind"] == FREE_MEAL
                 else f'{offer["paid_redemptions"]:,} paid redemptions')
        cap = offer["claim_limit"]
        reserved = f'{offer["claimed"]:,}/{cap:,} used or reserved' if cap is not None else "No total cap"
        policy = use_policy(offer)
        ad = (f'{headline(offer)} at Casey’s Diner through {offer["name"]}. {policy}. '
              + (f'£{offer["minimum"]:,} minimum food subtotal. ' if offer["kind"] == FIXED else "")
              + (f'{cap:,} total claims. ' if cap is not None else "")
              + (f'{FLYER_REQUIRED} ' if code == FLYER_ONLY_CODE else "")
              + f'{origin}/perks/{code}')
        reciprocal_ad = (f'{offer["name"]} · {offer["partner_service"]}. Postal {offer["partner_postal"]}. '
                         f'Book with {offer["partner_contact"]} and mention CASEYS.')
        reciprocal_copy = (f'<p><label>Partner promotion copy<textarea readonly>{escape(reciprocal_ad)}</textarea></label></p>'
                           if offer["partner_service"] else "")
        cards.append(f'''<article class="perk-campaign">
          <p class="label">{offer["state"].capitalize()} · {escape(offer["category"])}</p>
          <h2>{escape(offer["name"])}</h2>
          <p>{offer["visits"]:,} offer page visits · {stats} ·
            {offer["repeat_customers"]:,} customers returned for a paid order without City Perks</p>
          <p>{offer["partner_jobs"]:,} jobs confirmed by the partner</p>
          <p>{policy} · {reserved}</p>
          {flyer_note}
          <label>Share link <input readonly value="{escape(origin)}/perks/{code}"></label>
          <div class="rush-actions"><a href="/perks/{code}/qr.png" download="{code}-QR.png">Download QR</a>
          <button type="button" class="secondary" data-perk-flyer="/perks/{code}/flyer.svg" data-filename="{code}-Print-Flyer.png">Download print flyer · 1920 × 1080</button>
          <button type="button" class="secondary" data-perk-flyer="/perks/{code}/birdy.svg" data-filename="{code}-Birdy.png">Download Birdy PNG · 1920 × 1080</button>
          <span role="status"></span></div>
          <details><summary>Birdy copy</summary><p><label>Free meal or discount announcement
          <textarea readonly>{escape(ad)}</textarea></label></p>{reciprocal_copy}</details>
          <details><summary>Website package · {offer["partner_package"].capitalize()}</summary>
          <form method="post" enctype="multipart/form-data" action="/perks/manage/branding">{hidden}
            <input type="hidden" name="code" value="{code}">
            <div class="perk-fields">
              <label>Website package <select name="package">
                <option value="standard" {"selected" if offer["partner_package"] == "standard" else ""}>Standard · Name in City Perks</option>
                <option value="premium" {"selected" if offer["partner_package"] == "premium" else ""}>Premium · Artwork, services and offer</option>
              </select></label>
              <label>Premium artwork <input type="file" name="art" accept="image/jpeg,image/png,image/webp"></label>
            </div>
            <label>What the business offers <textarea name="description" maxlength="400">{escape(offer["brand_description"])}</textarea></label>
            <label><input type="checkbox" name="remove_art" value="1"> Remove the current artwork</label>
            <p>Use a JPG, PNG or WebP up to 4 MB. Premium uses your existing live campaign and booking details.</p>
            <button type="submit">Save website package</button>
          </form></details>
          <details><summary>Partner promotion and paid jobs</summary>
          <form method="post" action="/perks/manage/partner">{hidden}
            <input type="hidden" name="code" value="{code}">
            <p>These details appear on the live offer page. Record paid jobs the partner confirms from customers who mention CASEYS.</p>
            <div class="perk-fields">
              <label>Service to promote<input name="service" maxlength="80" value="{escape(offer["partner_service"])}"></label>
              <label>In-city postal<input name="postal" maxlength="30" value="{escape(offer["partner_postal"])}"></label>
              <label>Public in-city booking contact<input name="contact" maxlength="100" value="{escape(offer["partner_contact"])}"></label>
              <label>Partner-confirmed paid jobs<input name="jobs" type="number" min="0" max="1000000" value="{offer["partner_jobs"]}"></label>
            </div><button type="submit">Save partner promotion</button>
          </form></details>
          <details><summary>Usage limits</summary>
          <form method="post" action="/perks/manage/limits">{hidden}<input type="hidden" name="code" value="{code}">
            <div class="perk-fields">
              <label>Who can use this code?
                <select name="audience">
                  <option value="first" {"selected" if offer["first_order_only"] else ""}>First Casey’s order only</option>
                  <option value="all" {"" if offer["first_order_only"] else "selected"}>New and returning customers</option>
                </select>
              </label>
              <label>Uses per account<input name="per_customer" type="number" min="1" max="1000000"
                value="{offer["uses_per_customer"]}"></label>
              <label>Total campaign cap<input name="total" type="number" min="1"
                max="{1000 if offer["kind"] == FREE_MEAL else 1000000}" value="{cap if cap is not None else ''}"
                {"required" if offer["kind"] == FREE_MEAL else 'placeholder="Blank means no total cap"'}></label>
            </div>
            <p>First-order offers allow one use per account. Open orders reserve a use and cancellations release it.
              Past completed redemptions count towards the limits.</p>
            <button type="submit">Save usage limits</button>
          </form></details>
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
      <details class="perk-campaign" {"open" if not cards else ""}><summary>Create a free first-meal offer</summary>
        <form method="post" action="/perks/manage/create">{hidden}{campaign_fields(kind=FREE_MEAL)}
          <button type="submit">Create free-meal draft</button></form>
      </details>
      <details class="perk-campaign"><summary>Create a fixed discount offer</summary>
        <form method="post" action="/perks/manage/create">{hidden}{campaign_fields()}
          <button type="submit">Create draft</button></form>
      </details>
      <div class="perk-grid">{"".join(cards)}</div>
      <form method="post" action="/perks/manage/logout">{hidden}<button class="secondary">End owner session</button></form>
    </section><script src="/perk-flyer.js" defer></script>'''
