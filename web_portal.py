from __future__ import annotations

import hashlib
import hmac
import html
import json
import os
import re
import secrets
import time
from collections import defaultdict, deque
from datetime import date, datetime
from email import policy
from email.parser import BytesParser
from http.cookies import SimpleCookie
from io import BytesIO
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread
from urllib.parse import parse_qs, urlparse
from zoneinfo import ZoneInfo

import qrcode
from PIL import Image, ImageOps, UnidentifiedImageError

from city_perks import FIXED, FLYER_ONLY_CODE, FREE_MEAL, campaign_code
from city_perks_flyer import flyer
import city_perks_portal
import diner_pass
from crew import MODES as CREW_MODES
from daily_bonus import DAYS as BONUS_DAYS, requirement as bonus_requirement, reward_label as bonus_label
from kitchen_rush import KitchenRush, DURATION, FOOD, TARGET
from group_orders import GroupOrders, packing_list
from group_portal import render_groups, vehicle_bay_picker

from customer_accounts import Accounts, SECURITY_QUESTIONS, MIN_PASSWORD_LENGTH
from customer_services import ACTION_LABELS, CustomerServices
from delivery_orders import DeliveryStore, NO_STAFF_MESSAGE
from staff_shifts import StaffShifts
from reward_claims import ClaimStore
from raffles import RaffleStore, is_quad_raffle, quad_entry_deadline, raffle_entry_status
from snr_core import DEALS, VIP_LEVELS, SNRDatabase, normalize_name

LONDON = ZoneInfo("Europe/London")
MAX_REQUESTS_PER_MINUTE = 15
WEBSITE_URL = os.getenv("WEBSITE_URL", "https://worker-production-2c48.up.railway.app").rstrip("/")
ACTIVE_ORDER_STATUSES = ("accepted", "on_way", "arrived", "ready_for_pickup", "processing")
def order_progress(status: str, fulfillment: str) -> tuple[list[str], int]:
    if fulfillment == "pickup":
        steps = ["Sent", "Preparing", "Ready", "Complete"]
        stage = {"pending": 0, "accepted": 1, "ready_for_pickup": 2, "processing": 2, "paid": 3}
    elif fulfillment == "instore":
        steps = ["Sent", "Payment", "Complete"]
        stage = {"pending": 0, "accepted": 1, "processing": 1, "paid": 2}
    else:
        steps = ["Sent", "Preparing", "On the way", "Arrived", "Complete"]
        stage = {"pending": 0, "accepted": 1, "on_way": 2, "arrived": 3, "processing": 3, "paid": 4}
    return steps, stage.get(status, 0)


DINER_BRAND = """<div class="diner-brand" aria-label="Casey’s Diner"><img src="/diner-icon.png?v=brand" alt="Casey’s Diner" width="640" height="640"><p>GOOD FOOD · GREAT TIMES</p></div>"""


CHRISTMAS_MASTHEAD = """<div class="christmas-masthead">
  <div class="christmas-brand"><span>Merry Christmas from</span><strong>Casey’s Diner</strong></div>
</div>"""
CHRISTMAS_BANNERS = {
    "order": "Christmas Orders",
    "rewards": "Christmas Rewards",
    "raffle": "Christmas Raffle",
    "arcade": "Christmas Arcade",
    "visits": "Christmas Membership",
}


def christmas_tab_banner(tab, enabled):
    if not enabled:
        return ""
    return f'<h2 class="christmas-tab-banner">{CHRISTMAS_BANNERS[tab]}</h2>'


def page(title: str, content: str) -> str:
    customer_page = 'id="customer-app"' in content
    auth_page = 'class="card diner-auth"' in content
    body_class = "customer-shell" if customer_page else "diner-auth-shell" if auth_page else "diner-shell"
    brand_markup = "" if customer_page or auth_page else DINER_BRAND
    december = datetime.now(LONDON).month == 12
    if december:
        body_class += " diner-christmas"
    masthead = CHRISTMAS_MASTHEAD if december else ""
    return f'''<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><meta name="robots" content="noindex,nofollow"><title>{html.escape(title)} | Casey’s Diner</title><meta name="theme-color" content="{'#101d19' if december else '#121621'}"><link rel="icon" href="/diner-icon.png?v=brand"><link rel="apple-touch-icon" href="/diner-icon.png?v=brand"><link rel="stylesheet" href="/diner.css?v=32"></head><body class="{body_class}"><main class="wrap">{masthead}{brand_markup}{content}</main></body></html>'''


def perk_url(path: str, code: str = "", fragment: str = "") -> str:
    query = ("&" if "?" in path else "?") + "perk=" + code if code else ""
    return path + query + fragment


def menu_page(perk_code: str = "") -> str:
    deals = "".join(
        f'<article class="menu-deal"><div><h2>{html.escape(deal.name)}</h2>'
        f'<p>{html.escape(deal.item_summary)}</p></div>'
        f'<strong class="price">£{deal.price:,}</strong></article>'
        for deal in DEALS.values()
    )
    return page("Meal deals", f'''<section class="card diner-menu">
      <a class="menu-art" href="/caseys-menu.jpg" aria-label="View the full Casey’s Diner poster"><img src="/caseys-menu.jpg" alt="" width="1122" height="1402"></a>
      <h1>Meal deals</h1>{deals}<a class="back" href="{html.escape(perk_url("/login", perk_code))}">Log in to order</a>
    </section>''')


def question_options() -> str:
    return "".join(f'<option value="{key}">{html.escape(label)}</option>'
                   for key, label in SECURITY_QUESTIONS.items())


def birthday_options() -> tuple[str, str]:
    months = ''.join(f'<option value="{month}">{date(2000, month, 1).strftime("%B")}</option>'
                     for month in range(1, 13))
    days = ''.join(f'<option value="{day}">{day}</option>' for day in range(1, 32))
    return months, days


def login_page(message: str = "", selected: str = "", registering: bool = False, *, crew_enabled=True, crew_code="", partner=None) -> str:
    notice = f'<div class="notice" role="alert">{html.escape(message)}</div>' if message else ""
    questions = question_options()
    username = html.escape(selected, quote=True)
    perk_code = partner["code"] if partner else ""
    perk_field = f'<input type="hidden" name="perk" value="{perk_code}">' if partner else ""
    perk_notice = (f'<p class="notice">City Perks · {city_perks_portal.headline(partner)}. '
                   'Your offer will carry over to your order.</p>' if partner else "")
    login_url = perk_url("/login", perk_code)
    register_url = perk_url("/login?tab=register", perk_code)
    if registering:
        crew_field = (f'<label for="crew-signup">Crew Code (optional)</label><input id="crew-signup" '
                      f'name="crew_code" maxlength="8" autocapitalize="characters" autocomplete="off" '
                      f'value="{html.escape(crew_code, quote=True)}" placeholder="Code from a friend">'
                      if crew_enabled else "")
        fields = f'''<form method="post" action="/request-access">{perk_field}
          <label for="username">Username</label><input id="username" name="name" minlength="2" maxlength="60" value="{username}" autocomplete="username" placeholder="Exact character name" required>
          <label for="password">Password</label><input id="password" type="password" name="password" minlength="{MIN_PASSWORD_LENGTH}" maxlength="128" autocomplete="new-password" placeholder="At least {MIN_PASSWORD_LENGTH} characters" required>
          <label for="confirm">Confirm password</label><input id="confirm" type="password" name="confirm" minlength="{MIN_PASSWORD_LENGTH}" maxlength="128" autocomplete="new-password" required>
          <label for="question">Memorable question</label><select id="question" name="security_question" required><option value="" disabled selected>Choose a question</option>{questions}</select>
          <label for="answer">Memorable answer</label><input id="answer" type="password" name="security_answer" minlength="3" maxlength="80" autocomplete="off" required>
          {crew_field}<button type="submit">Register</button></form>'''
    else:
        fields = f'''<form method="post" action="/login">{perk_field}
          <label for="username">Username</label><input id="username" name="name" maxlength="60" value="{username}" autocomplete="username" placeholder="Enter username" required>
          <label for="password">Password</label><input id="password" type="password" name="password" maxlength="128" autocomplete="current-password" placeholder="Enter password" required>
          <button type="submit">Log in</button></form>
          <details class="diner-recovery"><summary>Forgot your password?</summary>
          <form method="post" action="/reset-password">
            <input name="name" aria-label="Username" autocomplete="username" placeholder="Exact character name" required>
            <select name="security_question" aria-label="Memorable question" required><option value="" disabled selected>Choose your memorable question</option>{questions}</select>
            <input type="password" name="security_answer" aria-label="Memorable answer" minlength="3" maxlength="80" placeholder="Memorable answer" required>
            <input type="password" name="password" aria-label="New password" minlength="{MIN_PASSWORD_LENGTH}" maxlength="128" autocomplete="new-password" placeholder="New password" required>
            <input type="password" name="confirm" aria-label="Confirm new password" minlength="{MIN_PASSWORD_LENGTH}" maxlength="128" autocomplete="new-password" placeholder="Repeat new password" required>
            <button type="submit">Reset password</button>
          </form></details>'''
    login_current = ' aria-current="page"' if not registering else ''
    register_current = ' aria-current="page"' if registering else ''
    return page("Register" if registering else "Log in", f'''
      <section class="card diner-auth">{DINER_BRAND}
        <nav class="diner-auth-tabs" aria-label="Account access">
          <a href="{html.escape(login_url)}"{login_current}>Login</a><a href="{html.escape(register_url)}"{register_current}>Register</a>
        </nav>{notice}{perk_notice}{fields}
        <a class="diner-home-link" href="{perk_url("/home", perk_code)}">← Return to home page</a>
        <p class="diner-welcome"><a href="{perk_url("/menu", perk_code)}">View meal deals</a></p>
      </section>''')


def staff_reset_page(name: str, code: str, message: str = "") -> str:
    """One-use password form created from the private owner Discord control."""
    notice = f'<div class="notice">{html.escape(message)}</div>' if message else ""
    return page("Reset Casey’s Diner Password", f'''
    <section class="card">
      <div class="label">Secure account recovery</div>
      <h1>Choose a new password</h1>
      <p>This private link is for <strong>{html.escape(name)}</strong>. It works once and expires after 24 hours.</p>
      {notice}
      <form method="post" action="/staff-reset" style="flex-direction:column">
        <input type="hidden" name="name" value="{html.escape(name, quote=True)}">
        <input type="hidden" name="code" value="{html.escape(code, quote=True)}">
        <input type="password" name="password" minlength="{MIN_PASSWORD_LENGTH}" maxlength="128" autocomplete="new-password" placeholder="Create new password ({MIN_PASSWORD_LENGTH}+ characters)" required>
        <input type="password" name="confirm" minlength="{MIN_PASSWORD_LENGTH}" maxlength="128" autocomplete="new-password" placeholder="Repeat new password" required>
        <button type="submit">Save My New Password</button>
      </form>
      <div class="notice">diner staff cannot see your new password.</div>
    </section>''')


def _sale_date(value: str) -> str:
    try:
        return datetime.fromisoformat(value).astimezone(LONDON).strftime("%d %b %Y")
    except (TypeError, ValueError):
        return "Previous visit"


def order_tracker(status: str, pickup: bool) -> str:
    steps = ([('pending', 'Placed'), ('accepted', 'Accepted'), ('ready_for_pickup', 'Ready'),
              ('processing', 'Payment'), ('paid', 'Collected')]
             if pickup else
             [('pending', 'Placed'), ('accepted', 'Accepted'), ('on_way', 'On Way'),
              ('arrived', 'Arrived'), ('paid', 'Complete')])
    progress_status = status
    if status == 'processing':
        progress_status = 'processing' if pickup else 'arrived'
    current_index = next((index for index, (key, _) in enumerate(steps) if key == progress_status), 0)
    parts = []
    for index, (key, label) in enumerate(steps):
        state = ' current' if index == current_index else (' done' if index < current_index else '')
        parts.append(f'<div class="order-step{state}" data-track-status="{key}">{label}</div>')
    return '<div class="order-progress" aria-label="Live order progress">' + ''.join(parts) + '</div>'


def rating_popup(customer: dict, orders: DeliveryStore, form_token: str) -> str:
    rows = orders.summary(customer["customer_key"], 1)
    latest = rows[0] if rows else None
    if (not latest or latest["status"] != "paid" or not latest.get("assigned_driver_id")
            or orders.review_for_order(latest["id"])):
        return ""
    pickup = (latest.get("fulfillment_type") or "delivery") == "pickup"
    subject = "in-store experience" if latest.get("fulfillment_type") == "instore" else "pickup experience" if pickup else "driver"
    staff_name = html.escape(latest["assigned_driver_name"])
    star_buttons = ''.join(
        f'<label class="star-choice"><input type="radio" name="rating" value="{score}" required><span>{score} ★</span></label>'
        for score in range(1, 6))
    issues = ''.join(f'<option value="{key}">{label}</option>' for key, label in (
        ("food_quality", "Food quality"), ("delivery_time", "Delivery time"),
        ("driver_behaviour", "Driver behaviour"), ("missing_items", "Missing items"),
        ("other", "Other")))
    support = orders.support_for_order(latest["id"])
    help_box = (f'<div class="notice">Your order problem has been sent to diner staff.</div>' if support else
                f'''<details class="compact-info"><summary>Something wrong with the order?</summary><form class="problem-form" method="post" action="/support"><input type="hidden" name="support_request_key" value="{html.escape(form_token, quote=True)}"><input type="hidden" name="order_id" value="{int(latest["id"])}"><select name="issue_type" required><option value="" disabled selected>Choose the problem</option>{issues}</select><input name="details" maxlength="250" placeholder="Tell us briefly what happened" required><button type="submit">Send Problem to Diner Staff</button></form></details>''')
    return f'''<div class="rating-overlay" id="rating-popup" role="dialog" aria-modal="true" aria-labelledby="rating-title"><div class="rating-popup"><div class="label">✅ ORDER #{int(latest["id"])} COMPLETE</div><h2 id="rating-title">How was your order?</h2><p>Rate your {subject} with <strong>{staff_name}</strong>.</p><form method="post" action="/review"><input type="hidden" name="review_request_key" value="{html.escape(form_token, quote=True)}"><input type="hidden" name="order_id" value="{int(latest["id"])}"><div class="rating-options" aria-label="Choose a rating from 1 to 5 stars">{star_buttons}</div><div class="low-rating-reason" id="low-rating-reason"><label><strong>What went wrong?</strong><select name="issue_category"><option value="" selected>Choose a reason</option>{issues}</select></label><p class="muted">A 1–2 star rating alerts diner management so we can help.</p></div><input type="text" name="comment" maxlength="250" placeholder="Optional short review" aria-label="Optional review"><button type="submit">Send My Rating</button><button class="later" id="rating-later" type="button">Maybe later</button></form>{help_box}</div></div>'''


def pass_panel(state, points, form_token):
    stamps = state["stamps"]
    tiers = state["tiers"]
    reward = diner_pass.reward_at(stamps, tiers)
    reserved = diner_pass.order_reward({"diner_pass_reward_snapshot": state["reserved_reward"],
                                        "diner_pass_stamps": state["reserved_stamps"]})
    if reserved:
        message = f'{reserved.title} is attached to order #{state["order_id"]}.'
        action = '<button type="button" data-tab-target="order">Track my order</button>'
    elif state["order_id"]:
        message = f'Order #{state["order_id"]} is in progress. Check back once staff confirm payment.'
        action = '<button type="button" data-tab-target="order">Track my order</button>'
    elif reward:
        message = f"Unlocked: {reward.title}. {reward.contents}."
        if stamps < 4:
            message += f" {4 - stamps} more to reach Visit 4."
        action = '<button type="button" data-tab-target="order" data-pass-use>Use my reward</button>'
    else:
        message = f'Your first stamp unlocks {tiers[0]["title"]}.'
        action = '<button type="button" data-tab-target="order">Start an order</button>'
    tray = "".join(
        f'<li class="{"earned" if index <= stamps else ""}"><div class="pass-food" aria-hidden="true"><span class="pass-photo" data-food="{item["artwork"]}"></span></div>'
        f'<strong>{html.escape(item["item"])}</strong><small>{"Unlocked" if index <= stamps else f"Visit {index}"}</small></li>'
        for index, item in enumerate(tiers, 1)
    )
    cost = state["point_cost"]
    exchange = ""
    if stamps < diner_pass.MAX_STAMPS and not state["order_id"] and state["exchange_available"]:
        exchange = f'''<form action="/pass-exchange" method="post">
          <input type="hidden" name="pass_token" value="{html.escape(form_token, quote=True)}">
          <input type="hidden" name="nonce" value="{secrets.token_hex(16)}">
          <input type="hidden" name="point_cost" value="{cost}">
          <button type="submit" class="secondary" data-points-cost="{cost}" {"disabled" if points < cost else ""}>Use {cost} points for 1 stamp</button>
        </form>'''
    return f'''<section id="reward-pass" class="pass-panel" data-pass-stamps="{stamps}" data-pass-order="{state["order_id"] or ""}" tabindex="-1">
      <div class="pass-heading"><div><h3>Diner Pass</h3><p>Earn one stamp per paid meal order or counter purchase.</p></div>
      <strong class="pass-count">{stamps} / 4</strong></div>
      <ol class="pass-tray" aria-label="Diner Pass rewards">{tray}</ol>
      <div class="pass-bottom"><p role="status">{html.escape(message)}</p>{action}</div>
      <div class="pass-exchange" id="reward-points"><div>
        <strong><span data-loyalty-balance>{points:,}</span> points for your Pass</strong>
        <p>Every {cost} points can be exchanged for one stamp. Unused points stay on your account.</p>
      </div>{exchange}</div>
      <details class="pass-rules"><summary>How it works</summary>
      <p>Earn one stamp per paid meal order or counter purchase, up to four. Each stamp advances you to the next visit reward.
      Use it on a paid pickup or delivery order. That order uses your tray and does not earn a stamp.
      A cancelled order releases the reward.</p></details>
    </section>'''


