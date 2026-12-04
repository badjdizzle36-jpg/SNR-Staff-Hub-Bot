"""Partner campaign settings, checkout validation and owner web access."""
import hashlib
import hmac
import re
import secrets
import time

from contextlib import closing

import city_perks_activity as activity

CATEGORIES = ("Mechanic", "Pawn Shop", "Nightclub", "Other")
STATES = ("draft", "live", "paused", "archived")
PREFIX = "CP-"
FREE_MEAL = "free_meal"
FIXED = "fixed"
MAX_FREE_MEAL = 1000
DEFAULT_CLAIMS = 10
FLYER_ONLY_CODE = "CP-TUNIN"
FLYER_REQUIRED = "Scan the QR code on a Tuning Bar flyer to unlock this offer."

BRANDING_COLUMNS = """EXISTS(SELECT 1 FROM city_perks_brand_art a WHERE a.code=p.code) AS has_brand_art"""
TUNING_BAR_DESCRIPTION = "Vehicle tuning, modifications and high-performance builds."

CLAIMS_SQL = """SELECT COUNT(*) FROM web_delivery_orders
    WHERE discount_code={code} AND discount_amount>0 AND status NOT IN ('cancelled','wasted_journey')"""


def use_policy(offer):
    if offer["first_order_only"]:
        return "First Casey’s order only"
    count = offer["uses_per_customer"]
    return f'{count:,} {"use" if count == 1 else "uses"} per account'


def campaign_code(value):
    code = str(value).strip().upper()
    if not re.fullmatch(r"CP-[A-Z0-9][A-Z0-9-]{1,16}", code):
        raise ValueError("Use a code like CP-MECHANIC, with 2–17 letters, numbers or hyphens after CP-.")
    return code


def is_first_order(conn, customer):
    return not customer["lifetime_sales"] and not conn.execute(
        "SELECT 1 FROM web_delivery_orders WHERE customer_key=? AND status='paid' LIMIT 1",
        (customer["customer_key"],)
    ).fetchone()


def usage_error(conn, offer, customer):
    if offer["first_order_only"]:
        if not is_first_order(conn, customer):
            return "This code is for your first Casey’s order. Remove it to order at the usual price."
    else:
        used = conn.execute(CLAIMS_SQL.format(code="?") + " AND customer_key=?",
                            (offer["code"], customer["customer_key"])).fetchone()[0]
        if used >= offer["uses_per_customer"]:
            return "You’ve reached your personal limit for this code. Remove it to order at the usual price."
    if offer["claim_limit"] is not None:
        reserved = conn.execute(CLAIMS_SQL.format(code="?"), (offer["code"],)).fetchone()[0]
        if reserved >= offer["claim_limit"]:
            return "All claims for this offer are currently taken. Remove the code to continue."
    return ""


def flyer_access_valid(conn, code, proof):
    if code != FLYER_ONLY_CODE:
        return True
    if not re.fullmatch(r"[0-9a-f]{64}", proof):
        return False
    row = conn.execute("SELECT token FROM city_perks_flyer_keys WHERE code=?", (code,)).fetchone()
    return bool(row and hmac.compare_digest(proof, flyer_access_proof(row["token"], code)))


def flyer_access_proof(token, code):
    return hmac.new(token.encode(), f"flyer-access:{code}".encode(), hashlib.sha256).hexdigest()


def check_discount(conn, code, customer, subtotal, fulfillment, items, group_items, *, flyer_proof=""):
    offer = conn.execute("SELECT * FROM city_perks WHERE code=? AND state='live'", (code,)).fetchone()
    if not offer:
        raise ValueError("That City Perks offer is currently unavailable. Remove the code to order without it.")
    if not flyer_access_valid(conn, code, flyer_proof):
        raise ValueError(FLYER_REQUIRED)
    if fulfillment not in ("pickup", "delivery") or group_items is not None:
        raise ValueError("City Perks applies to individual pickup and delivery orders.")
    error = usage_error(conn, offer, customer)
    if error:
        raise ValueError(error)
    if offer["kind"] == FREE_MEAL:
        eligible = [item["unit_price"] for item in items if 0 < item["unit_price"] <= offer["amount"]]
        if not eligible:
            raise ValueError(f'Choose a meal deal priced up to £{offer["amount"]:,} to use this offer.')
        return max(eligible), True
    if subtotal < offer["minimum"]:
        raise ValueError(f"Add at least £{offer['minimum']:,} in food to use this City Perks offer.")
    return offer["amount"], False


