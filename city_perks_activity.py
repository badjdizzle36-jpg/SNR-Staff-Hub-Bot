"""Durable, privacy-minimal events for the City Perks Discord feed."""
import time

from contextlib import closing

ACTIVITY_LABELS = {
    "qr": "Flyer QR opens",
    "offer": "Offer page opens",
    "start": "Use offer taps",
    "created": "Campaign draft created",
    "edited": "Campaign offer edited",
    "visibility": "Campaign visibility changed",
    "partner": "Partner promotion updated",
    "claimed": "Promo applied at checkout",
    "completed": "Promo order completed",
    "cancelled": "Promo order cancelled",
    "wasted": "Promo delivery not completed",
    "returned": "Customer placed their first paid return order",
}
VISIT_WINDOW_SECONDS = 120


def initialize(conn):
    conn.execute("""CREATE TABLE IF NOT EXISTS city_perks_activity (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        code TEXT NOT NULL REFERENCES city_perks(code),
        kind TEXT NOT NULL,
        details TEXT NOT NULL DEFAULT '',
        quantity INTEGER NOT NULL DEFAULT 1,
        batch_key TEXT UNIQUE,
        available_at INTEGER NOT NULL)""")


def record(conn, code, kind, details=""):
    conn.execute("""INSERT INTO city_perks_activity(code,kind,details,available_at)
        VALUES(?,?,?,?)""", (code, kind, details, int(time.time())))


def record_open(conn, code, kind):
    end = (int(time.time()) // VISIT_WINDOW_SECONDS + 1) * VISIT_WINDOW_SECONDS
    conn.execute("""INSERT INTO city_perks_activity(code,kind,batch_key,available_at)
        VALUES(?,?,?,?) ON CONFLICT(batch_key) DO UPDATE SET quantity=quantity+1""",
        (code, kind, f"{code}:{kind}:{end}", end))


def record_order(conn, code, kind, order_id, discount, total):
    record(conn, code, kind, f"Order #{order_id} · £{discount:,} discount · £{total:,} order total")


def record_paid_return(conn, order):
    if order["price"] <= order["delivery_fee"]:
        return
    if conn.execute("SELECT 1 FROM city_perks WHERE code=?", (order["discount_code"],)).fetchone():
        return
    campaign = conn.execute("""
        SELECT o.discount_code FROM web_delivery_orders o
        JOIN city_perks p ON p.code=o.discount_code
        WHERE o.customer_key=? AND o.status='paid' AND o.id<?
        AND (EXISTS (SELECT 1 FROM city_perks_free_claims c WHERE c.order_id=o.id)
             OR (p.kind='fixed' AND o.discount_amount>0))
        AND NOT EXISTS (
            SELECT 1 FROM web_delivery_orders r
            WHERE r.customer_key=o.customer_key AND r.status='paid' AND r.id>o.id AND r.id<?
            AND r.price>r.delivery_fee AND NOT EXISTS (
                SELECT 1 FROM city_perks rp WHERE rp.code=r.discount_code))
        ORDER BY o.id LIMIT 1
    """, (order["customer_key"], order["id"], order["id"])).fetchone()
    if campaign:
        record(conn, campaign["discount_code"], "returned",
               f'Order #{order["id"]} · £{order["price"]:,} order total')


class ActivityQueue:
    def __init__(self, db):
        self.db = db

    def pending(self):
        with closing(self.db.connect()) as conn:
            return conn.execute("""
                SELECT a.*, p.name FROM city_perks_activity a JOIN city_perks p ON a.code=p.code
                WHERE a.available_at<=?
                ORDER BY a.id LIMIT 20
            """, (int(time.time()),)).fetchall()

    def delivered(self, events):
        with closing(self.db.connect()) as conn, conn:
            conn.executemany("DELETE FROM city_perks_activity WHERE id=?", ((event["id"],) for event in events))