def pass_reward_line(order):
    reward = diner_pass.order_reward(order)
    if not reward:
        return ""
    status = {"paid": "redeemed", "cancelled": "released", "wasted_journey": "released"}.get(
        order["status"], "attached")
    return f'<p class="pass-order-note"><strong>Diner Pass {status}</strong> · {html.escape(reward.contents)}</p>'


def active_order_in(rows):
    return next((row for row in rows if row["status"] == "pending" or row["status"] in ACTIVE_ORDER_STATUSES), None)


def home_order_status(active, service_mode, fee, ordering_configured):
    if active:
        order_id = int(active["id"])
        steps, stage = order_progress(active["status"], active.get("fulfillment_type") or "delivery")
        step_labels = "".join(
            f'<span class="{"done" if index <= stage else ""}">{label}</span>'
            for index, label in enumerate(steps)
        )
        return f'''<section class="home-order" aria-labelledby="home-order-title">
          <h2 id="home-order-title">Track your order</h2>
          <p>Order #{order_id} · <strong>{steps[stage]}</strong></p>
          <div class="top-order-track" role="progressbar" aria-label="Order stage" aria-valuemin="0"
               aria-valuemax="{len(steps) - 1}" aria-valuenow="{stage}" aria-valuetext="{steps[stage]}">
            <span style="width:{round(stage / (len(steps) - 1) * 100)}%"></span>
          </div>
          <div class="top-order-steps" aria-hidden="true">{step_labels}</div>
          <button type="button" data-tab-target="order" data-order-focus>View order details</button>
        </section>'''

    if service_mode == "closed" or fee or not ordering_configured:
        if service_mode == "closed":
            message = "Casey’s Diner is closed. Check back when service reopens."
        elif fee:
            message = "Speak to diner staff about the outstanding fee on your account."
        else:
            message = "Contact Casey’s Diner to place an order while online ordering is being set up."
        return f'''<section class="home-order" aria-labelledby="home-order-title">
          <h2 id="home-order-title">Online ordering unavailable</h2><p>{message}</p>
        </section>'''

    return '<p class="staff-off-duty notice" role="status">' + NO_STAFF_MESSAGE + '</p>'


def city_perks_feature(offers):
    available = [offer for offer in offers
                 if offer["claim_limit"] is None or offer["claimed"] < offer["claim_limit"]]
    branded = next((offer for offer in offers if offer["partner_package"] == "premium"), None)
    art = ""
    intro = "Local partners · Exclusive offers"
    description = ("Discover offers from Casey’s Diner and businesses around Unmatched. "
                   "See what’s live and find out how to visit or book with our partners.")
    if branded:
        art = city_perks_portal.brand_art(branded, "city-perks-feature-art partner-feature-art")
        intro = f'Partner spotlight · {html.escape(branded["name"])}'
        if branded["brand_description"]:
            description = html.escape(branded["brand_description"])
        update = (f'Live now · {city_perks_portal.headline(branded)}'
                  if branded in available else "All claims for this offer are currently taken")
    elif available:
        count = len(available)
        update = f'{count:,} partner {"offer" if count == 1 else "offers"} live now'
    else:
        update = "Check back for the next partner offer"
    premium_class = " city-perks-feature-premium" if art else ""
    art = art or '<div class="city-perks-feature-art" aria-hidden="true"></div>'
    return f'''<a class="city-perks-feature{premium_class}" href="/perks" aria-labelledby="city-perks-feature-title">
      {art}
      <div class="city-perks-feature-copy">
        <p class="city-perks-feature-intro">{intro}</p>
        <h2 id="city-perks-feature-title">Explore City Perks</h2>
        <p class="city-perks-feature-description">{description}</p>
        <p class="city-perks-feature-live">{update}</p>
        <span class="city-perks-feature-cta">Browse City Perks <span aria-hidden="true">→</span></span>
      </div>
    </a>'''


def daily_bonus_panel(offer, upcoming, ordering_open, has_active_order, delivery_open):
    state = offer["state"]
    if state in ("hidden", "offline") or (state == "paused" and not upcoming):
        return ""
    if state == "open":
        availability = f'{offer["remaining"]} available today · One per account'
    else:
        availability = {"paused": "Today’s offer is paused.", "claimed": "You’ve already secured today’s bonus.",
                        "upcoming": f'Opens at {offer["opens"]} UK time.',
                        "ended": "Today’s offer has ended.", "sold_out": "All of today’s bonuses have been claimed."}[state]
    name = html.escape(offer["title"])
    art = (f'<div class="diner-bonus-art" data-deal="{offer["deal_key"]}" aria-hidden="true"><div class="deal-photo"></div></div>'
           if offer["state"] == "open" and offer["deal_key"] != "group" else "")
    next_line = (f'<small class="diner-bonus-next">Next · {BONUS_DAYS[upcoming["weekday"]]} · '
                 f'{html.escape(bonus_label(upcoming))}</small>' if upcoming else "")
    action = ""
    mode = offer["fulfilment"]
    if state == "open" and ordering_open and not has_active_order and (mode != "delivery" or delivery_open):
        if offer["deal_key"] == "group":
            action = '<button type="button" data-tab-target="order" data-group-focus>Order With Friends</button>'
        else:
            basket = html.escape(json.dumps({offer["deal_key"]: 1}), quote=True)
            action = (f'<button type="button" data-tab-target="order" data-quick-basket="{basket}" '
                      f'data-order-mode="{mode if mode == "delivery" else "pickup"}">Get today’s bonus</button>')
    close = "until midnight" if offer["closes"] == "24:00" else f'until {offer["closes"]} UK time'
    hours = f" · {close}" if state == "open" else ""
    return f'''<section class="diner-bonus" aria-labelledby="diner-bonus-title">
      <div class="diner-bonus-copy">
        <small>Casey’s Daily Bonus</small><h2 id="diner-bonus-title">{name}</h2>
        <strong>{html.escape(bonus_label(offer))}</strong>
        <p>{html.escape(bonus_requirement(offer))}</p>
        <p class="diner-bonus-availability">{availability}{hours}</p>
      </div>
      {art}{action}{next_line}
    </section>'''


def bonus_checkout(offer):
    if offer["state"] != "open" or offer["deal_key"] == "group":
        return ""
    return f'''<div class="diner-bonus-checkout">
      <p id="bonus-instructions">{html.escape(bonus_requirement(offer))} Today’s bonus is {html.escape(bonus_label(offer))}.</p>
      <p id="bonus-checkout" hidden>Daily Bonus · <strong>{html.escape(bonus_label(offer))}</strong> after payment.</p>
    </div><input type="hidden" name="bonus_offer" id="bonus-offer" value="" data-revision="{offer["revision"]}"
      data-deal-key="{offer["deal_key"]}" data-fulfilment="{offer["fulfilment"]}">'''


def order_bonus_line(orders, order, visible):
    if not visible:
        return ""
    claim = orders.daily_bonus.claim(order["id"])
    if not claim:
        return ""
    if order["status"] in ("cancelled", "wasted_journey"):
        state = "Released"
    elif order["status"] != "paid":
        state = "Reserved until staff confirm payment"
    elif claim["reward_kind"] in ("credit", "pickup_credit"):
        state = "Available in your vouchers unless already used"
    else:
        state = "Handed out" if claim["handed_at"] else "Ready to collect from staff in-city"
    return f'<p class="diner-bonus-checkout" data-order-bonus-record><strong>{html.escape(bonus_label(claim))}</strong> · {state}</p>'


def pickup_bay_status(order, token):
    bay = order.get("pickup_bay")
    if not bay:
        return ""
    if order.get("bay_arrived_at"):
        return f'''<section class="bay-status"><strong>Checked in · Bay {bay}</strong>
          <p>Stay in your vehicle. The team will bring your order out when it’s ready.</p></section>'''
    return f'''<section class="bay-status"><strong>Vehicle Pickup · Bay {bay}</strong>
      <p>Park in a numbered bay outside Casey’s Diner, then check in below. You can switch bays before checking in.</p>
      <form method="post" action="/pickup-checkin">
        <input type="hidden" name="checkin_token" value="{html.escape(token, quote=True)}">
        <input type="hidden" name="order_id" value="{int(order["id"])}">
        {vehicle_bay_picker(bay, checkin=True)}
        <button type="submit">I’m here</button>
      </form>
    </section>'''


def delivery_section(customer: dict, orders: DeliveryStore, shifts: StaffShifts,
                     services: CustomerServices, form_token: str, rows=None, offer=None, partner_offer=None,
                     partner_message="") -> str:
    discount_value = partner_offer["code"] if partner_offer else ""
    partner_notice = ""
    if partner_offer:
        kind = partner_offer["kind"]
        minimum = partner_offer["minimum"]
        terms = ('The highest-priced eligible meal is free. Delivery and extra meals are charged normally.'
                 if kind == FREE_MEAL else f'Applies to a food subtotal of £{minimum:,} or more.')
        if partner_message:
            feedback = f'<strong>Code saved · discount unavailable</strong><br>{html.escape(partner_message)}'
        else:
            feedback = f'<strong>City Perks code {discount_value} added</strong><br>{city_perks_portal.headline(partner_offer)}. {terms}'
        partner_notice = (
            f'<div id="perk-code-status" class="notice perk-checkout" role="status" data-perk-code="{discount_value}" '
            f'data-perk-kind="{kind}" data-perk-cap="{partner_offer["amount"]}" data-perk-minimum="{minimum}" '
            f'data-perk-eligible="{str(not partner_message).lower()}">'
            f'{feedback}<br><button type="button" class="secondary" data-clear-perk>Remove code</button></div>'
        )
    discount_description = ' aria-describedby="perk-code-status"' if partner_notice else ""
    if rows is None:
        rows = orders.summary(customer["customer_key"])
    service = orders.service_mode()
    fee = orders.outstanding_fee(customer["customer_key"])
    bonus_visible = offer["state"] != "offline" if offer else orders.daily_bonus.visible()
    active = active_order_in(rows)
    labels = {
        "pending": "Waiting for a driver to accept",
        "accepted": "Accepted — your order is being prepared",
        "on_way": "Your driver is on the way",
        "arrived": "Your driver has arrived and is waiting outside",
        "ready_for_pickup": "Your order is ready for collection at Casey’s Diner",
        "processing": "Payment is being confirmed",
        "paid": "Delivered, paid and loyalty points added",
        "cancelled": "Cancelled",
        "wasted_journey": "Wasted journey — £500 delivery fee owed",
    }
    can_reorder = not active and not fee and orders.configured()
    recent_parts = []
    for row in rows:
        pickup_row = (row.get("fulfillment_type") or "delivery") == "pickup"
        instore_row = row.get("fulfillment_type") == "instore"
        row_labels = dict(labels, paid="Served in store, paid and loyalty points added", pending="Awaiting counter payment") if instore_row else labels
        description = (f'{"💳 In Store" if instore_row else "🛍️ Pickup" if pickup_row else "🚗 Delivery"} #{row["id"]}: '
                       f'<strong class="status-{"pending" if row["status"] in ACTIVE_ORDER_STATUSES else row["status"]}">'
                       f'{row_labels.get(row["status"], row["status"])}</strong><br>'
                       f'{html.escape(row["deal_name"])} • £{int(row["price"]):,}')
        description += pass_reward_line(row) + order_bonus_line(orders, row, bonus_visible)
        reorder = ''
        if can_reorder and row["status"] == "paid" and not packing_list(orders.items(row)):
            payload = html.escape(json.dumps({item["key"]: int(item["quantity"]) for item in orders.items(row)}, separators=(",", ":")), quote=True)
            mode = html.escape(row.get("fulfillment_type") or "delivery", quote=True)
            reorder = f'<button class="secondary reorder-button" type="button" data-reorder="{payload}" data-mode="{mode}">Order Again</button>'
        review_html = ''
        support_html = ''
        if row["status"] == "paid" and row.get("assigned_driver_id"):
            review = orders.review_for_order(row["id"])
            subject = "in-store experience" if instore_row else "pickup experience" if pickup_row else "driver"
            if review:
                stars = "★" * int(review["rating"]) + "☆" * (5 - int(review["rating"]))
                comment = f'<br><small>“{html.escape(review["comment"]) }”</small>' if review.get("comment") else ''
                review_html = f'<div class="review-box reviewed">Your {subject} rating: <span class="stars">{stars}</span>{comment}</div>'
            support = orders.support_for_order(row["id"])
            if support:
                state = "resolved" if support["status"] == "resolved" else "sent to diner staff"
                support_html = f'<div class="review-box reviewed">Order problem: {state}</div>'
            else:
                support_html = f'''<details class="compact-info"><summary>Report a problem</summary><form class="problem-form" method="post" action="/support"><input type="hidden" name="support_request_key" value="{html.escape(form_token, quote=True)}"><input type="hidden" name="order_id" value="{int(row["id"])}"><select name="issue_type" required><option value="" disabled selected>Choose the problem</option><option value="food_quality">Food quality</option><option value="delivery_time">Delivery time</option><option value="driver_behaviour">Driver behaviour</option><option value="missing_items">Missing items</option><option value="other">Other</option></select><input name="details" maxlength="250" placeholder="Tell us briefly what happened" required><button type="submit">Send to Diner Staff</button></form></details>'''
        recent_parts.append(f'<div class="reorder-row"><div>{description}{review_html}{support_html}</div>{reorder}</div>')
    recent = ''.join(recent_parts)
    if active:
        estimate = orders.order_estimate(active["id"])
        pickup = (active.get("fulfillment_type") or "delivery") == "pickup"
        instore = active.get("fulfillment_type") == "instore"
        if instore:
            labels = dict(labels, pending="Sent to counter — awaiting payment", paid="Payment confirmed")
        handler_label = "Counter staff" if instore else "Handling staff" if pickup else "Driver"
        driver = (f'<br>{handler_label}: <strong>{html.escape(active["assigned_driver_name"])}</strong>'
                  if active.get("assigned_driver_name") else "")
        note = f'<br>Your note: {html.escape(active["notes"])}' if active.get("notes") else ""
        subtotal = int(active.get("subtotal") or active["price"])
        delivery_fee = int(active.get("delivery_fee") or 0)
        discount = int(active.get("discount_amount") or 0)
        birthday_discount = int(active.get("birthday_discount") or 0)
        voucher_discount = int(active.get("voucher_discount") or 0)
        charge_label = "In-store charge" if instore else "Pickup charge" if pickup else "Delivery"
        discount_line = (f'<br>Discount ({html.escape(active.get("discount_code") or "code")}): '
                         f'<strong>−£{discount:,}</strong>' if discount else "")
        birthday_line = (f'<br>🎂 Birthday reward: <strong>−£{birthday_discount:,}</strong>'
                         if birthday_discount else "")
        voucher_line = (f'<br>🎫 Voucher ({html.escape(active.get("voucher_code") or "reward")}): '
                        f'<strong>−£{voucher_discount:,}</strong>' if active.get("voucher_code") else "")
        group_packing = packing_list(orders.items(active))
        group_note = ""
        if group_packing:
            grouped = "".join(f'<li><strong>{html.escape(person["name"])}</strong> · '
                              f'{html.escape(", ".join(person["meals"]))}</li>' for person in group_packing)
            fries = "<p>Includes free fries to share.</p>" if len(group_packing) >= 3 else ""
            group_note = f"<ul>{grouped}</ul>{fries}"
        if active.get("pickup_bay") and active["status"] == "ready_for_pickup":
            labels["ready_for_pickup"] = "Your order is ready for vehicle pickup"
        order_form = (
            f'<div class="notice order-status" data-order-id="{active["id"]}" data-order-status="{active["status"]}" data-pickup-bay="{active["pickup_bay"] or ""}">'
            f'<strong>Order #{active["id"]}: {labels[active["status"]]}</strong><br>'
            f'<div class="review-box" id="live-estimate"><strong>🕒 {html.escape(estimate["eta_text"])}</strong></div>'
            f'{"<p>Show your name and order number to staff, then pay at the counter.</p>" if instore else order_tracker(active["status"], pickup)}'
            f'{html.escape(active["deal_name"])}<br>Food subtotal: £{subtotal:,}'
            f'{discount_line}{birthday_line}{voucher_line}<br>{charge_label}: {"FREE" if delivery_fee == 0 else f"£{delivery_fee:,}"}'
            f'<br><strong>Total owed: £{int(active["price"]):,}</strong><br>'
            f'{"At the Casey’s Diner counter" if instore else "" if active.get("pickup_bay") else "Collection: Casey’s Diner" if pickup else "Delivery location: " + html.escape(active["postal"])}'
            f'{pickup_bay_status(active, form_token)}{driver}{note}{group_note}{pass_reward_line(active)}{order_bonus_line(orders, active, bonus_visible)}</div><div id="status-toast" role="status"></div><script src="/delivery.js" defer></script>'
        )
    elif fee:
        order_form = f'''<div class="debt-warning"><strong>⚠️ £{int(fee["amount"]):,} OWED</strong><br>Wasted Journey fee from delivery order #{int(fee["order_id"])}.<br><br>New deliveries are unavailable until diner staff mark this fee as paid or waived.</div>'''
    else:
        choices = "".join(
            f'''<article class="deal-box" data-deal="{deal.key}">
              <div class="deal-art" aria-hidden="true"><div class="deal-photo"></div></div>
              <div class="deal-details">
                <h3>{html.escape(deal.name)}</h3>
                <p>{html.escape(deal.item_summary)}</p>
                <small>{deal.loyalty_points} loyalty {"point" if deal.loyalty_points == 1 else "points"}</small>
              </div>
              <div class="deal-controls">
                <span class="price">£{deal.price:,} each</span>
                <label class="quantity">Amount <input class="deal-qty" type="number" name="qty_{deal.key}" value="0" min="0" max="10" step="1" data-price="{deal.price}" aria-label="Amount of {html.escape(deal.name, quote=True)}"></label>
              </div>
            </article>'''
            for deal in DEALS.values())
        if orders.configured():
            delivery_fee = int(customer["membership"]["delivery_fee"])
            fee_text = "FREE — Diner VIP benefit" if delivery_fee == 0 else f"£{delivery_fee:,}"
            delivery_open = service["mode"] not in ("pickup_only", "delivery_paused", "closed")
            mode_options = ('<option value="delivery" selected>🚗 Delivery</option><option value="pickup">🛍️ Click &amp; Collect from Casey’s Diner</option>'
                            if delivery_open else
                            '<option value="pickup" selected>🛍️ Click &amp; Collect from Casey’s Diner</option><option value="delivery" disabled>🚗 Delivery — unavailable</option>')
            if service["mode"] == "closed":
                availability = '<div class="debt-warning"><strong>🔴 Casey’s Diner is currently closed.</strong><br>Please check again when service reopens.</div>'
            elif service["mode"] in ("pickup_only", "delivery_paused"):
                availability = '<div class="notice"><strong>🛍️ Deliveries are paused.</strong><br>Pickup ordering is still open.</div>'
            elif service["mode"] == "busy":
                availability = '<div class="notice"><strong>🟠 We are busy.</strong><br>Orders are open, but estimates are a little longer.</div>'
            else:
                availability = ""
            birthday = orders.birthday_status(customer["customer_key"])
            birthday_notice = (f'<div class="notice"><strong>🎂 Happy Birthday — {html.escape(birthday["reward"])}!</strong><br>Your birthday reward will be applied automatically to this order.</div>'
                               if birthday["eligible"] else "")
            checkout_vouchers = [row for row in services.vouchers(customer["customer_key"], active_only=True)
                                 if row["voucher_kind"] in ("free_delivery", "percent", "fixed", "pickup_fixed")]
            voucher_options = "".join(f'<option value="{html.escape(row["voucher_code"], quote=True)}">{html.escape(row["title"])} · {html.escape(row["voucher_code"])}</option>' for row in checkout_vouchers)
            voucher_select = (f'<label><strong>Use a voucher</strong><select name="voucher_code"><option value="">No voucher</option>{voucher_options}</select></label>'
                              if checkout_vouchers else "")
            pass_state = orders.diner_pass_status(customer["customer_key"])
            pass_reward = diner_pass.reward_at(pass_state["stamps"], pass_state["tiers"])
            pass_checkout = ""
            if pass_reward and not pass_state["order_id"]:
                pass_checkout = f'''<label class="pass-checkout" id="pass-checkout">
                  <input type="checkbox" id="use-diner-pass" name="use_diner_pass" value="{pass_state["stamps"]}">
                  <span><strong>Add my Diner Pass reward</strong><small>{html.escape(pass_reward.contents)}</small></span>
                </label>'''
            order_form = (availability if service["mode"] == "closed" else f'''<p class="staff-off-duty notice" role="status">{NO_STAFF_MESSAGE}</p><div class="staff-online">{availability}{birthday_notice}</div><div id="reorder-message" class="notice reorder-message" role="status"></div><form class="delivery-form" method="post" action="/order" data-delivery-fee="{delivery_fee}"><input type="hidden" name="order_request_key" value="{html.escape(form_token, quote=True)}"><label><strong>How would you like your order?</strong><select id="fulfillment-type" name="fulfillment_type" required>{mode_options}</select></label>{vehicle_bay_picker()}<div class="deal-list">{choices}</div><div id="order-bonus">{bonus_checkout(offer) if offer else ""}</div>{pass_checkout}<div class="subtotal" aria-live="polite">Food subtotal: <span id="delivery-subtotal">£0</span><br><small id="order-fee-label">Membership delivery: {fee_text}</small><br><small id="perk-discount-preview" hidden></small><span id="delivery-total-label">Total before discounts:</span> <span id="delivery-total">£{delivery_fee if delivery_open else 0:,}</span></div><input name="discount_code" value="{discount_value}" maxlength="20" autocomplete="off" autocapitalize="characters" spellcheck="false" placeholder="Discount code (optional)" aria-label="Discount code"{discount_description}>{partner_notice}{voucher_select}<textarea name="notes" maxlength="200" placeholder="Optional order notes — meeting point, no ice, call when nearby…" aria-label="Optional order notes"></textarea><div class="location-row"><input id="delivery-location" name="postal" minlength="2" maxlength="80" autocomplete="street-address" placeholder="Required postal or delivery location" aria-label="Postal or delivery location" {"required" if delivery_open else "hidden"}><button type="submit">Place Order</button></div><p class="muted">Pickup is always free. Delivery uses your membership price. Choose up to 10 of each deal (20 deals total). Rewards are added only after staff confirm payment.</p></form><script src="/delivery.js" defer></script>''')
        else:
            order_form = f'<div class="deal-list">{choices}</div><div class="notice">Online delivery is being set up. Please contact Casey’s Diner for now.</div>'
    return f'''<section class="app-page delivery" id="delivery"><h2 class="app-page-title">🍔 Click &amp; Collect or Delivery</h2><div class="drawer-body"><p class="muted">Choose your meals and quantities, then collect from Casey’s Diner or have them delivered.</p>{order_form}<details class="compact-info" id="previous-orders"><summary>Previous orders</summary><div class="history">{recent or '<p class="muted">No orders yet.</p>'}</div></details></div></section>'''


