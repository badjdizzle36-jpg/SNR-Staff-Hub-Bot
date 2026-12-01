"""Weekly Casey's Daily Bonus schedule and order-linked claims."""
from datetime import datetime, timedelta
from hashlib import sha256
import re
from zoneinfo import ZoneInfo

from customer_services import ensure_voucher_schema
from snr_core import DEALS, utc_now


LONDON = ZoneInfo("Europe/London")
DAYS = ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday")
FULFILMENT = {"both": "Pickup or delivery", "pickup": "Pickup only", "delivery": "Delivery only"}
DEFAULTS = (
    ("Cashback Monday", "munch_box", "cash", 50, 20),
    ("Trading Card Tuesday", "mega_munch_box", "pack", 1, 0),
    ("Wallet Wednesday", "mystery_box", "credit", 100, 20),
    ("Twin Deal Thursday", "twin", "cash", 30, 20),
    ("Friday Payday", "mega_munch_box", "cash", 100, 20),
    ("Squad Saturday", "group", "cash", 150, 20),
    ("Sunday Pickup Bonus", "munch_box", "pickup_credit", 75, 20),
)


def reward_label(offer):
    amount = offer["amount"]
    return {
        "cash": f"£{amount:,} in-city cash back",
        "pack": "1 UM Comics trading card pack",
        "credit": f"£{amount:,} credit towards your next order",
        "pickup_credit": f"£{amount:,} credit towards your next pickup order",
    }[offer["reward_kind"]]


def requirement(offer):
    mode = offer["fulfilment"]
    where = " for pickup" if mode == "pickup" else " for delivery" if mode == "delivery" else ""
    if offer["deal_key"] == "group":
        return (f'Order With Friends{where} with {offer["min_group_members"]} or more customers and at least '
                f'£{offer["min_group_spend"]:,} in meals. The organiser receives the bonus.')
    deal = DEALS[offer["deal_key"]].name
    return f"Add a {deal} to an individual order{where}."


def qualifies(offer, fulfillment, subtotal, items):
    mode = offer["fulfilment"]
    if mode != "both" and mode != fulfillment:
        return False
    participants = {item["participant_key"] for item in items if "participant_key" in item}
    if offer["deal_key"] == "group":
        return len(participants) >= offer["min_group_members"] and subtotal >= offer["min_group_spend"]
    return not participants and any(item["key"] == offer["deal_key"] for item in items)


