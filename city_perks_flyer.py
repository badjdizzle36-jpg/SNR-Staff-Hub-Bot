"""Generate a printable partner flyer with its real campaign QR."""
from html import escape

import qrcode

from city_perks import FLYER_ONLY_CODE, FREE_MEAL, use_policy


def flyer(offer, url, *, landscape=False):
    qr = qrcode.QRCode(border=4)
    qr.add_data(url)
    qr.make(fit=True)
    matrix = qr.get_matrix()
    path = "".join(f"M{x} {y}h1v1h-1z" for y, row in enumerate(matrix) for x, dark in enumerate(row) if dark)
    dimension = len(matrix)
    is_free = offer["kind"] == FREE_MEAL
    amount = offer["amount"]
    title = ("FIRST MEAL FREE" if offer["first_order_only"] else "FREE MEAL DEAL") if is_free else f"£{amount:,} OFF"
    subtitle = (f"One meal deal, up to £{amount:,}" if is_free
                else f'On food orders of £{offer["minimum"]:,} or more')
    cap = offer["claim_limit"]
    limits = use_policy(offer)
    if cap is not None:
        limits += f" · {cap:,} total claims"

    partner = f"Casey’s Diner × {offer['name']}"
    flyer_only = offer["code"] == FLYER_ONLY_CODE
    if landscape:
        return birdy_layout(title, subtitle, limits, partner, offer["code"], path, dimension, flyer_only=flyer_only)
    partner_size = min(34, 920 // len(partner) + 5)
    footer = "Keep this flyer to unlock the offer" if flyer_only else f'Code {escape(offer["code"])}'
    return f'''<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 900 1125" width="900" height="1125"
      role="img" aria-label="{escape(title)} at Casey’s Diner">
      <defs><linearGradient id="back" x2="0.85" y2="1">
        <stop stop-color="#321923"/><stop offset=".55" stop-color="#142624"/><stop offset="1" stop-color="#111413"/>
      </linearGradient></defs>
      <rect width="900" height="1125" fill="url(#back)"/>
      <rect x="28" y="28" width="844" height="1069" rx="28" fill="none" stroke="#bd9660" stroke-width="2"/>
      <g text-anchor="middle" font-family="Arial, sans-serif">
        <text x="450" y="130" font-size="24" font-weight="bold" letter-spacing="7" fill="#f0cc8b">CASEY’S CITY PERKS</text>
        <text x="450" y="203" font-size="{partner_size}" fill="#fff1d4">{escape(partner)}</text>
        <path d="M120 259H780M120 470H780" stroke="#bd9660" stroke-width="2"/>
        <text x="450" y="357" font-family="Georgia, serif" font-weight="bold" font-size="72" fill="#fff1d4">{escape(title)}</text>
        <text x="450" y="418" font-size="29" fill="#f0cc8b">{escape(subtitle)}</text>
        <text x="450" y="559" font-weight="bold" font-size="27" letter-spacing="4" fill="#fff1d4">SCAN TO CLAIM</text>
        <svg x="298" y="593" width="304" height="304" viewBox="0 0 {dimension} {dimension}">
          <rect width="{dimension}" height="{dimension}" fill="#fff"/>
          <path d="{path}" fill="#161616" shape-rendering="crispEdges"/>
        </svg>
        <text x="450" y="955" font-size="24" fill="#f0cc8b">{escape(limits)}</text>
        <text x="450" y="1004" font-size="20" fill="#fff1d4">Click &amp; Collect free. Delivery charged separately.</text>
        <text x="450" y="1047" font-size="20" fill="#fff1d4">{footer}</text>
      </g></svg>'''.encode()



def birdy_layout(title, subtitle, limits, partner, code, qr_path, dimension, *, flyer_only=False):
    partner_size = min(50, 1680 // len(partner) + 8)
    qr_label = "VIEW OFFER" if flyer_only else "SCAN TO CLAIM"
    qr_footer = "Scan a printed Tuning Bar flyer to unlock" if flyer_only else f'Code <tspan font-weight="bold">{escape(code)}</tspan>'
    return f'''<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 1920 1080" width="1920" height="1080"
      role="img" aria-label="{escape(title)} at Casey’s Diner">
      <defs>
        <linearGradient id="back" x2="1" y2=".85">
          <stop stop-color="#40202e"/><stop offset=".55" stop-color="#143532"/><stop offset="1" stop-color="#12211f"/>
        </linearGradient>
      </defs>
      <rect width="1920" height="1080" fill="url(#back)"/>
      <rect x="40" y="40" width="1840" height="1000" rx="34" fill="none" stroke="#d1ac73" stroke-width="3"/>
      <path d="M120 294H1070M120 684H1070M1138 138V944" stroke="#d1ac73" stroke-width="2" opacity=".8"/>
      <g font-family="Arial, sans-serif" fill="#fff1d4">
        <text x="120" y="176" font-size="31" font-weight="bold" letter-spacing="7" fill="#f0cc8b">CASEY’S CITY PERKS</text>
        <text x="120" y="244" font-size="{partner_size}" font-weight="bold">{escape(partner)}</text>
        <text x="120" y="467" font-family="Georgia, serif" font-weight="bold" font-size="92">{escape(title)}</text>
        <text x="120" y="558" font-size="44" fill="#f0cc8b">{escape(subtitle)}</text>
        <text x="120" y="781" font-size="37" font-weight="bold">{escape(limits)}</text>
        <text x="120" y="854" font-size="31">Click &amp; Collect free. Delivery charged separately.</text>
        <g text-anchor="middle">
          <text x="1490" y="199" font-size="37" font-weight="bold" letter-spacing="4" fill="#f0cc8b">{qr_label}</text>
          <svg x="1235" y="246" width="510" height="510" viewBox="0 0 {dimension} {dimension}">
            <rect width="{dimension}" height="{dimension}" fill="#fff"/>
            <path d="{qr_path}" fill="#161616" shape-rendering="crispEdges"/>
          </svg>
          <text x="1490" y="848" font-size="31">{qr_footer}</text>
        </g>
      </g></svg>'''.encode()