def raffle_section(customer: dict, raffles: RaffleStore, form_token: str) -> str:
    raffle = raffles.current()
    if not raffle:
        return '<section class="raffle-premium"><h2>Diner Raffle</h2><p>There is no raffle running right now.</p></section>'

    title, prize = html.escape(raffle["title"]), html.escape(raffle["prize"])
    status = raffle_entry_status(raffle)
    is_quad = is_quad_raffle(raffle)
    deadline = quad_entry_deadline(raffle) if status == "open" else None
    countdown = ""
    if deadline:
        countdown = f'''<div class="raffle-countdown" data-raffle-deadline="{deadline.isoformat()}">
          <span>Entries close in</span>
          <strong role="timer" aria-live="off" data-raffle-clock></strong>
          <time datetime="{deadline.isoformat()}">Tuesday 8 December · 10 pm UK time</time>
        </div>'''
    art = ('''<img class="raffle-prize-art" src="/raffle-yagiza.webp" loading="lazy" decoding="async"
           alt="Candy-red Yagiza H2Q Street quad outside Casey’s neon-lit diner" width="1122" height="1402">'''
           if is_quad and status != "cancelled" else "")
    price = int(raffle["entry_price"])
    limit = int(raffle["customer_limit"])
    count = int(raffle["number_limit"])
    status_label = {"open": "Entries open", "closed": "Entries closed", "drawn": "Draw complete", "cancelled": "Raffle cancelled"}[status]
    facts = (f'<div class="raffle-ticket"><div><strong>£{price:,}</strong><span>Per number</span></div>'
             f'<div><strong>{count}</strong><span>Total numbers</span></div>'
             f'<div><strong>{limit}</strong><span>Max per account</span></div></div>')
    image_class = " raffle-feature-with-art" if art else ""
    hero = f'''<header class="raffle-feature">
      <div class="raffle-feature-banner{image_class}">
        {art}
        <div class="raffle-feature-copy">
          <div class="raffle-kicker"><span>Casey’s Diner Raffle</span><strong class="raffle-state">{status_label}</strong></div>
          <h2 id="raffle-prize-title">{prize}</h2>{f'<p>{title}</p>' if title != prize else ''}{countdown}
        </div>
      </div>
      {facts if status in ("open", "closed") else ""}
    </header>'''
    info = (f'data-raffle-id="{int(raffle["id"])}" data-raffle-status="{status}" '
            f'data-raffle-confirmed="{int(raffle["confirmed_numbers"])}" '
            f'data-raffle-pending="{int(raffle["pending_numbers"])}"')
    if status == "drawn":
        content = (f'<div class="raffle-result"><h3>Winning number</h3>'
                   f'<strong class="raffle-winning-number">{int(raffle["winning_number"]):02d}</strong>'
                   f'<p>Winner <strong>{html.escape(raffle["winner_name"])}</strong></p></div>')
    elif status == "cancelled":
        content = '<div class="raffle-result"><h3>Raffle cancelled</h3><p>No winner was drawn.</p></div>'
    else:
        entries = raffles.entries(raffle["id"])
        by_number = {int(row["number"]): row for row in entries}
        mine = [row for row in entries if row["customer_key"] == customer["customer_key"]]
        remaining = max(0, limit - len(mine))
        accepting = status == "open" and raffles.configured() and remaining and raffle["available_numbers"]
        cells = []
        for number in range(1, count + 1):
            row = by_number.get(number)
            if not row and accepting:
                cells.append(f'<label class="raffle-number"><input type="checkbox" name="number_{number}" '
                             f'value="{number}" aria-label="Number {number}"><span>{number:02d}</span></label>')
            else:
                state, label = "taken", "Unavailable"
                if row and row["customer_key"] == customer["customer_key"]:
                    state, label = ("mine-confirmed", "Your paid number") if row["status"] == "confirmed" else ("mine-pending", "Your number awaiting payment")
                elif not row:
                    state, label = "raffle-idle", "Unselected"
                cells.append(f'<span class="raffle-number {state}" title="{label}"><span>{number:02d}'
                             f'<span class="raffle-sr"> · {label}</span></span></span>')
        grid = f'<div class="raffle-numbers">{"".join(cells)}</div>'
        if accepting:
            action = f'''<form class="raffle-form" method="post" action="/raffle-request"
              data-max="{remaining}" data-price="{price}">
              <input type="hidden" name="raffle_request_key" value="{html.escape(form_token, quote=True)}">
              {grid}<div class="raffle-reserve">
                <p id="raffle-choice-total" aria-live="polite">Choose up to {remaining} numbers</p>
                <button type="submit" disabled>Reserve my numbers</button>
              </div></form>'''
        else:
            if status == "closed":
                reason = "Entries are closed. The winning number will be drawn soon."
            elif not raffles.configured():
                reason = "Raffle alerts are being set up. Please ask diner staff."
            elif remaining == 0:
                reason = f"You have reached the limit of {limit} numbers for this raffle."
            else:
                reason = "All numbers are currently reserved or paid."
            action = f'<p class="raffle-note">{reason}</p>{grid}'
        mine_text = ", ".join(f'{int(row["number"]):02d} ({"paid" if row["status"] == "confirmed" else "awaiting payment"})'
                              for row in mine) or "None yet"
        content = f'''<section class="raffle-board" aria-labelledby="raffle-board-title">
          <div class="raffle-board-heading"><h3 id="raffle-board-title">{"Pick your numbers" if accepting else "Raffle numbers"}</h3>
            <span>{int(raffle["available_numbers"])} available</span></div>
          <p class="raffle-my-numbers"><strong>My numbers</strong> · {mine_text}</p>
          <ul class="raffle-key"><li class="picked">Selected</li><li class="paid">Your paid number</li>
            <li class="pending">Awaiting payment</li><li class="unavailable">Unavailable</li></ul>
          {action}
          <details class="raffle-rules"><summary>How to enter</summary>
            <p>Reserve your numbers and pay diner staff in-store. Staff confirm your payment before your numbers go into the draw.</p>
          </details>
        </section>'''
    return f'''<section class="raffle-premium" aria-labelledby="raffle-prize-title" {info}>
      {hero}{content}<script src="/raffle.js" defer></script>
    </section>'''


def benefit_copy(level):
    points = int(level["bonus_points"])
    fee = int(level["delivery_fee"])
    return (f"+{points} per meal" if points else "Standard rate",
            f"£{fee:,}" if fee else "Free")


def membership_overview(customer, points):
    membership = customer["membership"]
    purchases = int(customer["lifetime_sales"])
    current = html.escape(membership["name"])
    bonus, delivery = benefit_copy(membership)
    if membership["next_level"]:
        target = int(membership["next_at"])
        progress = max(0, min(target, purchases))
        remaining = int(membership["remaining"])
        noun = "purchase" if remaining == 1 else "purchases"
        next_level = html.escape(membership["next_level"])
        progress_info = f'''<div class="member-next">
          <div><strong>Next tier · {next_level}</strong><span>{remaining:,} {noun} to go</span></div>
          <progress aria-label="Progress to {next_level}" value="{progress}" max="{target}"></progress>
          <small>{purchases:,} of {target:,} qualifying purchases</small>
        </div>'''
    elif membership.get("manual"):
        progress_info = '<p class="member-tier-note">Your tier is set by diner staff.</p>'
    else:
        progress_info = '<p class="member-tier-note">You’ve reached the highest membership tier.</p>'
    return f'''<section class="member-overview" aria-label="Your diner membership">
      <div class="member-heading"><div><p class="label">CASEY’S DINER CLUB</p><h2>{current} membership</h2></div>
        <img src="/diner-icon.png?v=brand" alt="" width="640" height="640">
      </div>
      <dl class="member-stats">
        <div><dt>Loyalty points</dt><dd>{points:,}</dd></div>
        <div><dt>Purchases</dt><dd>{purchases:,}</dd></div>
        <div><dt>Delivery</dt><dd>{delivery}</dd></div>
        <div><dt>Bonus points</dt><dd>{bonus}</dd></div>
      </dl>
      {progress_info}
    </section>'''


MEMBERSHIP_CARD_COLOURS = {
    "Regular": ("#ed3037", "#6e0b14"),
    "Bronze": ("#d39a58", "#663616"),
    "Silver": ("#dce2ec", "#596779"),
    "Gold": ("#ffe69b", "#aa7620"),
    "Platinum": ("#b8dce6", "#485970"),
    "Diner VIP": ("#33343a", "#050507"),
}


def membership_card_finish(name: str, gradient_id: str) -> str:
    light, dark = MEMBERSHIP_CARD_COLOURS[name]
    return f'''<defs><linearGradient id="{gradient_id}" x2="1" y2="1">
      <stop stop-color="{light}"/><stop offset=".48" stop-color="{dark}"/>
      <stop offset="1" stop-color="#050507"/></linearGradient></defs>
      <rect x="1" y="1" width="318" height="194" rx="19" fill="url(#{gradient_id})" stroke="#dbc38a"/>
      <path d="M-20 165C70 95 190 58 345 62" fill="none" stroke="#ffffff" stroke-opacity=".08" stroke-width="46"/>
      <path d="M105 0L320 165M180 0L320 100" stroke="#ffffff" stroke-opacity=".07" stroke-width="18"/>'''