class DailyBonus:
    def __init__(self, db):
        self.db = db
        with db.connect() as conn:
            ensure_voucher_schema(conn)
            conn.executescript("""
                CREATE TABLE IF NOT EXISTS diner_bonus_schedule (
                    weekday INTEGER PRIMARY KEY CHECK(weekday BETWEEN 0 AND 6),
                    title TEXT NOT NULL, deal_key TEXT NOT NULL, reward_kind TEXT NOT NULL,
                    amount INTEGER NOT NULL, claim_limit INTEGER NOT NULL,
                    opens TEXT NOT NULL DEFAULT '00:00', closes TEXT NOT NULL DEFAULT '24:00');
                CREATE TABLE IF NOT EXISTS diner_bonus_visibility (
                    id INTEGER PRIMARY KEY CHECK(id=1), visible INTEGER NOT NULL DEFAULT 1);
                INSERT OR IGNORE INTO diner_bonus_visibility (id,visible) VALUES (1,1);
                CREATE TABLE IF NOT EXISTS diner_bonus_claims (
                    order_id INTEGER PRIMARY KEY REFERENCES web_delivery_orders(id),
                    offer_date TEXT NOT NULL, customer_key TEXT NOT NULL REFERENCES customers(customer_key),
                    title TEXT NOT NULL, reward_kind TEXT NOT NULL, amount INTEGER NOT NULL,
                    handed_at TEXT, handed_by TEXT, handed_by_name TEXT);
                CREATE INDEX IF NOT EXISTS diner_bonus_offer_date
                    ON diner_bonus_claims(offer_date, customer_key);
            """)
            conn.execute("BEGIN IMMEDIATE")
            columns = {row["name"] for row in conn.execute("PRAGMA table_info(diner_bonus_schedule)")}
            for key, definition in (
                ("visible", "INTEGER NOT NULL DEFAULT 1"),
                ("fulfilment", "TEXT NOT NULL DEFAULT 'both'"),
                ("min_group_members", "INTEGER NOT NULL DEFAULT 3"),
                ("min_group_spend", "INTEGER NOT NULL DEFAULT 1000"),
            ):
                if key not in columns:
                    conn.execute(f"ALTER TABLE diner_bonus_schedule ADD COLUMN {key} {definition}")
            conn.executemany("""INSERT OR IGNORE INTO diner_bonus_schedule
                (weekday,title,deal_key,reward_kind,amount,claim_limit) VALUES(?,?,?,?,?,?)""",
                ((day, *settings) for day, settings in enumerate(DEFAULTS)))
            if "fulfilment" not in columns:
                conn.execute("UPDATE diner_bonus_schedule SET fulfilment='pickup' WHERE weekday=6")

    @staticmethod
    def now():
        return datetime.now(LONDON)

    @staticmethod
    def _day(conn, today, owner=None):
        offer = dict(conn.execute("SELECT * FROM diner_bonus_schedule WHERE weekday=?",
                                  (today.weekday(),)).fetchone())
        offer["offer_date"] = today.date().isoformat()
        terms = tuple(offer[key] for key in (
            "offer_date", "title", "deal_key", "reward_kind", "amount", "opens", "closes",
            "fulfilment", "min_group_members", "min_group_spend",
        ))
        offer["revision"] = sha256(repr(terms).encode()).hexdigest()
        counts = conn.execute("""SELECT count(*) AS taken,
                count(CASE WHEN b.customer_key=? THEN 1 END) AS mine
            FROM diner_bonus_claims b JOIN web_delivery_orders o ON o.id=b.order_id
            WHERE b.offer_date=? AND o.status NOT IN ('cancelled','wasted_journey')""",
            (owner, offer["offer_date"])).fetchone()
        offer["remaining"] = max(0, offer["claim_limit"] - counts["taken"])
        clock = today.strftime("%H:%M")
        if not DailyBonus._visible(conn):
            offer["state"] = "offline"
        elif not offer["visible"]:
            offer["state"] = "hidden"
        elif not offer["claim_limit"]:
            offer["state"] = "paused"
        elif counts["mine"]:
            offer["state"] = "claimed"
        elif clock < offer["opens"]:
            offer["state"] = "upcoming"
        elif clock >= offer["closes"]:
            offer["state"] = "ended"
        elif not offer["remaining"]:
            offer["state"] = "sold_out"
        else:
            offer["state"] = "open"
        return offer

    def today(self, owner=None):
        with self.db.connect() as conn:
            return self._day(conn, self.now(), owner)

    def week(self):
        with self.db.connect() as conn:
            return [dict(row) for row in conn.execute("SELECT * FROM diner_bonus_schedule ORDER BY weekday")]

    def next_offer(self):
        now = self.now()
        with self.db.connect() as conn:
            if not self._visible(conn):
                return None
            for offset in range(1, 8):
                offer = self._day(conn, now + timedelta(days=offset))
                if offer["visible"] and offer["claim_limit"]:
                    return offer
        return None

    @staticmethod
    def _visible(conn):
        return bool(conn.execute("SELECT visible FROM diner_bonus_visibility WHERE id=1").fetchone()["visible"])

    def visible(self):
        with self.db.connect() as conn:
            return self._visible(conn)

    @staticmethod
    def _audit(conn, action, details, staff_id, staff_name):
        conn.execute("INSERT INTO audit_log(action,details,created_at,staff_id,staff_name) VALUES(?,?,?,?,?)",
                     (action, details, utc_now(), str(staff_id), staff_name))

    def set_visibility(self, visible, staff_id, staff_name, *, weekday=None):
        with self.db.connect() as conn:
            if weekday is None:
                conn.execute("UPDATE diner_bonus_visibility SET visible=? WHERE id=1", (int(visible),))
                target = "website"
            elif weekday in range(7):
                conn.execute("UPDATE diner_bonus_schedule SET visible=? WHERE weekday=?", (int(visible), weekday))
                target = DAYS[weekday]
            else:
                raise ValueError("Choose a weekday from the schedule.")
            self._audit(conn, "daily_bonus_visibility", f"{target}: {'shown' if visible else 'hidden'}",
                        staff_id, staff_name)

    def edit_qualification(self, weekday, deal_key, fulfilment, staff_id, staff_name, *,
                           members="3", spend="1000"):
        if weekday not in range(7) or (deal_key != "group" and deal_key not in DEALS):
            raise ValueError("Choose a weekday and a menu deal or Order With Friends.")
        if fulfilment not in FULFILMENT:
            raise ValueError("Use both, pickup or delivery for fulfilment.")
        if deal_key == "group" and (not re.fullmatch(r"[2-8]", members) or
                                   not re.fullmatch(r"[0-9]{1,5}", spend) or int(spend) > 20000):
            raise ValueError("Enter 2–8 customers and a food subtotal between 0 and 20000.")
        with self.db.connect() as conn:
            if deal_key == "group":
                conn.execute("""UPDATE diner_bonus_schedule SET deal_key=?,fulfilment=?,min_group_members=?,
                    min_group_spend=? WHERE weekday=?""", (deal_key, fulfilment, int(members), int(spend), weekday))
            else:
                conn.execute("UPDATE diner_bonus_schedule SET deal_key=?,fulfilment=? WHERE weekday=?",
                             (deal_key, fulfilment, weekday))
            self._audit(conn, "daily_bonus_qualification", f"{DAYS[weekday]}: {deal_key}, {fulfilment}",
                        staff_id, staff_name)

    def edit(self, weekday, title, hours, claim_limit, perk, staff_id, staff_name):
        title = " ".join(title.split())
        times = re.fullmatch(r"([01]\d:[0-5]\d|2[0-3]:[0-5]\d)\s*[-–]\s*([01]\d:[0-5]\d|2[0-3]:[0-5]\d|24:00)", hours.strip())
        choice = re.fullmatch(r"(cash|pack|credit|pickup_credit)\s*:\s*([0-9]{1,4})", perk.strip().lower())
        if not 0 <= weekday < 7 or not 1 <= len(title) <= 60 or not times or times[1] >= times[2]:
            raise ValueError("Use a title up to 60 characters and London hours such as 16:00-22:00.")
        if not claim_limit.strip().isdecimal() or len(claim_limit.strip()) > 3 or int(claim_limit) > 100:
            raise ValueError("Enter a daily cap between 0 and 100. Use 0 to pause the day.")
        if not choice or not 1 <= int(choice[2]) <= 1000 or (choice[1] == "pack" and int(choice[2]) != 1):
            raise ValueError("Use cash:50, pack:1, credit:100 or pickup_credit:75.")
        with self.db.connect() as conn:
            conn.execute("""UPDATE diner_bonus_schedule SET title=?,opens=?,closes=?,
                claim_limit=?,reward_kind=?,amount=? WHERE weekday=?""",
                (title, times[1], times[2], int(claim_limit), choice[1], int(choice[2]), weekday))
            self._audit(conn, "daily_bonus_schedule", DAYS[weekday], staff_id, staff_name)

    def reserve(self, conn, order_id, owner, fulfillment, subtotal, food_paid, items, expected_offer):
        offer = self._day(conn, self.now(), owner)
        eligible = offer["state"] == "open" and food_paid > 0 and qualifies(offer, fulfillment, subtotal, items)
        if expected_offer and (expected_offer != offer["revision"] or not eligible):
            raise ValueError("The Daily Bonus is no longer available for this basket. Review the current offer before ordering.")
        if eligible:
            conn.execute("""INSERT INTO diner_bonus_claims
                (order_id,offer_date,customer_key,title,reward_kind,amount) VALUES(?,?,?,?,?,?)""",
                (order_id, offer["offer_date"], owner, offer["title"], offer["reward_kind"], offer["amount"]))

    def issue_credit(self, conn, order, now):
        claim = conn.execute("SELECT * FROM diner_bonus_claims WHERE order_id=?", (order["id"],)).fetchone()
        if not claim or claim["reward_kind"] not in ("credit", "pickup_credit"):
            return
        kind = "pickup_fixed" if claim["reward_kind"] == "pickup_credit" else "fixed"
        conn.execute("""INSERT INTO customer_vouchers
            (voucher_code,customer_key,customer_name,title,voucher_kind,amount,source,created_at)
            VALUES(?,?,?,?,?,?,?,?) ON CONFLICT(voucher_code) DO NOTHING""",
            (f"CASEYS-BONUS-{order['id']}", order["customer_key"], order["customer_name"],
             reward_label(claim), kind, claim["amount"], f"daily_bonus:{order['id']}", now))

    def claim(self, order_id):
        with self.db.connect() as conn:
            row = conn.execute("SELECT * FROM diner_bonus_claims WHERE order_id=?", (order_id,)).fetchone()
        return dict(row) if row else None

    def awaiting(self, guild_id=None, limit=-1):
        with self.db.connect() as conn:
            rows = conn.execute("""SELECT b.*, o.customer_name FROM diner_bonus_claims b
                JOIN web_delivery_orders o ON o.id=b.order_id
                WHERE o.status='paid' AND b.handed_at IS NULL AND b.reward_kind IN ('cash','pack')
                  AND (? IS NULL OR o.guild_id=?) ORDER BY b.order_id LIMIT ?""",
                (guild_id, guild_id, limit))
            return [dict(row) for row in rows]

    def hand_out(self, order_id, guild_id, staff_id, staff_name):
        with self.db.connect() as conn:
            changed = conn.execute("""UPDATE diner_bonus_claims SET handed_at=?,handed_by=?,handed_by_name=?
                WHERE order_id=? AND handed_at IS NULL AND reward_kind IN ('cash','pack')
                  AND EXISTS (SELECT 1 FROM web_delivery_orders o
                              WHERE o.id=diner_bonus_claims.order_id AND o.status='paid' AND o.guild_id=?)""",
                (utc_now(), str(staff_id), staff_name, order_id, str(guild_id)))
            if not changed.rowcount:
                raise ValueError("This bonus has already been handed out or is unavailable.")
            conn.execute("INSERT INTO audit_log(action,details,created_at,staff_id,staff_name) VALUES(?,?,?,?,?)",
                         ("daily_bonus_handed_out", f"order={order_id}", utc_now(), str(staff_id), staff_name))

    def report(self, guild_id):
        with self.db.connect() as conn:
            return [dict(row) for row in conn.execute("""SELECT b.offer_date,
                count(*) AS placed, count(CASE WHEN o.status='paid' THEN 1 END) AS paid,
                count(CASE WHEN b.handed_at IS NOT NULL THEN 1 END) AS handed,
                count(CASE WHEN o.status='paid' AND b.reward_kind IN ('credit','pickup_credit') THEN 1 END) AS credits
                FROM diner_bonus_claims b JOIN web_delivery_orders o ON o.id=b.order_id
                WHERE b.offer_date>=? AND o.guild_id=? GROUP BY b.offer_date ORDER BY b.offer_date DESC""",
                ((self.now().date() - timedelta(days=6)).isoformat(), str(guild_id)))]