class CityPerks:
    def __init__(self, db):
        self.db = db
        with closing(db.connect()) as conn:
            with conn:
                conn.execute("BEGIN IMMEDIATE")
                conn.execute("""
                    CREATE TABLE IF NOT EXISTS city_perks (
                        code TEXT PRIMARY KEY, name TEXT NOT NULL, category TEXT NOT NULL,
                        amount INTEGER NOT NULL, minimum INTEGER NOT NULL,
                        state TEXT NOT NULL DEFAULT 'draft', visits INTEGER NOT NULL DEFAULT 0)
                """)
                columns = {row["name"] for row in conn.execute("PRAGMA table_info(city_perks)")}
                for column, definition in (
                    ("kind", "TEXT NOT NULL DEFAULT 'fixed'"),
                    ("claim_limit", "INTEGER"),
                    ("first_order_only", "INTEGER NOT NULL DEFAULT 1"),
                    ("uses_per_customer", "INTEGER NOT NULL DEFAULT 1"),
                    ("partner_service", "TEXT NOT NULL DEFAULT ''"),
                    ("partner_postal", "TEXT NOT NULL DEFAULT ''"),
                    ("partner_contact", "TEXT NOT NULL DEFAULT ''"),
                    ("partner_jobs", "INTEGER NOT NULL DEFAULT 0"),
                    ("partner_package", "TEXT NOT NULL DEFAULT 'standard'"),
                    ("brand_description", "TEXT NOT NULL DEFAULT ''"),
                    ("brand_preset", "TEXT NOT NULL DEFAULT ''"),
                ):
                    if column not in columns:
                        conn.execute(f"ALTER TABLE city_perks ADD COLUMN {column} {definition}")
                conn.execute("""CREATE TABLE IF NOT EXISTS city_perks_brand_art (
                    code TEXT PRIMARY KEY REFERENCES city_perks(code) ON DELETE CASCADE, image BLOB NOT NULL)""")
                if "partner_package" not in columns:
                    conn.execute("""UPDATE city_perks SET name='Tuning Bar Mechanics', partner_package='premium',
                        brand_description=?, brand_preset='tuning-bar'
                        WHERE lower(trim(name)) IN ('tunin bar','tuning bar','tuning bar mechanics','tunin bar mechanics')""",
                        (TUNING_BAR_DESCRIPTION,))
                conn.execute("""CREATE TABLE IF NOT EXISTS city_perks_free_claims (
                    order_id INTEGER PRIMARY KEY REFERENCES web_delivery_orders(id) ON DELETE CASCADE,
                    code TEXT NOT NULL REFERENCES city_perks(code))""")
                conn.execute("CREATE INDEX IF NOT EXISTS city_perks_claim_code ON city_perks_free_claims(code)")
                conn.execute("""CREATE TABLE IF NOT EXISTS city_perks_access (
                    digest TEXT PRIMARY KEY, actor TEXT NOT NULL, kind TEXT NOT NULL, expires INTEGER NOT NULL)""")
                conn.execute("""CREATE TABLE IF NOT EXISTS city_perks_flyer_keys (
                    code TEXT PRIMARY KEY REFERENCES city_perks(code), token TEXT NOT NULL)""")
                activity.initialize(conn)

    def flyer_key(self, code):
        with closing(self.db.connect()) as conn, conn:
            conn.execute("INSERT OR IGNORE INTO city_perks_flyer_keys(code, token) VALUES (?, ?)",
                         (code, secrets.token_urlsafe(24)))
            return conn.execute("SELECT token FROM city_perks_flyer_keys WHERE code=?", (code,)).fetchone()["token"]

    def scan_flyer(self, code, token):
        if code != FLYER_ONLY_CODE or not re.fullmatch(r"[A-Za-z0-9_-]{32}", token):
            return ""
        with closing(self.db.connect()) as conn:
            row = conn.execute("SELECT token FROM city_perks_flyer_keys WHERE code=?", (code,)).fetchone()
        return flyer_access_proof(token, code) if row and hmac.compare_digest(token, row["token"]) else ""

    def flyer_unlocked(self, code, proof):
        with closing(self.db.connect()) as conn:
            return flyer_access_valid(conn, code, proof)

    def customer_offer(self, offer, customer):
        if not offer:
            return None, ""
        if offer["state"] != "live":
            return offer, "This City Perks offer is no longer available."
        with closing(self.db.connect()) as conn:
            return offer, usage_error(conn, offer, customer)

    def get(self, code):
        with closing(self.db.connect()) as conn:
            return conn.execute(f"""SELECT p.*, {BRANDING_COLUMNS}, ({CLAIMS_SQL.format(code="p.code")}) AS claimed
                FROM city_perks p WHERE p.code=?""", (code,)).fetchone()

    def list(self, public=False):
        with closing(self.db.connect()) as conn:
            if public:
                return conn.execute(f"""SELECT p.*, {BRANDING_COLUMNS}, ({CLAIMS_SQL.format(code="p.code")}) AS claimed
                    FROM city_perks p WHERE state='live' ORDER BY name""").fetchall()
            return conn.execute(f"""
                SELECT p.*, {BRANDING_COLUMNS}, ({CLAIMS_SQL.format(code="p.code")}) AS claimed,
                  (SELECT COUNT(*) FROM city_perks_free_claims c JOIN web_delivery_orders o ON o.id=c.order_id
                   WHERE c.code=p.code AND o.status='paid') AS free_completed,
                  (SELECT COUNT(*) FROM web_delivery_orders o
                   WHERE o.discount_code=p.code AND o.status='paid' AND NOT EXISTS (
                       SELECT 1 FROM city_perks_free_claims c WHERE c.order_id=o.id
                   )) AS paid_redemptions,
                  (SELECT COUNT(DISTINCT o.customer_key) FROM web_delivery_orders o
                   WHERE o.discount_code=p.code AND o.status='paid' AND EXISTS (
                      SELECT 1 FROM web_delivery_orders r
                      WHERE r.customer_key=o.customer_key AND r.status='paid' AND r.id>o.id
                        AND r.price>r.delivery_fee
                        AND NOT EXISTS (SELECT 1 FROM city_perks rp WHERE rp.code=r.discount_code)
                   )) AS repeat_customers
                FROM city_perks p ORDER BY p.state='archived', p.name
            """).fetchall()

    def save(self, code, name, category, amount, minimum, *, create, kind=FIXED, claim_limit=None):
        code = campaign_code(code)
        name = " ".join(str(name).split())
        category = str(category).strip().title()
        if not 2 <= len(name) <= 60 or category not in CATEGORIES:
            raise ValueError("Use a business name of 2–60 characters and a listed category.")
        if kind not in (FIXED, FREE_MEAL):
            raise ValueError("Choose a campaign type.")
        try:
            amount = int(amount)
            minimum = 0 if kind == FREE_MEAL else int(minimum)
            claim_limit = int(claim_limit) if kind == FREE_MEAL else None
        except (ValueError, TypeError):
            raise ValueError("Enter whole numbers for amounts and limits.") from None
        if kind == FREE_MEAL:
            if not 1 <= amount <= MAX_FREE_MEAL or not 1 <= claim_limit <= 1000:
                raise ValueError("Use a meal value of £1–£1,000 and a cap of 1–1,000 claims.")
        elif not 0 < amount < minimum <= 1_000_000:
            raise ValueError("The food minimum must be greater than the discount and at most £1,000,000.")
        with closing(self.db.connect()) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            if create:
                if conn.execute("SELECT 1 FROM delivery_discount_codes WHERE code=?", (code,)).fetchone():
                    raise ValueError("That code is already used by a standard discount.")
                if not conn.execute("""
                    INSERT INTO city_perks(code,name,category,amount,minimum,kind,claim_limit)
                    VALUES(?,?,?,?,?,?,?) ON CONFLICT(code) DO NOTHING
                """, (code, name, category, amount, minimum, kind, claim_limit)).rowcount:
                    raise ValueError("This campaign already exists. Use Edit.")
            else:
                if kind == FREE_MEAL and claim_limit < conn.execute(
                    CLAIMS_SQL.format(code="?"), (code,)
                ).fetchone()[0]:
                    raise ValueError("The cap cannot be lower than reserved and completed claims.")
                if not conn.execute("""
                    UPDATE city_perks SET name=?,category=?,amount=?,minimum=?,
                        claim_limit=CASE WHEN kind='free_meal' THEN ? ELSE claim_limit END
                    WHERE code=? AND kind=?
                """, (name, category, amount, minimum, claim_limit, code, kind)).rowcount:
                    raise ValueError("Campaign not found for this offer type. Use its matching edit form.")
            terms = (f"One meal up to £{amount:,} · {claim_limit:,} claims" if kind == FREE_MEAL
                     else f"£{amount:,} off · £{minimum:,} food minimum")
            activity.record(conn, code, "created" if create else "edited", terms)
        return code

    def save_limits(self, code, audience, per_customer, total):
        code = campaign_code(code)
        if audience not in ("first", "all"):
            raise ValueError("Choose first orders or all customers.")
        try:
            per_customer = 1 if audience == "first" else int(per_customer)
            total = int(total) if str(total).strip() else None
        except (TypeError, ValueError):
            raise ValueError("Enter whole numbers for campaign limits.") from None
        if not 1 <= per_customer <= 1_000_000 or (total is not None and not 1 <= total <= 1_000_000):
            raise ValueError("Limits must be between 1 and 1,000,000.")
        with closing(self.db.connect()) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            offer = conn.execute("SELECT kind FROM city_perks WHERE code=?", (code,)).fetchone()
            if not offer:
                raise ValueError("Campaign not found.")
            if offer["kind"] == FREE_MEAL and (total is None or total > 1000):
                raise ValueError("Free meal offers need a total cap between 1 and 1,000.")
            used = conn.execute(CLAIMS_SQL.format(code="?"), (code,)).fetchone()[0]
            if total is not None and total < used:
                raise ValueError(f"This offer already has {used:,} reserved or completed uses.")
            first_order_only = audience == "first"
            conn.execute("""UPDATE city_perks SET first_order_only=?,uses_per_customer=?,claim_limit=?
                WHERE code=?""", (first_order_only, per_customer, total, code))
            policy = use_policy({"first_order_only": first_order_only, "uses_per_customer": per_customer})
            cap = f"{total:,} total uses" if total is not None else "No campaign-wide cap"
            activity.record(conn, code, "edited", f"{policy} · {cap}")

    def save_branding(self, code, package, description, image=None, remove_image=False):
        code = campaign_code(code)
        if package not in ("standard", "premium"):
            raise ValueError("Choose Standard or Premium.")
        description = " ".join(description.split())
        if len(description) > 400:
            raise ValueError("Keep the partner description to 400 characters or fewer.")
        if image and remove_image:
            raise ValueError("Choose either a replacement image or remove the current image.")
        with closing(self.db.connect()) as conn, conn:
            if not conn.execute("""UPDATE city_perks SET partner_package=?,brand_description=?,
                brand_preset=CASE WHEN ? THEN '' ELSE brand_preset END WHERE code=?""",
                (package, description, bool(image or remove_image), code)).rowcount:
                raise ValueError("Campaign not found.")
            if image:
                conn.execute("""INSERT INTO city_perks_brand_art(code,image) VALUES(?,?)
                    ON CONFLICT(code) DO UPDATE SET image=excluded.image""", (code, image))
            elif remove_image:
                conn.execute("DELETE FROM city_perks_brand_art WHERE code=?", (code,))
            activity.record(conn, code, "partner", f"{package.title()} website package saved")

    def brand_image(self, code):
        with closing(self.db.connect()) as conn:
            row = conn.execute("SELECT image FROM city_perks_brand_art WHERE code=?", (code,)).fetchone()
        return row["image"] if row else None

    def save_partner_promo(self, code, service, postal, contact, jobs):
        code = campaign_code(code)
        service, postal, contact = (" ".join(str(value).split()) for value in (service, postal, contact))
        if len(service) > 80 or len(postal) > 30 or len(contact) > 100:
            raise ValueError("Keep the service, postal and booking details within their field limits.")
        if any((service, postal, contact)) and not all((service, postal, contact)):
            raise ValueError("Fill in all three partner details, or clear all three to hide the promotion.")
        try:
            jobs = int(jobs)
        except (ValueError, TypeError):
            raise ValueError("Enter a whole number of partner-confirmed jobs.") from None
        if not 0 <= jobs <= 1_000_000:
            raise ValueError("Enter between 0 and 1,000,000 jobs.")
        with closing(self.db.connect()) as conn, conn:
            if not conn.execute("""UPDATE city_perks SET partner_service=?,partner_postal=?,
                partner_contact=?,partner_jobs=? WHERE code=?""", (service, postal, contact, jobs, code)).rowcount:
                raise ValueError("Campaign not found.")
            activity.record(conn, code, "partner",
                            f"{'Partner listing updated' if service else 'Partner listing hidden'} · {jobs:,} confirmed jobs")

    def set_state(self, code, state):
        code = campaign_code(code)
        if state not in STATES:
            raise ValueError("Choose live, paused, draft or archived.")
        with closing(self.db.connect()) as conn, conn:
            if not conn.execute("UPDATE city_perks SET state=? WHERE code=?", (state, code)).rowcount:
                raise ValueError("Campaign not found.")
            activity.record(conn, code, "visibility", state.capitalize())

    def count_visit(self, code, source="offer"):
        with closing(self.db.connect()) as conn, conn:
            if conn.execute("UPDATE city_perks SET visits=visits+1 WHERE code=? AND state='live'", (code,)).rowcount:
                activity.record_open(conn, code, source)

    def count_start(self, code):
        with closing(self.db.connect()) as conn, conn:
            if conn.execute("SELECT 1 FROM city_perks WHERE code=? AND state='live'", (code,)).fetchone():
                activity.record_open(conn, code, "start")

    def count_flyer_scan(self, code):
        with closing(self.db.connect()) as conn, conn:
            activity.record_open(conn, code, "qr")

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