def membership_gallery(current: str) -> str:
    tiles = []
    for index, (name, level) in enumerate(VIP_LEVELS.items()):
        finish = membership_card_finish(name, f"tier-{index}")
        ink = "#f7e1a6" if name in ("Regular", "Diner VIP") else "#181818"
        active = name == current
        art = f'''<svg viewBox="0 0 320 196" role="img" aria-label="{html.escape(name)} premium membership card">{finish}<defs><linearGradient id="metal-{index}" x2="1" y2="1"><stop stop-color="#fff5bd"/><stop offset=".45" stop-color="#b98a2e"/><stop offset="1" stop-color="#f3da84"/></linearGradient></defs><text x="22" y="30" fill="{ink}" font-family="Arial,sans-serif" font-size="14" font-weight="bold" letter-spacing="2">CASEY’S DINER</text><text x="298" y="29" fill="{ink}" text-anchor="end" font-family="Arial,sans-serif" font-size="9" font-weight="bold">{html.escape(name).upper()}</text><rect x="23" y="52" width="40" height="31" rx="6" fill="url(#metal-{index})" stroke="#8c6c27"/><path d="M36 52v31m14-31v31M23 67h40" stroke="#8c6c27"/><path d="M75 61q12 7 0 14m7-18q19 11 0 22" fill="none" stroke="{ink}" stroke-width="2" stroke-linecap="round"/><text x="22" y="114" fill="{ink}" font-family="monospace" font-size="14" letter-spacing="2.5">••••  ••••  ••••  DINER</text><text x="22" y="142" fill="{ink}" font-family="Arial,sans-serif" font-size="7" letter-spacing="1.5">MEMBERSHIP LEVEL</text><text x="22" y="160" fill="{ink}" font-family="Arial,sans-serif" font-size="17" font-weight="bold">{html.escape(name).upper()}</text><text x="298" y="172" fill="{ink}" text-anchor="end" font-family="Arial,sans-serif" font-size="14" font-style="italic" font-weight="bold">DINER CLUB</text><text x="22" y="180" fill="{ink}" font-family="Arial,sans-serif" font-size="7" letter-spacing="1.5">MEMBER CARD</text></svg>'''
        bonus, delivery = benefit_copy(level)
        badge = '<span class="tier-badge">Your tier</span>' if active else ''
        minimum = level["minimum_sales"]
        threshold = f'{minimum:,}+ purchases' if minimum else 'Starting tier'
        tiles.append(f'''<article class="tier-tile{" tier-current" if active else ""}">
          <div class="tier-art">{art}</div><div class="tier-info">
            <div class="tier-title"><h3>{html.escape(name)}</h3>{badge}</div><p>{threshold}</p>
            <dl class="tier-perks"><div><dt>Delivery</dt><dd>{delivery}</dd></div>
              <div><dt>Bonus points</dt><dd>{bonus}</dd></div></dl>
          </div></article>''')
    return ('<section class="membership-gallery" aria-labelledby="tier-heading">'
            '<h2 id="tier-heading">Membership tiers</h2>'
            '<p>Compare delivery rates and extra loyalty points. Click &amp; Collect is free at every tier.</p>'
            '<div class="tier-cards">' + ''.join(tiles) + '</div></section>')


def leaderboard_section(board: dict) -> str:
    medals = {1: "🥇", 2: "🥈", 3: "🥉"}
    rows = "".join(
        f'''<li class="leader-row {'leader-first' if row['rank'] == 1 else ''}"><span class="leader-rank">{medals.get(row['rank'], '#' + str(row['rank']))}</span><span><strong>{html.escape(row['display_name'])}</strong><small>{int(row['purchases'])} purchase(s)</small></span><b>£{int(row['spend']):,}</b></li>'''
        for row in board["rows"][:5]
    ) or '<li class="leader-empty">Make the first purchase this month and take the crown!</li>'
    own = board.get("own")
    if own and own.get("excluded"):
        chase = "Your account is not taking part in this month’s customer chase. Your loyalty points and membership still work normally."
    elif own and int(own["rank"]) == 1:
        chase = "👑 You are leading! Keep your crown until the month ends."
    elif own and int(own["gap_to_next"]) > 0:
        chase = (f'''You are <strong>#{int(own["rank"])}</strong> with <strong>£{int(own["spend"]):,}</strong>. '''
                 f'''Another <strong>£{int(own["gap_to_next"]):,}</strong> takes the next position.''')
    else:
        chase = "Your next completed purchase starts your climb."
    return f'''<section class="monthly-leaderboard"><header><span><small>MONTHLY CUSTOMER CHASE</small><strong>🏆 Diner Champions</strong></span><b>{int(board['days_left'])} days left</b></header><div class="leader-prize"><strong>🎁 Monthly Giveaway</strong><span>The #1 spender at month end becomes Diner Champion and wins the monthly giveaway.</span></div><ol>{rows}</ol><p class="leader-own">{chase}</p><small class="leader-rules">Confirmed purchases only • cancelled and voided sales do not count • resets every calendar month</small></section>'''


def arcade_panel():
    foods = "".join(
        f'<button type="button" class="rush-food" data-rush-food="{key}" data-label="{label}" '
        f'aria-keyshortcuts="{index}" disabled>'
        f'<span class="rush-key" aria-hidden="true">{index}</span>'
        f'<span class="rush-food-art" aria-hidden="true"><span class="pass-photo" data-food="{key}"></span></span>'
        f'<strong>{label}</strong><span class="rush-quantity" aria-hidden="true"></span></button>'
        for index, (key, label) in enumerate(FOOD.items(), 1)
    )
    return f'''<section id="kitchen-rush" class="rush-panel" aria-labelledby="rush-title" data-target="{TARGET}">
      <header class="rush-marquee">
        <span class="rush-marquee-brand">Casey’s Diner Arcade</span>
        <h2 id="rush-title">Kitchen <em>Rush</em></h2>
      </header>
      <div id="rush-order" class="rush-order" hidden>
        <span id="rush-order-label" role="status"></span>
        <button type="button" class="secondary" data-tab-target="order">View order</button>
      </div>
      <div class="rush-screen">
        <div class="rush-stats" aria-label="Round stats">
          <div><span>Score</span><strong id="rush-score">0</strong></div>
          <div><span>Streak</span><strong id="rush-streak">0</strong></div>
          <div><span>Personal best</span><strong id="rush-best">0</strong></div>
        </div>
        <div id="rush-lobby" class="rush-lobby">
          <p id="rush-intro">Build each ticket and serve as many as you can in {DURATION} seconds.</p>
          <div id="rush-result" class="rush-result" hidden>
            <h3 id="rush-result-title">Round complete</h3>
            <p id="rush-result-detail"></p>
          </div>
          <p id="rush-reward">Score {TARGET} in your Daily Rush to earn one loyalty point.</p>
          <button type="button" id="rush-start" disabled>Start Daily Rush</button>
        </div>
        <p id="rush-message" class="rush-message" role="status"></p>
        <div id="rush-board" hidden>
          <div class="rush-timer">
            <span id="rush-mode">Daily Rush</span>
            <progress id="rush-time" max="{DURATION}" value="{DURATION}" aria-label="Time remaining"></progress>
            <strong id="rush-clock">{DURATION}s</strong>
          </div>
          <section class="rush-ticket" aria-labelledby="rush-ticket-title">
            <div><h3 id="rush-ticket-title">Ticket <span id="rush-ticket-number">01</span></h3>
              <span id="rush-target" class="rush-target"></span></div>
            <ul id="rush-ticket" role="list" aria-live="polite"></ul>
          </section>
          <div class="rush-foods" role="group" aria-label="Ingredients">{foods}</div>
          <div class="rush-tray">
            <p id="rush-selection" aria-live="polite">Tray empty</p>
            <div class="rush-actions">
              <button id="rush-clear" type="button" class="secondary" disabled>Clear</button>
              <button id="rush-undo" type="button" class="secondary" disabled>Undo</button>
              <button id="rush-serve" type="button" aria-keyshortcuts="S" disabled>Serve ticket</button>
            </div>
          </div>
          <p class="rush-keys">Keyboard <kbd>1</kbd>–<kbd>4</kbd> add food · <kbd>S</kbd> serve</p>
        </div>
      </div>
      <section class="rush-leaderboard" aria-labelledby="rush-leader-title">
        <div class="rush-leader-heading"><h3 id="rush-leader-title">High scores</h3><span>Today’s top five</span></div>
        <ol id="rush-leaders" role="list"></ol>
        <p id="rush-empty">No scores yet today.</p>
      </section>
    </section>'''


def crew_panel(store, customer):
    settings, code, invites, mine = store.profile(customer)
    if not settings["active"] and not invites and not mine:
        return ""
    def status(row):
        if row["outcome"] == "credited":
            return "Credit issued"
        if row["outcome"] == "ineligible" or row["has_paid"]:
            return "First purchase did not qualify"
        return "Joined · Awaiting first paid order"
    if settings["active"]:
        modes = ", ".join(CREW_MODES[mode] for mode in settings["modes"].split(","))
        intro = f'''<p>Give a friend your code to enter at registration. If their first paid order includes at least
          £{settings["minimum"]:,} in food after discounts, you each get £{settings["reward"]:,} in diner credit.</p>
          <p class="crew-modes">Eligible orders · {html.escape(modes)}. For group orders, only your friend’s paid share counts.</p>
          <div class="crew-code"><label for="crew-code">Your Crew Code</label>
            <input id="crew-code" value="{html.escape(code, quote=True)}" readonly>
            <button type="button" id="crew-copy" class="secondary">Copy code</button></div>
          <span id="crew-copy-status" role="status"></span>'''
    else:
        intro = '<p>New Crew rewards are paused. You can still use any credit already issued.</p>'
    mine_line = f'<p><strong>Your invite</strong> · {status(mine)}</p>' if mine else ""
    roster = ("<ul class='crew-invites'>" + "".join(
        f'<li><strong>{html.escape(row["display_name"])}</strong><span>{status(row)}</span></li>' for row in invites
    ) + "</ul>") if invites else ""
    return f'''<section class="crew-panel" aria-labelledby="crew-title"><h3 id="crew-title">Casey’s Crew</h3>
        <div class="crew-body">{intro}{mine_line}{roster}</div></section>'''


def customer_page(customer: dict, claims: ClaimStore, orders: DeliveryStore, shifts: StaffShifts,
                  accounts: Accounts, raffles: RaffleStore, services: CustomerServices,
                  claim_token: str, order_token: str, security_token: str, raffle_token: str,
                  service_token: str, groups=None, group_token="", partner_offer=None, partner_message="") -> str:
    perks_feature = city_perks_feature(orders.city_perks.list(public=True))
    recent = "".join(f'<div class="sale"><div><strong>{html.escape(str(s["deal_name"]))}</strong><br><small>{_sale_date(s["created_at"])}</small></div><span>+{int(s["loyalty_points"])} point(s)</span></div>' for s in customer.get("recent_sales", [])) or '<div class="notice">No recent visits to show.</div>'
    recovery = '' if accounts.has_security(customer['customer_key']) else f'''<section class="notice"><strong>Protect your password recovery</strong><p>This older account needs a memorable question. Set it now so you can reset your own password later.</p><form method="post" action="/set-security"><input type="hidden" name="security_request_key" value="{html.escape(security_token, quote=True)}"><select name="security_question" required><option value="" disabled selected>Choose a memorable question</option>{question_options()}</select><input type="password" name="security_answer" minlength="3" maxlength="80" autocomplete="off" placeholder="Your memorable answer" required><button type="submit">Save Memorable Answer</button></form></section>'''
    fee = orders.outstanding_fee(customer["customer_key"])
    debt = (f'''<div class="debt-warning"><strong>⚠️ DELIVERY ACCOUNT: £{int(fee["amount"]):,} OWED</strong><br>Wasted Journey fee. Please speak to diner staff. New delivery orders are blocked until it is paid or waived.</div>'''
            if fee else '')
    membership = customer["membership"]
    card_suffix = f'{int(hashlib.sha256(customer["customer_key"].encode()).hexdigest()[-8:], 16) % 10000:04d}'
    leaderboard = leaderboard_section(orders.db.monthly_leaderboard(customer["display_name"], limit=5))
    recovery = debt + recovery
    birthday = orders.birthday_status(customer["customer_key"])
    if birthday["saved"]:
        birthday_box = ('<div class="notice"><strong>🎂 Birthday saved</strong><br>Birthday rewards are currently paused by Casey’s Diner.</div>'
                        if not birthday["active"] else
                        f'<div class="notice"><strong>🎂 Happy Birthday!</strong><br>Your {html.escape(birthday["reward"])} reward is ready in the Order page.</div>'
                        if birthday["eligible"] else
                        f'<div class="notice"><strong>🎂 Birthday saved: {html.escape(birthday["date"])}</strong><br>Your annual reward: {html.escape(birthday["reward"] or "Birthday offer")}.</div>')
    else:
        months, days = birthday_options()
        birthday_box = f'''<details class="section-drawer compact-info"><summary>🎂 Add my birthday reward</summary><div class="drawer-body"><p>Save your birthday day and month once. For security, rewards activate seven days after it is saved.</p><form method="post" action="/birthday"><input type="hidden" name="birthday_request_key" value="{html.escape(security_token, quote=True)}"><select name="birthday_day" required><option value="" disabled selected>Day</option>{days}</select><select name="birthday_month" required><option value="" disabled selected>Month</option>{months}</select><button type="submit">Save Birthday</button></form></div></details>'''
    review_popup = rating_popup(customer, orders, order_token)
    announcement = orders.customer_announcement()
    banner_labels = {"info": "Diner Update", "promo": "Special Offer", "urgent": "Important Notice"}
    banner_style = announcement.get("style") if announcement.get("style") in banner_labels else "info"
    banner_hidden = "" if announcement.get("active") else " hidden"
    banner = (f'<aside id="customer-announcement" class="customer-banner banner-{banner_style}"{banner_hidden}>'
              f'<strong id="announcement-label">{banner_labels[banner_style]}</strong>'
              f'<span id="announcement-message">{html.escape(announcement.get("message") or "")}</span></aside>')
    service = orders.service_mode()
    staff_available = orders.staff_available()
    if service["mode"] == "closed":
        service_text, service_class = "CLOSED", "quick-closed"
    elif not staff_available:
        service_text, service_class = "NO STAFF ON DUTY", "quick-closed"
    elif service["mode"] in ("pickup_only", "delivery_paused"):
        service_text, service_class = "PICKUP ONLY", "quick-pickup"
    elif service["mode"] == "busy":
        service_text, service_class = "BUSY • OPEN", "quick-busy"
    else:
        service_text, service_class = "DELIVERY OPEN", "quick-open"
    points = int(customer["loyalty_points"])
    order_rows = orders.summary(customer["customer_key"])
    active_order = active_order_in(order_rows)
    action_rows = services.customer_actions(customer["customer_key"], 4)
    action_history = "".join(
        f'<div class="action-status"><span>{html.escape(ACTION_LABELS.get(row["action_type"], row["action_type"]))}'
        f'{(" · Order #" + str(int(row["order_id"]))) if row.get("order_id") else ""}</span>'
        f'<strong>{html.escape(row["status"].title())}</strong></div>' for row in action_rows
    )
    active_id = str(int(active_order["id"])) if active_order else ""
    request_choices = [("staff_help", "💬 Call diner staff")]
    if active_order:
        if active_order["status"] == "pending":
            request_choices.extend([("change_order", "✏️ Change my order"),
                                    ("cancel_order", "✖ Cancel my order")])
        if (active_order.get("fulfillment_type") or "delivery") == "delivery":
            request_choices.append(("driver_help", "📍 Driver cannot find me"))
    if len(request_choices) == 1:
        request_picker = '<input type="hidden" name="action_type" value="staff_help"><div class="request-kind">💬 Message diner staff</div>'
    else:
        request_picker = '<fieldset class="request-choices"><legend class="sr-only">Choose what you need</legend>' + "".join(
            f'<label><input type="radio" name="action_type" value="{code}" {"checked" if index == 0 else ""}><span>{label}</span></label>'
            for index, (code, label) in enumerate(request_choices)
        ) + '</fieldset>'
    help_centre = f'''<details class="action-centre"><summary><strong>💬 Need help from diner staff?</strong></summary><p class="muted">Send one clear request. It goes straight to the staff Live Actions inbox.</p><form class="live-action-form" method="post" action="/customer-action"><input type="hidden" name="service_request_key" value="{html.escape(service_token, quote=True)}"><input type="hidden" name="order_id" value="{active_id}">{request_picker}<input class="request-message" name="details" maxlength="250" placeholder="Optional: tell staff what you need"><button type="submit">Send to Diner Staff</button></form>{action_history}</details>'''
    vouchers = services.vouchers(customer["customer_key"])
    voucher_rows = "".join(
        f'''<div class="voucher {'voucher-used' if row['status'] != 'active' else ''}"><strong>{html.escape(row['title'])}</strong><br><code>{html.escape(row['voucher_code'])}</code> · {html.escape(row['status'].title())}</div>'''
        for row in vouchers[:8]) or '<p class="muted">No vouchers yet.</p>'
    voucher_wallet = f'''<details class="member-extra"><summary>My vouchers</summary><div class="member-extra-body">{voucher_rows}</div></details>'''
    latest_action = action_rows[0] if action_rows else None
    latest_rewards = services.reward_requests(customer["customer_key"], 1)
    latest_reward = latest_rewards[0] if latest_rewards else None
    sync_data = (f' data-action-id="{int(latest_action["id"])}" data-action-status="{latest_action["status"]}"' if latest_action else '')
    sync_data += (f' data-reward-id="{int(latest_reward["id"])}" data-reward-status="{latest_reward["status"]}"' if latest_reward else '')
    pass_state = orders.diner_pass_status(customer["customer_key"])
    groups = groups or []
    invite_count = sum(group["my_state"] == "invited" for group in groups)
    delivery_open = service["mode"] not in ("closed", "pickup_only", "delivery_paused")
    order_status = home_order_status(active_order, service["mode"], fee, orders.configured())
    offer = orders.daily_bonus.today(customer["customer_key"])
    daily_bonus = daily_bonus_panel(offer, orders.daily_bonus.next_offer(),
                                    service["mode"] != "closed" and not fee and orders.configured(), active_order, delivery_open)
    group_html = render_groups(groups, customer["customer_key"], group_token, delivery_open,
                               membership["delivery_fee"], offer)
    christmas = datetime.now(LONDON).month == 12
    account_tabs = (
        ("home", "⌂", "Home"),
        ("order", "☰", "Order"),
        ("rewards", "★", "Rewards"),
        ("raffle", "◇", "Raffle"),
        ("arcade", "▶", "Arcade"),
        ("visits", "⋯", "More"),
    )
    tabs = "".join(
        f'<button class="app-tab" id="tab-{key}" type="button" role="tab" '
        f'aria-controls="panel-{key}" aria-selected="{str(key == "home").lower()}" '
        f'data-tab-target="{key}"><span class="tab-icon" aria-hidden="true">{icon}</span>{label}</button>'
        for key, icon, label in account_tabs
    )
    return page(f'{customer["display_name"]} • Casey’s Diner', f'''<section class="card quick-hub" id="customer-app"{sync_data}{"" if staff_available else " data-no-staff"}>{review_popup}<div id="service-toast" role="status"></div>
      <header class="quick-app-head"><div class="quick-brand"><img src="/diner-icon.png?v=brand" alt="Casey’s Diner" width="640" height="640"></div><span class="quick-service {service_class}">● {service_text}</span></header>
      <div class="quick-welcome"><div><div class="name">{html.escape(customer["display_name"])}’s <em>Diner Account</em></div></div><button type="button" class="membership-link" data-tab-target="visits">{membership["emoji"]} {html.escape(membership["name"])} ›</button></div>
      <div class="quick-content">{banner}
      <div class="app-view active" data-app-view="home" id="panel-home" role="tabpanel" aria-labelledby="tab-home">{perks_feature}{recovery}{order_status}<div id="home-bonus">{daily_bonus if not active_order else ""}</div>
        <section class="store-card unified-card" aria-label="{html.escape(membership['name'])} membership card">
          <svg class="store-card-finish" viewBox="1 1 318 194" preserveAspectRatio="none" aria-hidden="true">
            {membership_card_finish(membership["name"], "home-card-finish")}
          </svg>
          <div class="store-card-top"><span>CASEY’S DINER</span><b>{html.escape(membership["name"]).upper()}</b></div>
          <div class="card-hardware"><span class="card-chip" aria-hidden="true"></span><span class="card-contactless" aria-hidden="true">)))</span></div>
          <div class="card-balance"><strong data-loyalty-balance>{points:,}</strong><span>POINTS FOR DINER PASS</span></div>
          <div class="card-number" aria-label="Member card ending {card_suffix}">••••&nbsp; ••••&nbsp; ••••&nbsp; {card_suffix}</div>
          <div class="store-card-bottom"><span class="card-holder"><small>CARDHOLDER</small><span>{html.escape(customer["display_name"])}</span></span><button class="card-reward" type="button" data-tab-target="rewards">View rewards</button><span class="card-network" aria-label="Casey’s Diner membership card"><small>MEMBER</small>DINER</span></div>
        </section>
        <button class="friends-shortcut" type="button" data-tab-target="order" data-group-focus>
          <strong>Order With Friends</strong><span id="friends-invite-count" aria-live="polite">{"Invites waiting · " + str(invite_count) if invite_count else ""}</span>
        </button>
        <div class="quick-actions"><button type="button" class="quick-action" data-tab-target="order" data-order-history>My orders</button><button type="button" class="quick-action" data-tab-target="visits">My visits</button></div>
        {help_centre}
      </div>
      <div class="app-view" data-app-view="order" id="panel-order" role="tabpanel" aria-labelledby="tab-order">{christmas_tab_banner("order", christmas)}<details class="app-page friends-panel" id="friends-panel" {"open" if groups else ""}>
        <summary>Order With Friends</summary>
        <p class="staff-off-duty notice" role="status">{NO_STAFF_MESSAGE}</p>
        <p>Invite Casey’s accounts and place one order for the table.</p>
        <div id="friends-content">{group_html}</div>
      </details>{delivery_section(customer, orders, shifts, services, order_token, order_rows, offer, partner_offer, partner_message)}</div>
      <div class="app-view" data-app-view="raffle" id="panel-raffle" role="tabpanel" aria-labelledby="tab-raffle">{christmas_tab_banner("raffle", christmas)}{raffle_section(customer, raffles, raffle_token)}</div>
      <div class="app-view" data-app-view="rewards" id="panel-rewards" role="tabpanel" aria-labelledby="tab-rewards">{christmas_tab_banner("rewards", christmas)}
        <section class="rewards-hub" aria-labelledby="rewards-title">
          <h2 id="rewards-title">Your rewards</h2>
          {pass_panel(pass_state, points, service_token)}
          {crew_panel(orders.crew, customer["customer_key"])}
        </section>
      </div>
      <div class="app-view" data-app-view="arcade" id="panel-arcade" role="tabpanel" aria-labelledby="tab-arcade">{christmas_tab_banner("arcade", christmas)}{arcade_panel()}</div>
      <div class="app-view" data-app-view="visits" id="panel-visits" role="tabpanel" aria-labelledby="tab-visits">{christmas_tab_banner("visits", christmas)}
        {membership_overview(customer, points)}
        {membership_gallery(membership["name"])}
        <section class="member-extras" aria-labelledby="account-details-heading">
          <h2 id="account-details-heading">Account details</h2>
          {voucher_wallet}{birthday_box}
          <details class="member-extra" id="history"><summary>My recent visits</summary>
            <div class="member-extra-body history">{recent}</div></details>
          <details class="member-extra"><summary>Monthly leaderboard</summary>
            <div class="member-extra-body">{leaderboard}</div></details>
          <form method="post" action="/logout"><input type="hidden" name="logout" value="1">
            <button class="secondary" type="submit">Log out</button></form>
        </section>
      </div>
      <nav class="app-tabs" aria-label="Customer account pages" role="tablist">
        {tabs}
      </nav>
      <script src="/portal.js" defer></script>
      <script src="/kitchen-rush.js?v=3" defer></script>
    </section>''')


