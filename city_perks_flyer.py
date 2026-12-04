"""Generate a printable partner flyer with its real campaign QR."""
from html import escape

import qrcode

from city_perks import FREE_MEAL


def flyer(offer, url):
    qr = qrcode.QRCode(border=4)
    qr.add_data(url)
    qr.make(fit=True)
    matrix = qr.get_matrix()
    path = "".join(f"M{x} {y}h1v1h-1z" for y, row in enumerate(matrix) for x, dark in enumerate(row) if dark)
    dimension = len(matrix)
    is_free = offer["kind"] == FREE_MEAL
    amount = offer["amount"]
    title = "FIRST MEAL FREE" if is_free else f"£{amount:,} OFF"
    subtitle = (f"One meal deal, up to £{amount:,}" if is_free
                else f'Your first order over a £{offer["minimum"]:,} food minimum')
    limits = (f'{offer["claim_limit"]:,} claims available during the trial' if is_free else
              "Valid on your first qualifying order")
    partner = f"Casey’s Diner × {offer['name']}"
    partner_size = min(34, 920 // len(partner) + 5)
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
        <text x="450" y="1004" font-size="20" fill="#fff1d4">New customers only. Click &amp; Collect free. Delivery charged separately.</text>
        <text x="450" y="1047" font-size="20" fill="#fff1d4">Code {offer["code"]}</text>
      </g></svg>'''.encode()
