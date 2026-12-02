"""Referral codes and account-bound Casey’s Crew credits."""
import secrets

from customer_services import ensure_voucher_schema
from snr_core import utc_now


MODES = {"pickup": "Click & Collect", "delivery": "Delivery", "group": "Order With Friends"}


class CrewStore:
    def __init__(self, db):
        self.db = db
        with db.connect() as conn:
            ensure_voucher_schema(conn)
            conn.executescript("""
                CREATE TABLE IF NOT EXISTS crew_settings (
                    id INTEGER PRIMARY KEY CHECK(id=1), active INTEGER NOT NULL DEFAULT 1,
                    reward INTEGER NOT NULL DEFAULT 50, minimum INTEGER NOT NULL DEFAULT 500,
                    modes TEXT NOT NULL DEFAULT 'pickup,delivery,group');
                INSERT OR IGNORE INTO crew_settings(id) VALUES (1);
                CREATE TABLE IF NOT EXISTS crew_codes (
                    customer_key TEXT PRIMARY KEY REFERENCES customers(customer_key), code TEXT NOT NULL UNIQUE);
                CREATE TABLE IF NOT EXISTS crew_invites (
                    invited TEXT PRIMARY KEY REFERENCES customers(customer_key),
                    inviter TEXT NOT NULL REFERENCES customers(customer_key),
                    joined_at TEXT NOT NULL, outcome TEXT, first_order_id INTEGER);
                CREATE INDEX IF NOT EXISTS crew_invites_by_inviter ON crew_invites(inviter, joined_at);
                CREATE INDEX IF NOT EXISTS crew_first_paid_sale ON sales(customer_key,id) WHERE price>0;
            """)

    @staticmethod
    def _settings(conn):
        return dict(conn.execute("SELECT * FROM crew_settings WHERE id=1").fetchone())

    def settings(self):
        with self.db.connect() as conn:
            return self._settings(conn)

    def configure(self, reward, minimum, modes, staff_id, staff_name):
        selected = {mode.strip().lower() for mode in modes.split(",")}
        if not selected or selected - MODES.keys():
            raise ValueError("Use pickup, delivery or group, separated by commas.")
        try:
            reward, minimum = int(reward), int(minimum)
        except (ValueError, TypeError):
            raise ValueError("Enter a whole amount for the credit and minimum.") from None
        if not 1 <= reward <= 100000 or not 1 <= minimum <= 100000:
            raise ValueError("Use amounts from £1 to £100,000.")
        with self.db.connect() as conn:
            conn.execute("UPDATE crew_settings SET reward=?,minimum=?,modes=? WHERE id=1",
                         (reward, minimum, ",".join(mode for mode in MODES if mode in selected)))
            self._audit(conn, "crew_settings", f"reward={reward},minimum={minimum},modes={modes}", staff_id, staff_name)

    def set_active(self, active, staff_id, staff_name):
        with self.db.connect() as conn:
            conn.execute("UPDATE crew_settings SET active=? WHERE id=1", (int(active),))
            self._audit(conn, "crew_visibility", "active" if active else "paused", staff_id, staff_name)

    @staticmethod
    def _audit(conn, action, details, staff_id=None, staff_name=None):
        conn.execute("INSERT INTO audit_log(action,details,created_at,staff_id,staff_name) VALUES(?,?,?,?,?)",
                     (action, details, utc_now(), staff_id, staff_name))

    def join(self, conn, invited, code):
        code = str(code or "").strip().upper()
        if not code:
            return
        if not self._settings(conn)["active"]:
            raise ValueError("Casey’s Crew is paused. You can still register without a code.")
        referrer = conn.execute("""SELECT c.customer_key FROM crew_codes c
            JOIN customer_accounts a USING(customer_key) WHERE c.code=? AND a.password_hash IS NOT NULL""",
                                (code,)).fetchone()
        if not referrer or referrer["customer_key"] == invited:
            raise ValueError("That Crew Code is unavailable. Check the code or register without it.")
        if conn.execute("SELECT 1 FROM sales WHERE customer_key=? AND price>0 LIMIT 1", (invited,)).fetchone():
            raise ValueError("Crew Codes are for customers making their first purchase. You can still register without one.")
        conn.execute("INSERT INTO crew_invites(invited,inviter,joined_at) VALUES(?,?,?)",
                     (invited, referrer["customer_key"], utc_now()))

    def profile(self, customer):
        with self.db.connect() as conn:
            settings = self._settings(conn)
            code = conn.execute("SELECT code FROM crew_codes WHERE customer_key=?", (customer,)).fetchone()
            if not code and settings["active"]:
                while not code:
                    conn.execute("INSERT OR IGNORE INTO crew_codes VALUES(?,?)",
                                 (customer, secrets.token_hex(4).upper()))
                    code = conn.execute("SELECT code FROM crew_codes WHERE customer_key=?", (customer,)).fetchone()
            invited = conn.execute("""SELECT c.display_name, r.outcome,
                EXISTS (SELECT 1 FROM sales s WHERE s.customer_key=r.invited AND s.price>0) AS has_paid
                FROM crew_invites r JOIN customers c ON c.customer_key=r.invited
                WHERE r.inviter=? ORDER BY r.rowid DESC LIMIT 20""", (customer,)).fetchall()
            mine = conn.execute("""SELECT outcome, EXISTS (SELECT 1 FROM sales s
                WHERE s.customer_key=r.invited AND s.price>0) AS has_paid
                FROM crew_invites r WHERE invited=?""", (customer,)).fetchone()
            return settings, code["code"] if code else None, invited, mine

    def complete(self, conn, order, items):
        """Settle the first paid website order or paid group share, once per invite."""
        group = any("participant_key" in item for item in items)
        mode = "group" if group else order["fulfillment_type"]
        if group:
            totals = {}
            for item in items:
                owner = item["participant_key"]
                totals[owner] = totals.get(owner, 0) + int(item["line_total"])
        else:
            totals = {order["customer_key"]: max(0, int(order["price"]) - int(order["delivery_fee"]))}
        settings = self._settings(conn)
        source = f'delivery:{order["id"]}'
        for customer, amount in totals.items():
            if not amount:
                continue
            invite = conn.execute("SELECT * FROM crew_invites WHERE invited=? AND outcome IS NULL", (customer,)).fetchone()
            if not invite:
                continue
            first = conn.execute("SELECT source_ref FROM sales WHERE customer_key=? AND price>0 ORDER BY id LIMIT 1",
                                 (customer,)).fetchone()
            first_source = (first["source_ref"] or "") if first else ""
            if first_source != source and not first_source.startswith(source + ":"):
                # A concurrent payment may have recorded its sale rows but not yet completed its order.
                if first_source.startswith("delivery:"):
                    prior_id = first_source.split(":")[1]
                    prior = conn.execute("SELECT status FROM web_delivery_orders WHERE id=?", (prior_id,)).fetchone()
                    if prior and prior["status"] == "processing":
                        continue
                outcome = "ineligible"
            elif settings["active"] and mode in settings["modes"].split(",") and amount >= settings["minimum"]:
                outcome = "credited"
            else:
                outcome = "ineligible"
            conn.execute("UPDATE crew_invites SET outcome=?,first_order_id=? WHERE invited=?",
                         (outcome, order["id"] if first_source == source or first_source.startswith(source + ":") else None, customer))
            if outcome != "credited":
                continue
            for role, recipient in (("friend", customer), ("inviter", invite["inviter"])):
                conn.execute("""INSERT INTO customer_vouchers
                    (voucher_code,customer_key,customer_name,title,voucher_kind,amount,source,created_at)
                    SELECT ?,customer_key,display_name,?,'fixed',?,?,? FROM customers WHERE customer_key=?""",
                    ("CREW-" + secrets.token_hex(8).upper(), f'Casey’s Crew · £{settings["reward"]:,} credit',
                     settings["reward"], f'crew:{order["id"]}:{customer}:{role}', utc_now(), recipient))
            self._audit(conn, "crew_reward", f'order={order["id"]};invited={customer};credit={settings["reward"]}')

    def counts(self):
        with self.db.connect() as conn:
            return dict(conn.execute("""SELECT count(*) AS joined,
                count(CASE WHEN EXISTS (SELECT 1 FROM sales s WHERE s.customer_key=r.invited AND s.price>0) THEN 1 END) AS paid,
                count(CASE WHEN outcome='credited' THEN 1 END) AS credited FROM crew_invites r""").fetchone())
