"""Private account invitations and shared baskets for Order With Friends."""
from difflib import SequenceMatcher
import json
import secrets
import time

from snr_core import DEALS, normalize_name

MAX_MEMBERS = 8
DRAFT_LIFETIME = 2 * 60 * 60


def packing_list(items):
    people = {}
    for item in items:
        if "participant_key" in item:
            person = people.setdefault(item["participant_key"], {
                "name": item["participant_name"], "total": 0, "meals": [],
            })
            person["total"] += item["line_total"]
            person["meals"].append(f'{item["quantity"]} × {item["name"]}')
    return list(people.values())


class GroupOrders:
    def __init__(self, orders):
        self.orders = orders
        self.db = orders.db
        with self.db.connect() as conn:
            conn.executescript("""
                CREATE TABLE IF NOT EXISTS friend_groups (
                    id INTEGER PRIMARY KEY, host TEXT NOT NULL, expires INTEGER NOT NULL,
                    status TEXT NOT NULL DEFAULT 'draft', order_id INTEGER UNIQUE
                );
                CREATE UNIQUE INDEX IF NOT EXISTS friend_groups_host_draft
                    ON friend_groups(host) WHERE status='draft';
                CREATE TABLE IF NOT EXISTS friend_group_members (
                    group_id INTEGER NOT NULL REFERENCES friend_groups(id),
                    customer_key TEXT NOT NULL REFERENCES customers(customer_key),
                    state TEXT NOT NULL, basket TEXT NOT NULL DEFAULT '{}',
                    PRIMARY KEY(group_id, customer_key)
                );
                CREATE INDEX IF NOT EXISTS friend_group_member_lookup
                    ON friend_group_members(customer_key, group_id);
            """)

    def _members(self, conn, group_id):
        rows = conn.execute("""SELECT m.*, c.display_name FROM friend_group_members m
            JOIN customers c USING(customer_key) WHERE group_id=? ORDER BY m.rowid""", (group_id,))
        members = []
        for row in rows:
            basket = {key: qty for key, qty in json.loads(row["basket"]).items() if key in DEALS}
            members.append(dict(row) | {"basket": basket,
                "total": sum(DEALS[key].price * qty for key, qty in basket.items())})
        return members

    def view(self, customer_key):
        with self.db.connect() as conn:
            conn.execute("BEGIN")
            rows = conn.execute("""SELECT g.*, c.display_name AS host_name, m.state AS my_state,
                    o.status AS order_status, o.price AS order_price
                FROM friend_group_members m JOIN friend_groups g ON g.id=m.group_id
                JOIN customers c ON c.customer_key=g.host
                LEFT JOIN web_delivery_orders o ON o.id=g.order_id
                WHERE m.customer_key=? AND (
                    (g.status='draft' AND g.expires>? AND m.state!='declined') OR
                    (g.status='submitted' AND m.state='ready'))
                ORDER BY (g.status='draft') DESC, g.id DESC LIMIT 16""", (customer_key, int(time.time()))).fetchall()
            groups = []
            for row in rows:
                group = dict(row)
                if row["my_state"] != "invited":
                    group["members"] = self._members(conn, row["id"])
                groups.append(group)
            return groups

    def suggestions(self, host, group_id, query):
        query = normalize_name(query)
        if not 2 <= len(query) <= 60 or not any(char.isalnum() for char in query):
            return []
        with self.db.connect() as conn:
            group = conn.execute("""SELECT id FROM friend_groups
                WHERE id=? AND host=? AND status='draft' AND expires>?""",
                                 (group_id, host, int(time.time()))).fetchone()
            if not group:
                return []
            candidates = conn.execute("""SELECT c.customer_key, c.display_name
                FROM customer_accounts a JOIN customers c USING(customer_key)
                WHERE a.password_hash IS NOT NULL AND c.customer_key!=?
                AND NOT EXISTS (SELECT 1 FROM friend_group_members m
                    WHERE m.group_id=? AND m.customer_key=c.customer_key)
                ORDER BY CASE WHEN c.customer_key=? THEN 0
                              WHEN instr(c.customer_key, ?)=1 THEN 1
                              WHEN instr(c.customer_key, ?)>0 THEN 2 ELSE 3 END,
                         c.customer_key LIMIT 500""", (host, group_id, query, query, query)).fetchall()
        scored = []
        for row in candidates:
            name = row["customer_key"]
            if query in name:
                rank = 0 if name.startswith(query) else 1
                scored.append((rank, 0, name, row["display_name"]))
            elif len(query) >= 3:
                # Compare full names and word prefixes so short typos can still match.
                chunks = [name[:len(query)], name]
                chunks.extend(word[:len(query)] for word in name.split())
                score = max(SequenceMatcher(None, query, part).ratio() for part in chunks)
                if score >= .66:
                    scored.append((2, -score, name, row["display_name"]))
        return [{"key": name, "label": label} for _, _, name, label in sorted(scored)[:6]]

    def _invite(self, conn, group_id, host, target):
        if target == host or not 2 <= len(target) <= 60:
            raise ValueError("Enter a friend's exact Casey’s username.")
        account = conn.execute("""SELECT 1 FROM customer_accounts
            WHERE customer_key=? AND password_hash IS NOT NULL""", (target,)).fetchone()
        count = conn.execute("SELECT COUNT(*) FROM friend_group_members WHERE group_id=?",
                             (group_id,)).fetchone()[0]
        if not account:
            raise ValueError("That friend needs an active Casey’s account. Check their username.")
        if count >= MAX_MEMBERS:
            raise ValueError("A group can have up to eight people.")
        conn.execute("""INSERT INTO friend_group_members(group_id, customer_key, state)
            VALUES (?, ?, 'invited') ON CONFLICT DO NOTHING""", (group_id, target))

    def change(self, customer_key, action, data, delivery_open):
        with self.db.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            now = int(time.time())
            if action in ("start", "repeat"):
                conn.execute("UPDATE friend_groups SET status='closed' WHERE host=? AND status='draft' AND expires<=?",
                             (customer_key, now))
                if conn.execute("SELECT 1 FROM friend_groups WHERE host=? AND status='draft'",
                                (customer_key,)).fetchone():
                    raise ValueError("You already have an open group.")
                group_id = conn.execute("INSERT INTO friend_groups(host, expires) VALUES (?, ?)",
                                        (customer_key, now + DRAFT_LIFETIME)).lastrowid
                conn.execute("INSERT INTO friend_group_members(group_id, customer_key, state) VALUES (?, ?, 'joined')",
                             (group_id, customer_key))
                if action == "repeat":
                    prior = conn.execute("""SELECT id FROM friend_groups WHERE host=? AND status='submitted'
                        ORDER BY id DESC LIMIT 1""", (customer_key,)).fetchone()
                    if not prior:
                        raise ValueError("Place a group order before inviting the same group again.")
                    targets = conn.execute("""SELECT customer_key FROM friend_group_members m
                        JOIN customer_accounts a USING(customer_key) WHERE group_id=?
                        AND state='ready' AND m.customer_key!=? AND a.password_hash IS NOT NULL""",
                                           (prior["id"], customer_key)).fetchall()
                    for target in targets:
                        self._invite(conn, group_id, customer_key, target["customer_key"])
                return
            group = conn.execute("""SELECT g.*, m.state FROM friend_groups g JOIN friend_group_members m
                ON g.id=m.group_id WHERE g.id=? AND m.customer_key=?""",
                                 (data.get("group_id"), customer_key)).fetchone()
            if not group:
                raise ValueError("This group is unavailable.")
            if action == "checkout" and group["status"] == "submitted" and group["host"] == customer_key:
                return group["order_id"]
            if group["status"] != "draft" or group["expires"] <= now:
                raise ValueError("This group is closed or has expired.")
            host = group["host"] == customer_key
            group_id = group["id"]
            if action == "invite" and host:
                self._invite(conn, group_id, customer_key, normalize_name(data.get("friend_key") or data.get("friend", "")))
            elif action == "close" and host:
                conn.execute("UPDATE friend_groups SET status='closed' WHERE id=?", (group_id,))
            elif (action == "join" and group["state"] == "invited") or (
                    action == "decline" and not host and group["state"] in ("invited", "joined", "ready")):
                conn.execute("UPDATE friend_group_members SET state=?,basket='{}' WHERE group_id=? AND customer_key=?",
                             ("joined" if action == "join" else "declined", group_id, customer_key))
            elif action in ("save", "ready") and group["state"] in ("joined", "ready"):
                basket = {}
                for key in DEALS:
                    quantity = int(data.get("group_qty_" + key) or 0)
                    if not 0 <= quantity <= 10:
                        raise ValueError("Choose between 0 and 10 of each deal.")
                    if quantity:
                        basket[key] = quantity
                if action == "ready" and not basket:
                    raise ValueError("Add a meal before marking yourself ready.")
                conn.execute("UPDATE friend_group_members SET state=?,basket=? WHERE group_id=? AND customer_key=?",
                             (action if action == "ready" else "joined", json.dumps(basket), group_id, customer_key))
            elif action == "checkout" and host:
                mode = data.get("fulfillment_type")
                if mode not in ("pickup", "delivery"):
                    raise ValueError("Choose pickup or delivery.")
                if mode == "delivery" and not delivery_open:
                    raise ValueError("Delivery is unavailable. Choose pickup.")
                joined = [m for m in self._members(conn, group_id) if m["state"] in ("joined", "ready")]
                if len(joined) < 2 or any(m["state"] != "ready" or not m["basket"] for m in joined):
                    raise ValueError("At least two people must add a meal and mark themselves ready.")
                lines = []
                for member in joined:
                    for key, quantity in member["basket"].items():
                        deal = DEALS[key]
                        lines.append({"key": key, "name": deal.name, "quantity": quantity,
                                      "unit_price": deal.price, "line_total": deal.price * quantity,
                                      "participant_key": member["customer_key"], "participant_name": member["display_name"]})
                order = self.orders.create_cart_authenticated(
                    customer_key, {}, data.get("postal", ""), "group:" + secrets.token_hex(16),
                    fulfillment_type=mode, group_items=lines, connection=conn,
                    bonus_offer=data.get("bonus_offer", ""), pickup_bay=data.get("pickup_bay", ""))
                conn.execute("UPDATE friend_groups SET status='submitted',order_id=? WHERE id=?", (order["id"], group_id))
                return order["id"]
            else:
                raise ValueError("That group action is unavailable.")
