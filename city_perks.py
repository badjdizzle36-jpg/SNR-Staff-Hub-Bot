"""Partner campaign settings, checkout validation and owner web access."""
import hashlib
import re
import secrets
import time

from contextlib import closing

CATEGORIES = ("Mechanic", "Pawn Shop", "Nightclub", "Other")
STATES = ("draft", "live", "paused", "archived")
PREFIX = "CP-"


def campaign_code(value):
    code = str(value).strip().upper()
    if not re.fullmatch(r"CP-[A-Z0-9][A-Z0-9-]{1,16}", code):
        raise ValueError("Use a code like CP-MECHANIC, with 2–17 letters, numbers or hyphens after CP-.")
    return code


def check_discount(conn, code, customer, subtotal, fulfillment, group_items):
    offer = conn.execute("SELECT * FROM city_perks WHERE code=? AND state='live'", (code,)).fetchone()
    if not offer:
        raise ValueError("That City Perks offer is currently unavailable. Remove the code to order without it.")
    if fulfillment not in ("pickup", "delivery") or group_items is not None:
        raise ValueError("City Perks applies to individual pickup and delivery orders.")
    if customer["lifetime_sales"] or conn.execute(
        "SELECT 1 FROM web_delivery_orders WHERE customer_key=? AND status='paid' LIMIT 1",
        (customer["customer_key"],)
    ).fetchone():
        raise ValueError("City Perks is for your first paid purchase. Remove the code to continue.")
    if subtotal < offer["minimum"]:
        raise ValueError(f"Add at least £{offer['minimum']:,} in food to use this City Perks offer.")
    return offer["amount"]


class CityPerks:
    def __init__(self, db):
        self.db = db
        with closing(db.connect()) as conn:
            conn.executescript("""
                CREATE TABLE IF NOT EXISTS city_perks (
                    code TEXT PRIMARY KEY, name TEXT NOT NULL, category TEXT NOT NULL,
                    amount INTEGER NOT NULL, minimum INTEGER NOT NULL,
                    state TEXT NOT NULL DEFAULT 'draft', visits INTEGER NOT NULL DEFAULT 0);
                CREATE TABLE IF NOT EXISTS city_perks_access (
                    digest TEXT PRIMARY KEY, actor TEXT NOT NULL, kind TEXT NOT NULL, expires INTEGER NOT NULL);
            """)

    def get(self, code):
        with closing(self.db.connect()) as conn:
            return conn.execute("SELECT * FROM city_perks WHERE code=?", (code,)).fetchone()

    def list(self, public=False):
        with closing(self.db.connect()) as conn:
            if public:
                return conn.execute("SELECT * FROM city_perks WHERE state='live' ORDER BY name").fetchall()
            return conn.execute("""
                SELECT p.*,
                  (SELECT COUNT(*) FROM web_delivery_orders o
                   WHERE o.discount_code=p.code AND o.status='paid') AS first_orders,
                  (SELECT COUNT(*) FROM web_delivery_orders o
                   WHERE o.discount_code=p.code AND o.status='paid' AND EXISTS (
                      SELECT 1 FROM web_delivery_orders r
                      WHERE r.customer_key=o.customer_key AND r.status='paid' AND r.id>o.id
                   )) AS repeat_customers
                FROM city_perks p ORDER BY p.state='archived', p.name
            """).fetchall()

    def save(self, code, name, category, amount, minimum, *, create):
        code = campaign_code(code)
        name = " ".join(str(name).split())
        category = str(category).strip().title()
        if not 2 <= len(name) <= 60 or category not in CATEGORIES:
            raise ValueError("Use a business name of 2–60 characters and a listed category.")
        try:
            amount, minimum = int(amount), int(minimum)
        except (ValueError, TypeError):
            raise ValueError("Enter whole pound amounts for the discount and minimum.") from None
        if not 0 < amount < minimum <= 1_000_000:
            raise ValueError("The food minimum must be greater than the discount and at most £1,000,000.")
        with closing(self.db.connect()) as conn, conn:
            if create:
                conn.execute("BEGIN IMMEDIATE")
                if conn.execute("SELECT 1 FROM delivery_discount_codes WHERE code=?", (code,)).fetchone():
                    raise ValueError("That code is already used by a standard discount.")
                if not conn.execute("""
                    INSERT INTO city_perks(code,name,category,amount,minimum) VALUES(?,?,?,?,?)
                    ON CONFLICT(code) DO NOTHING
                """, (code, name, category, amount, minimum)).rowcount:
                    raise ValueError("This campaign already exists. Use Edit.")
            elif not conn.execute(
                "UPDATE city_perks SET name=?,category=?,amount=?,minimum=? WHERE code=?",
                (name, category, amount, minimum, code)
            ).rowcount:
                raise ValueError("Campaign not found. Create a draft first.")
        return code

    def set_state(self, code, state):
        code = campaign_code(code)
        if state not in STATES:
            raise ValueError("Choose live, paused, draft or archived.")
        with closing(self.db.connect()) as conn, conn:
            if not conn.execute("UPDATE city_perks SET state=? WHERE code=?", (state, code)).rowcount:
                raise ValueError("Campaign not found.")

    def count_visit(self, code):
        with closing(self.db.connect()) as conn, conn:
            conn.execute("UPDATE city_perks SET visits=visits+1 WHERE code=? AND state='live'", (code,))

    @staticmethod
    def digest(token):
        return hashlib.sha256(token.encode()).hexdigest()

    def issue_access(self, actor):
        token = secrets.token_urlsafe(32)
        now = int(time.time())
        with closing(self.db.connect()) as conn, conn:
            conn.execute("DELETE FROM city_perks_access WHERE expires<=?", (now,))
            conn.execute("INSERT INTO city_perks_access VALUES(?,?,?,?)",
                         (self.digest(token), str(actor), "link", now+300))
        return token

    def exchange(self, token):
        session = secrets.token_urlsafe(32)
        now = int(time.time())
        with closing(self.db.connect()) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            found = conn.execute("""
                SELECT actor FROM city_perks_access WHERE digest=? AND kind='link' AND expires>?
            """, (self.digest(token), now)).fetchone()
            if not found:
                raise ValueError("This link expired or was used. Open City Perks in Discord for a new one.")
            conn.execute("DELETE FROM city_perks_access WHERE digest=?", (self.digest(token),))
            conn.execute("INSERT INTO city_perks_access VALUES(?,?,?,?)",
                         (self.digest(session), found["actor"], "session", now+1200))
        return session

    def verified_session(self, token):
        if not token:
            return False
        with closing(self.db.connect()) as conn:
            return bool(conn.execute("""
                SELECT 1 FROM city_perks_access WHERE digest=? AND kind='session' AND expires>?
            """, (self.digest(token), int(time.time()))).fetchone())

    def logout(self, token):
        with closing(self.db.connect()) as conn, conn:
            conn.execute("DELETE FROM city_perks_access WHERE digest=? AND kind='session'", (self.digest(token),))
