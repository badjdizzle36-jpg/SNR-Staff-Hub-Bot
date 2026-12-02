"""Order With Friends controls rendered for the signed-in account."""
from html import escape

from daily_bonus import reward_label as bonus_label
from group_orders import MAX_MEMBERS
from snr_core import DEALS


def _button(action, label, css=""):
    return f'<button class="{css}" name="group_action" value="{action}">{label}</button>'


def _form(token, group_id, content, css=""):
    return (f'<form class="{css}" method="post" action="/group-order">'
            f'<input type="hidden" name="group_token" value="{escape(token, quote=True)}">'
            f'<input type="hidden" name="group_id" value="{group_id}">{content}</form>')


def vehicle_bay_picker(selected=None, *, checkin=False):
    spots = ((1, "Bay 1", "Outside the diner"), (2, "Bay 2", "Outside the diner"))
    if not checkin:
        spots = (("", "Inside", "Collect at the counter"), *spots)
    choices = "".join(
        f'<label><input type="radio" name="pickup_bay" value="{bay}"'
        f'{" checked" if bay == (selected or "") else ""}><span><strong>{name}</strong><small>{caption}</small></span></label>'
        for bay, name, caption in spots
    )
    legend = "Where are you parked?" if checkin else "Where should we meet you?"
    return f'<fieldset class="bay-picker"><legend>{legend}</legend><div class="bay-choices">{choices}</div></fieldset>'


def render_groups(groups, owner, token, delivery_open, delivery_fee, offer=None):
    invitations = [g for g in groups if g["my_state"] == "invited"]
    drafts = [g for g in groups if g["status"] == "draft" and g["my_state"] != "invited"]
    recent = [g for g in groups if g["status"] == "submitted"]
    cards = []
    for group in invitations:
        cards.append(f'<article class="friends-card"><h3>{escape(group["host_name"])} invited you</h3>'
                     + _form(token, group["id"], _button("join", "Join order") +
                             _button("decline", "Decline", "secondary"), "friends-actions") + '</article>')
    for group in drafts:
        cards.append(_draft(group, owner, token, delivery_open, delivery_fee, offer))
    if not any(g["host"] == owner for g in drafts):
        buttons = _button("start", "Start a group order")
        if any(g["host"] == owner for g in recent):
            buttons += _button("repeat", "Invite the same group", "secondary")
        cards.append(_form(token, "", buttons, "friends-actions"))
    if recent:
        statuses = {"pending": "Awaiting staff", "accepted": "Preparing",
                    "on_way": "On the way", "arrived": "Driver arrived",
                    "ready_for_pickup": "Ready for collection", "processing": "Confirming payment",
                    "paid": "Paid", "cancelled": "Cancelled", "wasted_journey": "Delivery unsuccessful"}
        rows = "".join(f'<li><strong>Order #{g["order_id"]}</strong> · {escape(g["host_name"])} · '
                       f'{statuses.get(g["order_status"], "Submitted")} · £{g["order_price"]:,}</li>'
                       for g in recent[:5])
        cards.append(f'<details class="friends-card"><summary>Recent group orders</summary><ul>{rows}</ul></details>')
    return "".join(cards)


def _draft(group, owner, token, delivery_open, delivery_fee, offer):
    group_id = group["id"]
    members = group["members"]
    current = next(m for m in members if m["customer_key"] == owner)
    host = group["host"] == owner
    joined = [m for m in members if m["state"] in ("joined", "ready")]
    ready = [m for m in joined if m["state"] == "ready"]
    subtotal = sum(m["total"] for m in joined)
    fries = sum(bool(m["basket"]) for m in joined) >= 3
    rows = []
    for member in members:
        if member["state"] == "declined":
            continue
        state = {"invited": "Invited", "joined": "Choosing", "ready": "Ready"}[member["state"]]
        basket = ", ".join(f"{qty} × {DEALS[key].name}" for key, qty in member["basket"].items())
        rows.append(f'<li><span><strong>{escape(member["display_name"])}</strong>'
                    f'<small>{escape(basket)}</small></span><span>{state}'
                    f'<small>£{member["total"]:,}</small></span></li>')
    qty = "".join(f'<label>{escape(deal.name)} <span>£{deal.price:,}</span>'
                  f'<input type="number" name="group_qty_{key}" value="{current["basket"].get(key, 0)}"'
                  f' min="0" max="10" step="1" inputmode="numeric"></label>' for key, deal in DEALS.items())
    cart = _form(token, group_id, '<div class="friends-quantities">' + qty + '</div>'
                 + '<div class="friends-actions">' + _button("save", "Save basket", "secondary")
                 + _button("ready", "I’m ready") + '</div>', "friends-basket")
    controls = ""
    if host:
        if len(members) < MAX_MEMBERS:
            controls += _form(token, group_id, f'''<div class="friend-picker">
                <label for="friend-{group_id}">Friend’s Casey’s username</label>
                <input id="friend-{group_id}" name="friend" maxlength="60" required autocomplete="off"
                    placeholder="Type part of their name" role="combobox" aria-autocomplete="list"
                    aria-expanded="false" aria-controls="friend-options-{group_id}">
                <input type="hidden" name="friend_key">
                <div id="friend-options-{group_id}" class="friend-options" role="listbox"
                    aria-label="Matching Casey’s accounts" hidden></div>
                <small class="friend-search-status" role="status"></small>
                </div>''' + _button("invite", "Send invite"), "friends-invite")
        if len(ready) == len(joined) and len(ready) >= 2:
            mode = '<label>Fulfilment<select name="fulfillment_type"><option value="pickup">Click &amp; Collect</option>'
            if delivery_open:
                mode += f'<option value="delivery">Delivery · £{delivery_fee:,} fee</option>'
            mode += '</select></label>'
            location = '<label>Postal or location (delivery only)<input name="postal" maxlength="80"></label>' if delivery_open else ''
            bonus = ""
            if (offer and offer["deal_key"] == "group" and offer["state"] == "open"
                    and len(ready) >= offer["min_group_members"] and subtotal >= offer["min_group_spend"]
                    and (offer["fulfilment"] != "delivery" or delivery_open)):
                fulfilment = offer["fulfilment"]
                revision = offer["revision"]
                hidden = " hidden" if fulfilment == "delivery" else ""
                value = "" if hidden else revision
                bonus = (f'<p class="diner-bonus-checkout" data-group-bonus="{fulfilment}" data-revision="{revision}"{hidden}>'
                         f'{escape(bonus_label(offer))} for the organiser after payment.</p>'
                         f'<input type="hidden" name="bonus_offer" value="{value}">')
            controls += _form(token, group_id, mode + vehicle_bay_picker() + location + bonus + "<p>The host pays the full total. Only people who joined and marked Ready are included.</p>" + _button("checkout", "Place group order"), "friends-checkout")
        controls += _form(token, group_id, _button("close", "Close group", "secondary"), "friends-actions")
    else:
        controls = _form(token, group_id, _button("decline", "Leave group", "secondary"), "friends-actions")
    reward = "Shared fries unlocked" if fries else "Meals from three people unlock shared fries"
    return (f'<article class="friends-card"><header><h3>{escape(group["host_name"])}’s group</h3>'
            f'<span>{len(ready)} / {len(joined)} ready</span></header>'
            f'<ul class="friends-members">{"".join(rows)}</ul><p class="friends-total">Food subtotal <strong>£{subtotal:,}</strong></p>'
            f'<p class="friends-reward">{reward}</p>{cart}{controls}</article>')