class Limiter:
    def __init__(self, max_requests=MAX_REQUESTS_PER_MINUTE) -> None:
        self.max_requests = max_requests
        self.hits: dict[str, deque[float]] = defaultdict(deque)

    def allowed(self, address: str) -> bool:
        now = time.monotonic()
        bucket = self.hits[address]
        while bucket and bucket[0] < now - 60:
            bucket.popleft()
        if len(bucket) >= self.max_requests:
            return False
        bucket.append(now)
        return True


def start_web_server(db: SNRDatabase, port: int) -> ThreadingHTTPServer:
    limiter, claims, orders, accounts, shifts, raffles, services = (
        Limiter(), ClaimStore(db), DeliveryStore(db), Accounts(db), StaffShifts(db),
        RaffleStore(db), CustomerServices(db)
    )
    # Refund reservations from the retired physical card-pack program.
    claims.retire_pending()
    friend_orders = GroupOrders(orders)
    kitchen = KitchenRush(db)
    rush_limit = Limiter(125)
    friend_lookup_limit = Limiter(60)
    form_secret = secrets.token_bytes(32)

    def signature(owner: str, token: str) -> str:
        return hmac.new(form_secret, (owner + "|" + token).encode(), hashlib.sha256).hexdigest()

    def make_form_token(owner: str) -> str:
        token = f"{int(time.time())}.{secrets.token_hex(16)}"
        return token + "." + signature(owner, token)

    def valid_form_token(owner: str, key: str) -> bool:
        parts = key.split(".")
        if len(parts) != 3 or not hmac.compare_digest(signature(owner, ".".join(parts[:2])), parts[2]):
            return False
        try:
            age = time.time() - int(parts[0])
        except ValueError:
            return False
        return 0 <= age <= 1800

    class Handler(BaseHTTPRequestHandler):
        def address(self) -> str:
            forwarded = self.headers.get("X-Forwarded-For")
            return forwarded.split(",")[0].strip() if forwarded else self.client_address[0]

        def cookie_value(self, name: str) -> str:
            cookie = SimpleCookie()
            try:
                cookie.load(self.headers.get("Cookie", ""))
                return cookie[name].value if name in cookie else ""
            except Exception:
                return ""

        def session_token(self) -> str:
            return self.cookie_value("caseys_session")

        def owner(self) -> str | None:
            return accounts.owner(self.session_token())

        def read_form(self) -> dict[str, str]:
            length = int(self.headers.get("Content-Length", "0"))
            if not 0 < length <= 4096 or self.headers.get("Transfer-Encoding"):
                raise ValueError("Invalid request size.")
            if self.headers.get("Content-Type", "").split(";")[0] != "application/x-www-form-urlencoded":
                raise ValueError("Please use the form on this page.")
            self.connection.settimeout(10)
            parsed = parse_qs(self.rfile.read(length).decode("utf-8"), max_num_fields=16, keep_blank_values=True)
            return {key: values[0] for key, values in parsed.items()}

        def send_html(self, status: int, body: str, cookie: str | None = None) -> None:
            data = body.encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("X-Robots-Tag", "noindex, nofollow")
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Content-Security-Policy", "default-src 'self'; style-src 'self' 'unsafe-inline'; script-src 'self'; form-action 'self'; base-uri 'none'; object-src 'none'")
            self.send_header("Cache-Control", "no-store")
            if cookie is not None:
                self.send_header("Set-Cookie", cookie)
            self.end_headers()
            self.wfile.write(data)

        def send_json(self, status: int, value: dict) -> None:
            data = json.dumps(value).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.end_headers()
            self.wfile.write(data)

        def redirect(self, location: str, cookie: str | None = None) -> None:
            self.send_response(303)
            self.send_header("Location", location)
            self.send_header("Cache-Control", "no-store")
            self.send_header("Referrer-Policy", "no-referrer")
            if cookie is not None:
                self.send_header("Set-Cookie", cookie)
            self.end_headers()

        @staticmethod
        def session_cookie(token: str) -> str:
            return f"caseys_session={token}; Path=/; Max-Age=28800; HttpOnly; Secure; SameSite=None; Partitioned"

        def requested_perk(self, explicit: str = ""):
            raw = explicit or self.cookie_value("caseys_perk")
            try:
                code = campaign_code(raw)
            except ValueError:
                return None
            return orders.city_perks.get(code) if self.can_use_perk(code) else None

        def can_use_perk(self, code):
            return code != FLYER_ONLY_CODE or orders.city_perks.flyer_unlocked(
                code, self.cookie_value("caseys_flyer_access"))

        @staticmethod
        def perk_cookie(code: str) -> str:
            return f"caseys_perk={code}; Path=/; Max-Age=604800; HttpOnly; Secure; SameSite=None; Partitioned"

        def show_account(self, perk_code: str = "") -> None:
            owner = self.owner()
            customer = db.get_customer(owner) if owner else None
            requested = self.requested_perk(perk_code)
            code = requested["code"] if requested else ""
            if not customer:
                if code:
                    self.redirect(perk_url("/login", code))
                else:
                    self.send_html(401, login_page("Please log in to open your Casey’s Diner account."))
                return
            partner, message = orders.city_perks.customer_offer(requested, customer)
            self.send_html(200, customer_page(
                customer, claims, orders, shifts, accounts, raffles, services,
                make_form_token(owner), make_form_token(owner), make_form_token(owner),
                make_form_token(owner), make_form_token(owner),
                friend_orders.view(owner), make_form_token(owner), partner, message
            ), self.perk_cookie(code) if code and perk_code else None)

        def kitchen_rush(self, method):
            owner = self.owner()
            if not owner:
                self.send_json(401, {"error": "Sign in to play Kitchen Rush."})
                return
            if not rush_limit.allowed(owner):
                self.send_json(429, {"error": "Too many requests. Wait a moment and try again."})
                return
            try:
                data = self.read_form() if method == "POST" else {}
                action = data.get("action", "") if method == "POST" else "state"
                if action not in ("state", "start", "serve"):
                    raise ValueError("Unknown Kitchen Rush action.")
                if method == "POST" and not valid_form_token(owner, data.get("token", "")):
                    self.send_json(403, {"error": "Reopen Arcade before starting a round."})
                    return
                state = kitchen.play(owner, action, data)
                state["token"] = make_form_token(owner)
                self.send_json(200, state)
            except (ValueError, UnicodeError) as exc:
                self.send_json(400, {"error": str(exc)})

        def perks_dashboard(self, token, message="", status=200):
            content = city_perks_portal.dashboard(orders.city_perks.list(), make_form_token(token), WEBSITE_URL, message)
            self.send_html(status, page("Manage City Perks", content))

        def show_perks(self, path, query):
            store = orders.city_perks
            session = self.cookie_value("caseys_perks_admin")
            admin = store.verified_session(session)
            if path == "/perks/manage":
                if admin:
                    self.perks_dashboard(session)
                    return
                token = parse_qs(query).get("key", [""])[0]
                if re.fullmatch(r"[A-Za-z0-9_-]{43}", token):
                    content = f'''<section class="card perks"><h1>Manage City Perks</h1>
                      <form method="post" action="/perks/manage/access"><input type="hidden" name="key" value="{token}">
                      <button>Open owner dashboard</button></form></section>'''
                    self.send_html(200, page("City Perks owner access", content))
                else:
                    self.send_html(403, page("City Perks owner access", '<section class="card"><h1>Owner access</h1><p>Open City Perks from the Discord owner hub for a private website login link.</p></section>'))
                return
            if path == "/perks":
                self.send_html(200, page("City Perks", city_perks_portal.directory(store.list(public=True))))
                return
            match = re.fullmatch(r"/perks/(CP-[A-Z0-9][A-Z0-9-]{1,16})(?:/(start|scan|qr[.]png|flyer[.]svg|birdy[.]svg|brand[.]webp))?", path)
            offer = store.get(match[1]) if match else None
            action = match[2] if match else None
            if not offer or (offer["state"] != "live" and not (admin and action in ("qr.png", "flyer.svg", "birdy.svg"))):
                self.send_html(404, page("City Perks", '<section class="card"><h1>This offer is unavailable</h1><a class="back" href="/perks">View City Perks</a></section>'))
                return
            code = offer["code"]
            flyer_only = code == FLYER_ONLY_CODE
            public_offer = f"/perks/{code}"
            params = parse_qs(query)
            if action == "scan":
                proof = store.scan_flyer(code, params.get("key", [""])[0])
                if proof:
                    if not admin:
                        store.count_flyer_scan(code)
                    self.redirect(f"{public_offer}?scan=opened",
                                  f"caseys_flyer_access={proof}; Path=/; Max-Age=31536000; HttpOnly; Secure; SameSite=None; Partitioned")
                else:
                    self.redirect(f"{public_offer}?scan=invalid")
                return
            if action == "brand.webp":
                image = store.brand_image(code) if offer["partner_package"] == "premium" else None
                if not image:
                    self.send_error(404)
                    return
                self.send_response(200)
                self.send_header("Content-Type", "image/webp")
                self.send_header("Content-Length", str(len(image)))
                self.send_header("Cache-Control", "no-store")
                self.send_header("X-Content-Type-Options", "nosniff")
                self.end_headers()
                self.wfile.write(image)
                return
            if action == "start":
                if not self.can_use_perk(code):
                    self.redirect(public_offer)
                    return
                if not admin:
                    store.count_start(code)
                location = perk_url("/account", code, "#order") if self.owner() else perk_url("/login", code)
                self.redirect(location, self.perk_cookie(code))
            elif action in ("qr.png", "flyer.svg", "birdy.svg"):
                url = f"{WEBSITE_URL}{public_offer}" + ("" if flyer_only else "?from=qr")
                if flyer_only and action != "birdy.svg":
                    if not admin:
                        self.send_error(403, "Flyer downloads are available in the City Perks owner dashboard.")
                        return
                    url = f"{WEBSITE_URL}{public_offer}/scan?key={store.flyer_key(code)}"
                if action in ("flyer.svg", "birdy.svg"):
                    image, content_type = flyer(offer, url, public_preview=action == "birdy.svg"), "image/svg+xml"
                else:
                    with BytesIO() as output:
                        qrcode.make(url).save(output, format="PNG")
                        image = output.getvalue()
                    content_type = "image/png"
                self.send_response(200)
                self.send_header("Content-Type", content_type)
                self.send_header("X-Content-Type-Options", "nosniff")
                self.send_header("Content-Length", str(len(image)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(image)
            else:
                if not admin:
                    source = "qr" if not flyer_only and params.get("from") == ["qr"] else "offer"
                    store.count_visit(code, source)
                unlocked = self.can_use_perk(code)
                scan_notice = ""
                if flyer_only:
                    if unlocked and params.get("scan") == ["opened"]:
                        scan_notice = "Flyer scanned. Your offer is unlocked."
                    elif not unlocked and params.get("scan") == ["opened"]:
                        scan_notice = "Your browser couldn’t save the unlock. Open the QR link in Safari or Chrome and continue in that browser."
                    elif not unlocked and (params.get("scan") == ["invalid"] or params.get("from") == ["qr"]):
                        scan_notice = "This QR link doesn’t unlock the offer. Ask Tuning Bar for an updated print flyer."
                self.send_html(200, page("City Perks offer", city_perks_portal.offer_page(
                    offer, unlocked=unlocked, signed_in=bool(self.owner()), scan_notice=scan_notice)),
                               self.perk_cookie(code) if not admin and unlocked else None)

        def save_perks_branding(self):
            store = orders.city_perks
            session = self.cookie_value("caseys_perks_admin")
            if not store.verified_session(session):
                self.send_error(403, "Open the City Perks owner dashboard from Discord.")
                return
            try:
                content_type = self.headers.get("Content-Type", "")
                length = int(self.headers.get("Content-Length", "0"))
                if (not content_type.startswith("multipart/form-data;") or self.headers.get("Transfer-Encoding")
                        or not 0 < length <= 4 * 1024 * 1024 + 16384):
                    raise ValueError("Choose an image up to 4 MB and submit the website package form.")
                self.connection.settimeout(10)
                header = f"Content-Type: {content_type}\r\n\r\n".encode("ascii")
                form = BytesParser(policy=policy.default).parsebytes(header + self.rfile.read(length))
                fields, artwork = {}, None
                for part in form.iter_parts():
                    name = part.get_param("name", header="content-disposition")
                    value = part.get_payload(decode=True) or b""
                    if name == "art" and part.get_filename() and value:
                        artwork = value
                    elif name in ("code", "package", "description", "token", "remove_art"):
                        fields[name] = value.decode("utf-8")
                if not valid_form_token(session, fields.get("token", "")):
                    self.send_error(403, "Refresh the City Perks owner dashboard before saving.")
                    return
                if artwork:
                    if len(artwork) > 4 * 1024 * 1024:
                        raise ValueError("Choose an image up to 4 MB.")
                    try:
                        with Image.open(BytesIO(artwork), formats=("JPEG", "PNG", "WEBP")) as image:
                            if image.width * image.height > 20_000_000:
                                raise ValueError("Choose an image smaller than 20 megapixels.")
                            optimized = ImageOps.exif_transpose(image).convert("RGBA")
                            optimized.thumbnail((1600, 1000), Image.Resampling.LANCZOS)
                            with BytesIO() as output:
                                optimized.save(output, format="WEBP", quality=88)
                                artwork = output.getvalue()
                    except (UnidentifiedImageError, OSError, Image.DecompressionBombError):
                        raise ValueError("Choose a readable JPG, PNG or WebP image.") from None
                store.save_branding(fields.get("code", ""), fields.get("package", ""),
                                    fields.get("description", ""), artwork, fields.get("remove_art") == "1")
            except (ValueError, OSError) as exc:
                self.perks_dashboard(session, str(exc), 400)
            else:
                self.redirect("/perks/manage")

        def change_perks(self, path, data):
            store = orders.city_perks
            if path == "/perks/manage/access":
                try:
                    session = store.exchange(data.get("key", ""))
                except ValueError as exc:
                    self.send_html(403, page("City Perks owner access", f'<section class="card"><h1>Open a new link</h1><p>{html.escape(str(exc))}</p></section>'))
                    return
                self.redirect("/perks/manage", f"caseys_perks_admin={session}; Path=/perks; Max-Age=1200; Secure; HttpOnly; SameSite=Lax")
                return
            session = self.cookie_value("caseys_perks_admin")
            if not store.verified_session(session) or not valid_form_token(session, data.get("token", "")):
                self.send_html(403, page("City Perks owner access", '<section class="card"><h1>Owner access expired</h1><p>Open a new owner link in Discord or refresh the dashboard.</p></section>'))
                return
            try:
                if path in ("/perks/manage/create", "/perks/manage/edit"):
                    store.save(*(data.get(field, "") for field in ("code", "name", "category", "amount", "minimum")),
                               create=path.endswith("/create"), kind=data.get("kind", FIXED),
                               claim_limit=data.get("claim_limit"))
                elif path == "/perks/manage/partner":
                    store.save_partner_promo(*(data.get(field, "") for field in ("code", "service", "postal", "contact", "jobs")))
                elif path == "/perks/manage/limits":
                    store.save_limits(*(data.get(field, "") for field in ("code", "audience", "per_customer", "total")))
                elif path == "/perks/manage/state":
                    store.set_state(data.get("code", ""), data.get("state", ""))
                elif path == "/perks/manage/logout":
                    store.logout(session)
                    self.redirect("/perks/manage", "caseys_perks_admin=; Path=/perks; Max-Age=0; Secure; HttpOnly; SameSite=Lax")
                    return
                else:
                    raise ValueError("Unknown City Perks action.")
            except ValueError as exc:
                self.perks_dashboard(session, str(exc), 400)
            else:
                self.redirect("/perks/manage")

        def do_GET(self) -> None:  # noqa: N802
            parsed = urlparse(self.path)
            path = parsed.path
            if path == "/perks" or path.startswith("/perks/"):
                self.show_perks(path, parsed.query)
            elif path == "/kitchen-rush":
                self.kitchen_rush("GET")
            elif path in ("/kitchen-rush.js", "/perk-flyer.js"):
                data = Path(__file__).with_name(path[1:]).read_bytes()
                self.send_response(200)
                self.send_header("Content-Type", "text/javascript; charset=utf-8")
                self.send_header("Content-Length", str(len(data)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(data)
            elif path == "/delivery.js":
                data = b'''document.addEventListener("DOMContentLoaded",()=>{
const q=[...document.querySelectorAll(".deal-qty")],o=document.getElementById("delivery-subtotal"),z=document.getElementById("delivery-total"),f=document.querySelector(".delivery-form"),mode=document.getElementById("fulfillment-type"),loc=document.getElementById("delivery-location"),feeLabel=document.getElementById("order-fee-label"),fee=parseInt(f?.dataset.deliveryFee||"0",10);
const perk = f?.querySelector(".perk-checkout");
const code = f?.querySelector("[name=discount_code]");
const totalLabel = document.getElementById("delivery-total-label");
const perkPreview = document.getElementById("perk-discount-preview");
const pounds = amount => "\\u00a3" + amount.toLocaleString("en-GB");
const currentFee = () => mode?.value === "delivery" ? fee : 0;
const total = () => {
  let subtotal = 0, eligibleMeal = 0;
  const codeMatches = perk && code?.value.trim().toUpperCase() === perk.dataset.perkCode;
  if (perk) perk.hidden = !codeMatches;
  const applyPerk = codeMatches && perk.dataset.perkEligible === "true" && mode?.value !== "instore";
  const cap = Number(perk?.dataset.perkCap || 0);
  q.forEach(input => {
    const quantity = Number.parseInt(input.value, 10) || 0;
    const price = Number(input.dataset.price);
    subtotal += quantity * price;
    if (quantity > 0 && price <= cap) eligibleMeal = Math.max(eligibleMeal, price);
  });
  let discount = 0;
  if (applyPerk) {
    if (perk.dataset.perkKind === "free_meal") discount = eligibleMeal;
    else if (subtotal >= Number(perk.dataset.perkMinimum)) discount = cap;
  }
  if (o) o.textContent = pounds(subtotal);
  if (z) z.textContent = pounds(subtotal + currentFee() - discount);
  if (totalLabel) totalLabel.textContent = discount ? "Estimated total after City Perks:" : "Total before discounts:";
  if (perkPreview) {
    perkPreview.hidden = !discount;
    perkPreview.textContent = discount ? "City Perks discount: -"+pounds(discount)+" | " : "";
  }
};
const syncMode = () => {
  const pickup = mode?.value !== "delivery";
  if (loc) { loc.hidden = pickup; loc.required = !pickup; }
  if (feeLabel) feeLabel.textContent = pickup ? (mode?.value === "instore" ? "In-store charge: FREE" : "Pickup charge: FREE") : "Membership delivery: " + pounds(fee);
  total();
};
q.forEach(x => x.addEventListener("input", total));
code?.addEventListener("input", total);
perk?.querySelector("[data-clear-perk]")?.addEventListener("click", () => {
  code.value = "";
  code.focus();
  total();
});
mode?.addEventListener("change", syncMode);
syncMode();
const bays = f?.querySelector(".bay-picker");
function syncBayPicker() {
    if (!bays) return;
    bays.hidden = bays.disabled = mode.value !== "pickup";
}
mode?.addEventListener("change", syncBayPicker);
syncBayPicker();
function syncBonus() {
    const bonusField = document.getElementById("bonus-offer");
    if (!bonusField) return;
    const eligible = q.some(input => input.name === "qty_" + bonusField.dataset.dealKey && Number(input.value) > 0)
        && (bonusField.dataset.fulfilment === "both" || mode.value === bonusField.dataset.fulfilment);
    bonusField.value = eligible ? bonusField.dataset.revision : "";
    document.getElementById("bonus-checkout").hidden = !eligible;
    document.getElementById("bonus-instructions").hidden = eligible;
}
f?.addEventListener("input", syncBonus);
f?.addEventListener("change", syncBonus);
f?.addEventListener("submit", syncBonus);
f?.addEventListener("bonus-updated", syncBonus);
syncBonus();
document.querySelectorAll(".reorder-button").forEach(b=>b.addEventListener("click",()=>{try{const wanted=JSON.parse(b.dataset.reorder||"{}");q.forEach(x=>x.value=String(wanted[x.name.replace("qty_","")]||0));if(mode){const option=[...mode.options].find(x=>x.value===b.dataset.mode&&!x.disabled);mode.value=option?option.value:"pickup"}syncMode();syncBayPicker();syncBonus();const m=document.getElementById("reorder-message");if(m){m.textContent="Your previous basket is ready below. Check the amounts and press Place Order when ready.";m.classList.add("show")}f?.scrollIntoView({behavior:"smooth",block:"start"})}catch(e){}}));
f?.addEventListener("quick-basket", (event) => {
    const wanted = JSON.parse(event.detail.quickBasket);
    const hasBasket = q.some(input => Number(input.value) > 0);
    if (!hasBasket) {
        q.forEach(input => { input.value = String(wanted[input.name.slice(4)] || 0); });
        const option = [...mode.options].find(item => item.value === event.detail.orderMode && !item.disabled);
        if (option) mode.value = option.value;
        mode.dispatchEvent(new Event("change", {bubbles:true}));
    }
    const message = document.getElementById("reorder-message");
    message.textContent = hasBasket ? "Your existing basket is ready to review." : "Review your basket before placing your order.";
    message.classList.add("show");
    message.scrollIntoView({block:"start"});
});
const send=f?.querySelector('button[type="submit"]');const label=()=>{if(send)send.textContent=mode?.value==="instore"?"Send to Counter - Pay In Store":"Place Order"};mode?.addEventListener("change",label);label();
const tracker=document.querySelector("[data-order-id]");if(!tracker)return;let current=tracker.dataset.orderStatus;
const messages={accepted:"Your order has been accepted!",on_way:"Your driver is on the way!",arrived:"Your Casey\\u2019s Diner driver has arrived and is waiting outside!",ready_for_pickup:"Your order is ready for collection at Casey\\u2019s Diner!",paid:"Your order is complete. Check your loyalty balance for points earned.",cancelled:"Your order was cancelled.",wasted_journey:"A \\u00a3500 Wasted Journey fee has been added to your account. Please contact diner staff."};
setInterval(async()=>{if (location.hash === "#arcade") return;try{const r=await fetch("/order-status",{cache:"no-store"});if(!r.ok)return;const d=await r.json();const eta=document.getElementById("live-estimate");if(eta&&d.eta_text)eta.innerHTML="<strong>Live estimate: "+d.eta_text+"</strong>";if(d.id==tracker.dataset.orderId&&d.status!==current){current=d.status;const toast=document.getElementById("status-toast");let message=messages[d.status]||"Your order status has changed.";if(d.status==="ready_for_pickup"&&tracker.dataset.pickupBay)message="Vehicle pickup is ready. Check in from your bay when parked.";if(d.driver&&!["cancelled","wasted_journey"].includes(d.status))message+=(d.fulfillment_type!=="delivery"?" Handling staff: ":" Driver: ")+d.driver;if(toast){toast.textContent=message;toast.classList.add("show")}document.title="DINER UPDATE: "+message;if(navigator.vibrate)navigator.vibrate([200,100,200]);setTimeout(()=>location.reload(),1800)}}catch(e){}},2000);
});'''
                self.send_response(200)
                self.send_header("Content-Type", "text/javascript; charset=utf-8")
                self.send_header("Content-Length", str(len(data)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(data)
            elif path == "/portal.js":
                data = b'''document.addEventListener("DOMContentLoaded",()=>{
const app = document.getElementById("customer-app");
if (!app) return;
const views = Array.from(app.querySelectorAll("[data-app-view]"));
const tabs = Array.from(app.querySelectorAll('[role="tab"]'));
const names = new Set(views.map(view => view.dataset.appView));
const show = (name) => {
    if (!names.has(name)) name = "home";
    tabs.forEach(tab => {
        const active = tab.dataset.tabTarget === name;
        tab.setAttribute("aria-selected", String(active));
        tab.tabIndex = active ? 0 : -1;
    });
    views.forEach(view => view.classList.toggle("active", view.dataset.appView === name));
};
const fromLocation = () => {
    const hash = location.hash.slice(1);
    if (hash === "pass" || hash === "loyalty" || hash === "reward-points") {
        show("rewards");
        document.getElementById("reward-pass").focus();
        return;
    }
    show(hash);
};
fromLocation();
app.classList.add("app-ready");
window.addEventListener("hashchange", fromLocation);
const navigate = (name) => {
    if (location.hash !== "#" + name) history.pushState(null, "", "#" + name);
    show(name);
    app.scrollIntoView({block: "start"});
};
app.addEventListener("click", event => {
    const control = event.target.closest("[data-tab-target]");
    if (!control) return;
    navigate(control.dataset.tabTarget);
    if (control.hasAttribute("data-quick-basket")) {
        app.querySelector(".delivery-form")?.dispatchEvent(new CustomEvent("quick-basket", {detail: control.dataset}));
    }
    if (control.hasAttribute("data-order-focus")) {
        document.querySelector(".delivery .order-status")?.scrollIntoView({block:"start"});
    }
    if (control.hasAttribute("data-group-focus")) {
        const group = document.getElementById("friends-panel");
        if (group) {
            group.open = true;
            group.scrollIntoView({block:"start"});
        }
    }
    if (control.hasAttribute("data-pass-use")) {
        const reward = document.getElementById("use-diner-pass");
        if (reward) {
            reward.checked = true;
            document.getElementById("pass-checkout").scrollIntoView({block:"center"});
            reward.focus({preventScroll:true});
        }
    }
    if (control.hasAttribute("data-order-history")) {
        const orders = document.getElementById("previous-orders");
        if (orders) {
            orders.open = true;
            orders.scrollIntoView({block: "start"});
        }
    }
});
tabs.forEach((tab, index) => tab.addEventListener("keydown", event => {
    const next = {
        ArrowLeft: (index + tabs.length - 1) % tabs.length,
        ArrowRight: (index + 1) % tabs.length,
        Home: 0,
        End: tabs.length - 1
    }[event.key];
    if (next === undefined) return;
    event.preventDefault();
    navigate(tabs[next].dataset.tabTarget);
    tabs[next].focus();
}));
const friends = document.getElementById("friends-content");
const inviteCount = document.getElementById("friends-invite-count");
let lastGroupRevision;
if (friends && inviteCount) {
    function syncGroupBays(form) {
        const bays = form.querySelector(".bay-picker");
        if (bays) bays.hidden = bays.disabled = form.elements.fulfillment_type.value !== "pickup";
    }
    friends.querySelectorAll(".friends-checkout").forEach(syncGroupBays);
    friends.addEventListener("change", event => {
        const form = event.target.closest(".friends-checkout");
        if (form && event.target.name === "fulfillment_type") syncGroupBays(form);
        const callout = form?.querySelector("[data-group-bonus]");
        if (!callout || event.target.name !== "fulfillment_type") return;
        const mode = callout.dataset.groupBonus;
        const eligible = mode === "both" || mode === event.target.value;
        callout.hidden = !eligible || friends.hasAttribute("data-bonus-hidden");
        form.elements.bonus_offer.value = eligible ? callout.dataset.revision : "";
    });
    const refreshGroups = async () => {
        try {
            const response = await fetch("/group-orders-status", {cache:"no-store"});
            if (!response.ok) return;
            const data = await response.json();
            friends.toggleAttribute("data-bonus-hidden", data.bonus_hidden);
            if (data.bonus_hidden) {
                friends.querySelectorAll("[data-group-bonus]").forEach(callout => { callout.hidden = true; });
            }
            inviteCount.textContent = data.invites ? "Invites waiting (" + data.invites + ")" : "";
            const editing = friends.contains(document.activeElement) ||
                Array.from(friends.querySelectorAll("input, select")).some(field =>
                    field.tagName === "SELECT" ? field.selectedIndex !== 0 :
                    field.type === "radio" ? field.checked !== field.defaultChecked : field.value !== field.defaultValue);
            if (!editing && lastGroupRevision !== data.revision) {
                friends.innerHTML = data.html;
                friends.querySelectorAll(".friends-checkout").forEach(syncGroupBays);
                lastGroupRevision = data.revision;
            }
        } catch (error) {}
    };
    setInterval(refreshGroups, 6000);
}
if (friends) {
    const pickers = new WeakMap();
    const control = node => node.closest(".friend-picker");
    const textbox = picker => picker.querySelector('input[name="friend"]');
    const listbox = picker => picker.querySelector(".friend-options");
    const status = picker => picker.querySelector(".friend-search-status");
    const options = picker => Array.from(listbox(picker).children);
    const collapse = picker => {
        const input = textbox(picker);
        input.setAttribute("aria-expanded", "false");
        input.removeAttribute("aria-activedescendant");
        listbox(picker).hidden = true;
    };
    const highlight = (picker, index) => {
        const rows = options(picker);
        if (!rows.length) return;
        rows.forEach((row, offset) => row.setAttribute("aria-selected", String(offset === index)));
        textbox(picker).setAttribute("aria-activedescendant", rows[index].id);
        rows[index].scrollIntoView({block:"nearest"});
    };
    const choose = (picker, option) => {
        const state = pickers.get(picker);
        if (state) state.abort();
        const input = textbox(picker);
        input.value = option.textContent;
        picker.querySelector('input[name="friend_key"]').value = option.dataset.key;
        collapse(picker);
        status(picker).textContent = option.textContent + " selected.";
        input.focus({preventScroll:true});
    };
    friends.addEventListener("input", event => {
        const picker = control(event.target);
        const input = event.target;
        if (!picker || input !== textbox(picker)) return;
        pickers.get(picker)?.abort();
        const abort = new AbortController();
        pickers.set(picker, abort);
        const term = input.value.trim();
        const list = listbox(picker);
        picker.querySelector('input[name="friend_key"]').value = "";
        list.replaceChildren();
        collapse(picker);
        status(picker).textContent = "";
        if (term.length < 2) return;
        setTimeout(async () => {
            if (abort.signal.aborted) return;
            try {
                const group = input.form.elements.group_id.value;
                const params = new URLSearchParams({group, q:term});
                const response = await fetch("/friend-suggestions?" + params, {signal:abort.signal});
                if (abort.signal.aborted || !picker.isConnected || document.activeElement !== input) return;
                if (!response.ok) {
                    status(picker).textContent = "Suggestions unavailable. Try again shortly.";
                    return;
                }
                const result = await response.json();
                if (abort.signal.aborted || document.activeElement !== input) return;
                result.matches.forEach((match, index) => {
                    const option = document.createElement("div");
                    option.id = list.id + "-" + index;
                    option.role = "option";
                    option.setAttribute("aria-selected", "false");
                    option.dataset.key = match.key;
                    option.textContent = match.label;
                    list.append(option);
                });
                list.hidden = !list.children.length;
                input.setAttribute("aria-expanded", String(!list.hidden));
                status(picker).textContent = list.hidden ? "No matching accounts." : list.children.length + " suggestions.";
            } catch (error) {
                if (!abort.signal.aborted) status(picker).textContent = "Suggestions unavailable. Try again shortly.";
            }
        }, 225);
    });
    friends.addEventListener("keydown", event => {
        const picker = control(event.target);
        if (!picker || event.target !== textbox(picker)) return;
        if (event.key === "Escape") {
            pickers.get(picker)?.abort();
            collapse(picker);
            return;
        }
        const rows = options(picker);
        if (!rows.length || listbox(picker).hidden) return;
        const selected = rows.findIndex(row => row.getAttribute("aria-selected") === "true");
        if (event.key === "ArrowDown" || event.key === "ArrowUp") {
            event.preventDefault();
            const index = event.key === "ArrowDown" ? (selected + 1) % rows.length :
                selected <= 0 ? rows.length - 1 : selected - 1;
            highlight(picker, index);
        } else if (event.key === "Enter" && selected >= 0) {
            event.preventDefault();
            choose(picker, rows[selected]);
        }
    });
    friends.addEventListener("mousedown", event => {
        if (event.target.closest(".friend-options [role=option]")) event.preventDefault();
    });
    friends.addEventListener("click", event => {
        const option = event.target.closest(".friend-options [role=option]");
        if (option) choose(control(option), option);
    });
    friends.addEventListener("focusout", event => {
        const picker = control(event.target);
        if (picker) collapse(picker);
    });
}
const passPanel = app.querySelector(".pass-panel");
const passOrderForm = app.querySelector(".delivery-form");
const basketSnapshot = () => passOrderForm
    ? new URLSearchParams(new FormData(passOrderForm)).toString() : "";
const initialBasket = basketSnapshot();
if (passPanel) setInterval(async () => {
    const current = location.hash.slice(1);
    if (!["rewards", "pass", "loyalty", "reward-points"].includes(current)) return;
    try {
        const response = await fetch("/diner-pass-status", {cache:"no-store"});
        if (!response.ok) return;
        const state = await response.json();
        if (location.hash === "#" + current &&
            (String(state.stamps) !== passPanel.dataset.passStamps ||
             String(state.order_id || "") !== passPanel.dataset.passOrder)) {
            // A refresh could discard a basket in the hidden Order tab.
            if (basketSnapshot() === initialBasket) location.reload();
        }
    } catch (error) {}
}, 5000);
document.getElementById("rating-later")?.addEventListener("click",()=>document.getElementById("rating-popup")?.remove());
document.getElementById("crew-copy")?.addEventListener("click", async () => {
    const code = document.getElementById("crew-code");
    const status = document.getElementById("crew-copy-status");
    try {
        await navigator.clipboard.writeText(code.value);
        status.textContent = "Code copied.";
    } catch {
        code.focus();
        code.select();
        status.textContent = "Code selected. Use Copy on your device.";
    }
});
const homeBonus = document.getElementById("home-bonus");
const orderBonus = document.getElementById("order-bonus");
let homeBonusRevision;
let orderBonusRevision;
let bonusLoading = false;
async function refreshBonus() {
    if (bonusLoading || document.hidden || !["", "#home", "#order"].includes(location.hash)) return;
    bonusLoading = true;
    try {
        const response = await fetch("/daily-bonus-status", {cache:"no-store"});
        if (!response.ok) return;
        const state = await response.json();
        if (homeBonusRevision !== state.revision && (state.hidden || !homeBonus.contains(document.activeElement))) {
            homeBonus.innerHTML = state.home;
            homeBonusRevision = state.revision;
        }
        // Keep terms that have already been shown for an eligible basket until it changes.
        document.querySelectorAll("[data-order-bonus-record]").forEach(record => { record.hidden = state.offline; });
        if (orderBonus) orderBonus.hidden = state.hidden;
        if (orderBonus && orderBonusRevision !== state.revision && !document.getElementById("bonus-offer")?.value) {
            orderBonus.innerHTML = state.checkout;
            orderBonusRevision = state.revision;
            orderBonus.closest("form").dispatchEvent(new Event("bonus-updated"));
        }
    } catch (error) {
        // Keep the current display if the connection drops.
    } finally {
        bonusLoading = false;
    }
}
setInterval(refreshBonus, 15000);
const reason=document.getElementById("low-rating-reason"),reasonSelect=reason?.querySelector("select");document.querySelectorAll('input[name="rating"]').forEach(x=>x.addEventListener("change",()=>{const low=parseInt(x.value,10)<=2;reason?.classList.toggle("show",low);if(reasonSelect)reasonSelect.required=low}));
const banner=document.getElementById("customer-announcement"),bannerLabel=document.getElementById("announcement-label"),bannerMessage=document.getElementById("announcement-message"),bannerLabels={info:"Diner Update",promo:"Special Offer",urgent:"Important Notice"};
const refreshBanner=async()=>{try{const r=await fetch("/announcement-status",{cache:"no-store"});if(!r.ok)return;const d=await r.json();if(!banner)return;banner.hidden=!d.active;if(d.active){const style=bannerLabels[d.style]?d.style:"info";banner.className="customer-banner banner-"+style;if(bannerLabel)bannerLabel.textContent=bannerLabels[style];if(bannerMessage)bannerMessage.textContent=d.message||""}}catch(e){}};setInterval(refreshBanner,5000);
document.querySelectorAll(".live-action-form").forEach(form=>form.addEventListener("submit",()=>{const button=form.querySelector('button[type="submit"]');if(button){button.disabled=true;button.textContent="Sending to staff..."}}));
function syncStaffStatus(state) {
    app.toggleAttribute("data-no-staff", !state.staff_available);
    const badge = app.querySelector(".quick-service");
    if (state.service_mode === "closed") {
        badge.className = "quick-service quick-closed";
        badge.textContent = "CLOSED";
    } else if (!state.staff_available) {
        badge.className = "quick-service quick-closed";
        badge.textContent = "NO STAFF ON DUTY";
    } else if (state.service_mode === "pickup_only" || state.service_mode === "delivery_paused") {
        badge.className = "quick-service quick-pickup";
        badge.textContent = "PICKUP ONLY";
    } else if (state.service_mode === "busy") {
        badge.className = "quick-service quick-busy";
        badge.textContent = "BUSY | OPEN";
    } else {
        badge.className = "quick-service quick-open";
        badge.textContent = "DELIVERY OPEN";
    }
}
setInterval(async()=>{if (location.hash === "#arcade") return;try{const r=await fetch("/service-status",{cache:"no-store"});if(!r.ok)return;const d=await r.json(),toast=document.getElementById("service-toast");syncStaffStatus(d);const actionChanged=d.action_id&&String(d.action_id)===app.dataset.actionId&&d.action_status!==app.dataset.actionStatus;const rewardChanged=d.reward_id&&String(d.reward_id)===app.dataset.rewardId&&d.reward_status!==app.dataset.rewardStatus;if(actionChanged||rewardChanged){if(toast){toast.textContent=actionChanged?(d.action_message||"diner staff updated your request."):(d.reward_message||"Your reward request was updated.");toast.classList.add("show")}if(navigator.vibrate)navigator.vibrate([150,80,150]);setTimeout(()=>location.reload(),2200)}}catch(e){}},3000);
});'''
                self.send_response(200)
                self.send_header("Content-Type", "text/javascript; charset=utf-8")
                self.send_header("Content-Length", str(len(data)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(data)
            elif path == "/raffle.js":
                data = b'''document.addEventListener("DOMContentLoaded", () => {
    const board = document.querySelector("[data-raffle-id]");
    if (!board) return;
    const timer = board.querySelector("[data-raffle-deadline]");
    const deadline = timer ? Date.parse(timer.dataset.raffleDeadline) : Infinity;
    const expired = () => Date.now() >= deadline;
    let refreshChoice;
    if (timer) {
        const digits = timer.querySelector("[data-raffle-clock]");
        const tick = () => {
            const seconds = Math.max(0, Math.ceil((deadline - Date.now()) / 1000));
            const days = Math.floor(seconds / 86400);
            const hours = Math.floor(seconds / 3600) % 24;
            const minutes = Math.floor(seconds / 60) % 60;
            const pad = value => String(value).padStart(2, "0");
            digits.textContent = seconds
                ? days + "d " + pad(hours) + "h " + pad(minutes) + "m " + pad(seconds % 60) + "s"
                : "Entries closed";
            if (!seconds) {
                timer.firstElementChild.hidden = true;
                board.querySelector(".raffle-state").textContent = "Entries closed";
                refreshChoice?.();
            }
        };
        tick();
        setInterval(tick, 1000);
    }
    const form = board.querySelector(".raffle-form");
    const boxes = [...board.querySelectorAll(".raffle-form input[type=checkbox]")];
    if (form) {
        const max = Number(form.dataset.max);
        const price = Number(form.dataset.price);
        const total = document.getElementById("raffle-choice-total");
        const submit = form.querySelector("button[type=submit]");
        const sync = () => {
            const closed = expired();
            const count = boxes.filter(input => input.checked).length;
            boxes.forEach(input => { input.disabled = closed || (!input.checked && count >= max); });
            total.textContent = count
                ? count + (count === 1 ? " number" : " numbers") + " / " + max
                    + " selected | \\u00a3" + (count * price).toLocaleString("en-GB")
                : "Choose up to " + max + (max === 1 ? " number" : " numbers");
            submit.disabled = closed || !count;
        };
        refreshChoice = sync;
        form.addEventListener("change", sync);
        form.addEventListener("submit", event => { if (expired()) event.preventDefault(); });
        sync();
    }
    setInterval(async () => {
        if (location.hash !== "#raffle" || document.hidden) return;
        try {
            const response = await fetch("/raffle-status", {cache:"no-store"});
            if (!response.ok) return;
            const state = await response.json();
            if (location.hash !== "#raffle") return;
            const current = board.dataset;
            const differentDraw = String(state.id) !== current.raffleId || state.status !== current.raffleStatus;
            const entryChanged = String(state.confirmed) !== current.raffleConfirmed
                || String(state.pending) !== current.rafflePending;
            if (differentDraw || (entryChanged && !boxes.some(input => input.checked))) location.reload();
        } catch {
            // Keep the current number board during a temporary connection issue.
        }
    }, 5000);
});'''
                self.send_response(200)
                self.send_header("Content-Type", "text/javascript; charset=utf-8")
                self.send_header("Content-Length", str(len(data)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(data)
            elif path == "/daily-bonus-status":
                owner = self.owner()
                if not owner:
                    self.send_json(401, {"error": "login_required"})
                    return
                offer = orders.daily_bonus.today(owner)
                ordering_open = orders.service_mode()["mode"] != "closed" and orders.configured() and not orders.outstanding_fee(owner)
                active = active_order_in(orders.summary(owner))
                delivery_open = orders.service_mode()["mode"] in ("open", "busy")
                home = daily_bonus_panel(offer, orders.daily_bonus.next_offer(), ordering_open, active, delivery_open) if not active else ""
                checkout = bonus_checkout(offer)
                revision = hashlib.sha256((home + checkout).encode()).hexdigest()
                self.send_json(200, {"home": home, "checkout": checkout, "revision": revision,
                                     "hidden": offer["state"] in ("hidden", "offline"),
                                     "offline": offer["state"] == "offline"})
            elif path == "/announcement-status":
                if not self.owner():
                    self.send_json(401, {"error": "login_required"})
                    return
                announcement = orders.customer_announcement()
                self.send_json(200, {"active": bool(announcement.get("active")),
                                     "style": announcement.get("style") or "info",
                                     "message": announcement.get("message") or ""})
            elif path == "/raffle-status":
                if not self.owner():
                    self.send_json(401, {"error": "login_required"})
                    return
                raffle = raffles.current()
                self.send_json(200, ({"id": raffle["id"], "status": raffle_entry_status(raffle),
                                      "confirmed": raffle["confirmed_numbers"],
                                      "pending": raffle["pending_numbers"]}
                                     if raffle else {"id": None, "status": "none", "confirmed": 0, "pending": 0}))
            elif path == "/friend-suggestions":
                owner = self.owner()
                if not owner:
                    self.send_json(401, {"error": "login_required"})
                    return
                if not friend_lookup_limit.allowed(owner):
                    self.send_json(429, {"error": "slow_down"})
                    return
                query = parse_qs(parsed.query)
                group_id = query.get("group", [""])[0][:20]
                term = query.get("q", [""])[0][:61]
                self.send_json(200, {"matches": friend_orders.suggestions(owner, group_id, term)})
            elif path == "/group-orders-status":
                owner = self.owner()
                customer = db.get_customer(owner) if owner else None
                if not customer:
                    self.send_json(401, {"error": "login_required"})
                    return
                groups = friend_orders.view(owner)
                delivery_open = bool(orders.service_mode()["mode"] in ("open", "busy"))
                fee = customer["membership"]["delivery_fee"]
                offer = orders.daily_bonus.today(owner)
                rendered = render_groups(groups, owner, make_form_token(owner), delivery_open, fee, offer)
                revision = hashlib.sha256(repr((groups, delivery_open, fee, offer)).encode()).hexdigest()
                self.send_json(200, {"invites": sum(g["my_state"] == "invited" for g in groups),
                                     "html": rendered, "revision": revision,
                                     "bonus_hidden": offer["state"] in ("hidden", "offline")})
            elif path == "/diner-pass-status":
                owner = self.owner()
                if not owner:
                    self.send_json(401, {"error": "login_required"})
                    return
                self.send_json(200, orders.diner_pass_status(owner))
            elif path == "/order-status":
                owner = self.owner()
                if not owner:
                    self.send_json(401, {"error": "login_required"})
                    return
                rows = orders.summary(owner)
                row = active_order_in(rows) or (rows[0] if rows else None)
                estimate = orders.order_estimate(row["id"]) if row else {"queue_position": 0, "eta_text": ""}
                self.send_json(200, ({"id": str(row["id"]), "status": row["status"],
                                      "driver": row.get("assigned_driver_name") or "",
                                      "fulfillment_type": row.get("fulfillment_type") or "delivery",
                                      "queue_position": estimate["queue_position"], "eta_text": estimate["eta_text"]}
                                     if row else {"id": None, "status": "none", "driver": ""}))
            elif path == "/service-status":
                owner = self.owner()
                if not owner:
                    self.send_json(401, {"error": "login_required"})
                    return
                action_rows = services.customer_actions(owner, 1)
                action = action_rows[0] if action_rows else None
                rewards = services.reward_requests(owner, 1)
                reward = rewards[0] if rewards else None
                action_message = ""
                if action:
                    action_message = action.get("staff_response") or ("diner staff declined your request." if action["status"] == "declined" else "Your request is waiting for staff.")
                self.send_json(200, {"staff_available": orders.staff_available(), "service_mode": orders.service_mode()["mode"],
                    "action_id": action["id"] if action else None,
                    "action_status": action["status"] if action else "none", "action_message": action_message,
                    "reward_id": reward["id"] if reward else None,
                    "reward_status": reward["status"] if reward else "none",
                    "reward_message": "Your reward request has been updated."})
            elif path == "/health":
                data = json.dumps({"status": "ok"}).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)
            elif path in ("/account", "/card"):
                self.show_account(parse_qs(parsed.query).get("perk", [""])[0])
            elif path == "/staff-reset":
                query = parse_qs(parsed.query)
                name = query.get("name", [""])[0][:60]
                code = query.get("code", [""])[0][:100]
                if not name or not code:
                    self.send_html(400, login_page("That password-reset link is incomplete."))
                else:
                    self.send_html(200, staff_reset_page(name, code))
            elif path == "/menu":
                partner = self.requested_perk(parse_qs(parsed.query).get("perk", [""])[0])
                self.send_html(200, menu_page(partner["code"] if partner and partner["state"] == "live" else ""))
            elif path in ("/raffle-yagiza.webp", "/christmas-at-caseys.webp", "/christmas-garland.webp", "/city-perks-diner.webp"):
                data = Path(__file__).with_name(path[1:]).read_bytes()
                self.send_response(200)
                self.send_header("Content-Type", "image/webp")
                self.send_header("Cache-Control", "public, max-age=86400")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)
            elif path in ("/caseys-menu.jpg", "/tuning-bar-brand.jpg"):
                data = Path(__file__).with_name(path[1:]).read_bytes()
                self.send_response(200)
                self.send_header("Content-Type", "image/jpeg")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)
            elif path == "/home":
                partner = self.requested_perk(parse_qs(parsed.query).get("perk", [""])[0])
                code = partner["code"] if partner and partner["state"] == "live" else ""
                self.send_html(200, page("Casey’s Diner", f'''<section class="card diner-home">
                  <h1>Welcome to Casey’s Diner</h1><p>Sign in to order food or use your loyalty points.</p>
                  <a class="back" href="{perk_url("/menu", code)}">View meal deals</a>
                  <a class="back" href="{perk_url("/login", code)}">Log in</a>
                  <a class="back" href="{html.escape(perk_url("/login?tab=register", code))}">Sign up</a>
                </section>'''))
            elif path in ("/diner-icon.png", "/favicon.ico", "/snr-logo.png", "/snr-logo.jpg"):
                data = Path(__file__).with_name("diner-icon.png").read_bytes()
                self.send_response(200)
                self.send_header("Content-Type", "image/png")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)
            elif path == "/diner.css":
                data = Path(__file__).with_name("diner.css").read_bytes()
                self.send_response(200)
                self.send_header("Content-Type", "text/css; charset=utf-8")
                self.send_header("Cache-Control", "no-cache")
                self.send_header("X-Content-Type-Options", "nosniff")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)
            elif path in ("/", "/login"):
                partner = self.requested_perk(parse_qs(parsed.query).get("perk", [""])[0])
                if partner and partner["state"] != "live":
                    partner = None
                if self.owner():
                    destination = perk_url("/account", partner["code"], "#order") if partner else "/account"
                    self.redirect(destination)
                else:
                    registering = parse_qs(parsed.query).get("tab") == ["register"]
                    self.send_html(200, login_page(registering=registering, partner=partner,
                                                   crew_enabled=not registering or bool(accounts.crew.settings()["active"])))
            else:
                self.send_html(404, login_page("Page not found."))

        def do_POST(self) -> None:  # noqa: N802
            if urlparse(self.path).path == "/kitchen-rush":
                if self.headers.get("Sec-Fetch-Site") in ("cross-site", "same-site"):
                    self.send_json(403, {"error": "Open Kitchen Rush from Casey’s Diner."})
                    return
                self.kitchen_rush("POST")
                return
            if not limiter.allowed(self.address()):
                self.send_html(429, page("Please wait", '<section class="card"><h1>Please wait one minute and try again.</h1></section>'))
                return
            path, data = urlparse(self.path).path, {}
            try:
                if path == "/perks/manage/branding":
                    self.save_perks_branding()
                    return
                data = self.read_form()
                if path.startswith("/perks/manage/"):
                    self.change_perks(path, data)
                elif path == "/login":
                    token = accounts.login(data.get("name", ""), data.get("password", ""))
                    partner = self.requested_perk(data.get("perk", ""))
                    destination = perk_url("/account", partner["code"], "#order") if partner else "/account"
                    self.redirect(destination, self.session_cookie(token))
                elif path == "/request-access":
                    if data.get("password", "") != data.get("confirm", ""):
                        raise ValueError("The two passwords do not match.")
                    result = accounts.request_access(
                        data.get("name", ""), data.get("password", ""),
                        data.get("security_question", ""), data.get("security_answer", ""), data.get("crew_code", ""),
                    )
                    partner = self.requested_perk(data.get("perk", ""))
                    login_url = perk_url("/login", partner["code"] if partner else "")
                    self.send_html(200, page("Account created", f'''<section class="card"><div class="label">Account created</div><h1>You’re ready to go!</h1><p>The Casey’s Diner account for <strong>{html.escape(result["customer_name"])}</strong> is active now.</p><div class="notice">You can log in immediately using the password you just chose. diner staff have been notified, but no approval is required.</div><a class="back" href="{login_url}">Log in to my account</a></section>'''))
                elif path == "/reset-password":
                    if data.get("password", "") != data.get("confirm", ""):
                        raise ValueError("The two passwords do not match.")
                    accounts.reset_with_answer(
                        data.get("name", ""), data.get("security_question", ""),
                        data.get("security_answer", ""), data.get("password", ""),
                    )
                    self.send_html(200, page("Password reset", '''<section class="card"><div class="label">Password updated</div><h1>Your new password is ready</h1><p>All older website sessions were signed out for your protection.</p><a class="back" href="/">Log in</a></section>'''))
                elif path == "/staff-reset":
                    if data.get("password", "") != data.get("confirm", ""):
                        raise ValueError("The two passwords do not match.")
                    accounts.set_password(
                        data.get("name", ""), data.get("code", ""), data.get("password", ""))
                    self.send_html(200, page("Password reset", '''<section class="card"><div class="label">Password updated</div><h1>Your new password is ready</h1><p>The private reset link has now expired and all older sessions remain signed out.</p><a class="back" href="/">Log in to my card</a></section>'''))
                elif path == "/logout":
                    accounts.logout(self.session_token())
                    self.redirect("/", "caseys_session=; Path=/; Max-Age=0; HttpOnly; Secure; SameSite=None; Partitioned")
                elif path == "/set-security":
                    owner = self.owner()
                    if not owner:
                        raise ValueError("Your login has expired. Please log in again.")
                    key = data.get("security_request_key", "")
                    if not valid_form_token(owner, key):
                        raise ValueError("This form has expired. Refresh your account and try again.")
                    accounts.set_security_authenticated(
                        owner, data.get("security_question", ""), data.get("security_answer", ""))
                    self.send_html(200, page("Recovery protected", '''<section class="card"><h1>Memorable answer saved</h1><p>You can now use it from the login screen if you forget your password.</p><a class="back" href="/account">Back to my account</a></section>'''))
                elif path == "/birthday":
                    owner = self.owner()
                    if not owner:
                        raise ValueError("Your login has expired. Please log in again.")
                    if not valid_form_token(owner, data.get("birthday_request_key", "")):
                        raise ValueError("This form has expired. Refresh your account and try again.")
                    result = orders.set_birthday_authenticated(
                        owner, data.get("birthday_month", ""), data.get("birthday_day", ""))
                    self.send_html(200, page("Birthday saved", f'''<section class="card"><div class="label">Birthday Reward</div><h1>🎂 {html.escape(result["date"])} saved</h1><p>Your annual <strong>{html.escape(result["reward"] or "birthday reward")}</strong> will appear automatically when it is available.</p><div class="notice">For account security, a newly saved birthday must be on the account for seven days before it can produce a reward.</div><a class="back" href="/account#home">Back to my account</a></section>'''))
                elif path == "/raffle-request":
                    owner = self.owner()
                    if not owner:
                        raise ValueError("Your login has expired. Please log in again.")
                    key = data.get("raffle_request_key", "")
                    if not valid_form_token(owner, key):
                        raise ValueError("This raffle form has expired. Refresh your account and try again.")
                    numbers = [int(name.split("_", 1)[1]) for name, value in data.items()
                               if name.startswith("number_") and value]
                    result = raffles.request(owner, numbers, key)
                    chosen = ", ".join(str(number) for number in result["numbers"])
                    self.send_html(200, page("Raffle numbers reserved", f'''<section class="card"><div class="label">🎟️ RAFFLE REQUEST #{int(result["id"])}</div><h1>Your numbers are reserved</h1><p><strong>{chosen}</strong></p><p>Total to pay: <strong>£{int(result["total_price"]):,}</strong></p><div class="notice">Please pay diner staff in-store. Your numbers will enter the draw once staff confirm your payment.</div><a class="back" href="/account#raffle">Back to the raffle</a></section>'''))
                elif path == "/group-order":
                    owner = self.owner()
                    if not owner or not valid_form_token(owner, data.get("group_token", "")):
                        raise ValueError("Refresh your account before changing a group order.")
                    friend_orders.change(owner, data.get("group_action", ""), data,
                                                   orders.staff_available())
                    self.redirect("/account#order")
                    return
                elif path == "/pickup-checkin":
                    owner = self.owner()
                    if not owner or not valid_form_token(owner, data.get("checkin_token", "")):
                        raise ValueError("Refresh your Order tab to check in.")
                    orders.check_in_bay(owner, int(data.get("order_id", "")), data.get("pickup_bay", ""))
                    self.redirect("/account#order")
                    return
                elif path == "/order":
                    owner = self.owner()
                    if not owner:
                        raise ValueError("Your login has expired. Please log in again.")
                    key = data.get("order_request_key", "")
                    if not valid_form_token(owner, key):
                        raise ValueError("This order form has expired. Refresh your account and try again.")
                    fulfillment_type = data.get("fulfillment_type", "delivery").strip().lower()
                    quantities = {deal_key: data.get("qty_" + deal_key, "0") for deal_key in DEALS}
                    result = orders.create_cart_authenticated(
                        owner, quantities, data.get("postal", ""), key, data.get("notes", ""),
                        data.get("discount_code", ""), fulfillment_type, data.get("voucher_code", ""),
                        diner_pass_reward=data.get("use_diner_pass", ""), bonus_offer=data.get("bonus_offer", ""),
                        pickup_bay=data.get("pickup_bay", ""), flyer_proof=self.cookie_value("caseys_flyer_access"))
                    if fulfillment_type == "instore":
                        self.redirect("/account#order")
                        return
                    lines = "".join(
                        f'<li>{item["quantity"]} × {html.escape(item["name"])} — £{item["line_total"]:,}'
                        f'{" · 1 meal covered by City Perks" if item.get("city_perks_free_unit") else ""}</li>'
                        for item in orders.items(result)
                    )
                    note = f'<p>Order note: <strong>{html.escape(result["notes"])}</strong></p>' if result.get("notes") else ""
                    discount_code = result.get("discount_code") or ""
                    discount_label = "City Perks discount" if discount_code.startswith("CP-") else "Discount"
                    discount_line = (f'<p>{discount_label} ({html.escape(discount_code)}): <strong>−£{int(result["discount_amount"]):,}</strong></p>'
                                     if int(result.get("discount_amount") or 0) else "")
                    birthday_line = (f'<p>🎂 Birthday reward: <strong>−£{int(result["birthday_discount"]):,}</strong></p>'
                                     if int(result.get("birthday_discount") or 0) else "")
                    pickup = (result.get("fulfillment_type") or "delivery") == "pickup"
                    fee_text = "FREE" if int(result.get("delivery_fee") or 0) == 0 else f'£{int(result["delivery_fee"]):,}'
                    fee_label = "Pickup charge" if pickup else f'{html.escape(result.get("membership_level") or "Regular")} delivery'
                    place = ("Collection: <strong>Casey’s Diner</strong>" if pickup else
                             f'Delivery location: <strong>{html.escape(result["postal"])}</strong>')
                    icon_title = "🛍️ Pickup order sent" if pickup else "🚗 Delivery order sent"
                    if result.get("pickup_bay"):
                        icon_title = "Vehicle pickup order sent"
                        place = f'Collection: <strong>Bay {result["pickup_bay"]}</strong> outside Casey’s Diner. Open Track my order to check in once parked.'

                    self.send_html(200, page("Order received", f'''<section class="card"><div class="label">{icon_title}</div><h1>Order #{result["id"]}</h1><ul>{lines}</ul><p>Food subtotal: <strong>£{int(result["subtotal"]):,}</strong></p>{discount_line}{birthday_line}{pass_reward_line(result)}{order_bonus_line(orders, result, orders.daily_bonus.visible())}<p>{fee_label}: <strong>{fee_text}</strong></p><p>{'No payment needed' if result["price"] == 0 else 'Total to pay'}: <strong>£{int(result["price"]):,}</strong></p><p>{place}</p>{note}<div class="notice"><strong>Please allow 5–7 minutes for your order to be confirmed.</strong><br>Choose Track my order for live updates.<br><br>After staff confirm payment, eligible loyalty points are added to your account automatically.</div><div class="rush-actions"><a class="back" href="/account#order">Track my order</a><a class="back" href="/account#arcade">Play Kitchen Rush</a></div></section>'''))
                elif path == "/review":
                    owner = self.owner()
                    if not owner:
                        raise ValueError("Your login has expired. Please log in again.")
                    if not valid_form_token(owner, data.get("review_request_key", "")):
                        raise ValueError("This rating form has expired. Refresh your account and try again.")
                    result = orders.create_review_authenticated(
                        owner, data.get("order_id", ""), data.get("rating", ""),
                        data.get("comment", ""), data.get("issue_category", ""))
                    stars = "★" * int(result["rating"]) + "☆" * (5 - int(result["rating"]))
                    subject = "pickup experience" if result["fulfillment_type"] == "pickup" else "driver"
                    self.send_html(200, page("Thanks for your rating", f'''<section class="card"><div class="label">Review received</div><h1>Thank you! <span class="stars">{stars}</span></h1><p>Your {subject} rating for <strong>{html.escape(result["staff_name"])}</strong> has been recorded.</p><div class="notice">diner staff have been notified. Each completed order can only be rated once.</div><a class="back" href="/account#order">Back to my orders</a></section>'''))
                elif path == "/support":
                    owner = self.owner()
                    if not owner:
                        raise ValueError("Your login has expired. Please log in again.")
                    if not valid_form_token(owner, data.get("support_request_key", "")):
                        raise ValueError("This help form has expired. Refresh your account and try again.")
                    result = orders.create_support_authenticated(
                        owner, data.get("order_id", ""), data.get("issue_type", ""),
                        data.get("details", ""))
                    self.send_html(200, page("Problem sent", f'''<section class="card"><div class="label">Order #{int(result["order_id"])} help</div><h1>We’ve told diner staff</h1><div class="notice">Your problem is safely logged. Staff will review it and mark it resolved after helping you.</div><a class="back" href="/account#order">Back to my orders</a></section>'''))
                elif path == "/customer-action":
                    owner = self.owner()
                    if not owner:
                        raise ValueError("Your login has expired. Please log in again.")
                    key = data.get("service_request_key", "")
                    if not valid_form_token(owner, key):
                        raise ValueError("This request has expired. Refresh your account and try again.")
                    result = services.create_action(owner, data.get("action_type", ""),
                        data.get("order_id", "") or None, data.get("details", ""), key)
                    self.send_html(200, page("Request sent", f'''<section class="card"><div class="label">Live Action #{int(result["id"])}</div><h1>diner staff have been notified</h1><div class="notice">Your request is in the staff inbox. Its result will appear on your account.</div><a class="back" href="/account#home">Back to my account</a></section>'''))
                elif path == "/pass-exchange":
                    owner = self.owner()
                    if not owner or not valid_form_token(owner, data.get("pass_token", "")):
                        raise ValueError("Refresh Rewards before exchanging points.")
                    orders.exchange_pass_point_balance(owner, data.get("nonce", ""), data.get("point_cost", ""))
                    self.redirect("/account#rewards")
                elif path == "/reward-choice":
                    self.redirect("/account#rewards")
                else:
                    self.send_html(404, login_page("Page not found."))
            except (ValueError, UnicodeError, KeyError) as exc:
                if self.owner():
                    partner = self.requested_perk(data.get("discount_code", "")) if path == "/order" else None
                    back_url = perk_url("/account", partner["code"] if partner else "", "#order" if path == "/order" else "")
                    self.send_html(400, page("Could not complete request", f'<section class="card"><h1>Could not complete that request</h1><div class="notice">{html.escape(str(exc))}</div><a class="back" href="{back_url}">Back to my account</a></section>'))
                else:
                    self.send_html(400, login_page(str(exc), data.get("name", ""), registering=path == "/request-access",
                                                 crew_enabled=bool(accounts.crew.settings()["active"]), crew_code=data.get("crew_code", ""),
                                                 partner=self.requested_perk(data.get("perk", ""))))

        def log_message(self, format: str, *args: object) -> None:
            return

    server = ThreadingHTTPServer(("0.0.0.0", port), Handler)
    server.daemon_threads = True
    Thread(target=server.serve_forever, name="snr-loyalty-web", daemon=True).start()
    return server
