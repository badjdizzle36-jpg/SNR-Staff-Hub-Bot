"""Diner Pass stamps and reward descriptions shared by web and Discord."""
from dataclasses import dataclass


@dataclass(frozen=True)
class Reward:
    item: str
    artwork: str
    title: str
    contents: str


REWARDS = (
    Reward("Fries", "fries", "Free fries", "Fries"),
    Reward("Milkshake", "milkshake", "Fries & shake", "Fries + milkshake"),
    Reward("Burger", "burger", "Free diner meal", "Fries + milkshake + burger"),
    Reward("Dessert", "dessert", "Mystery Box reward", "Fries + milkshake + burger + dessert"),
)
MAX_STAMPS = len(REWARDS)


def initialize(conn):
    conn.execute("""CREATE TABLE IF NOT EXISTS diner_pass_events (
        event_key TEXT PRIMARY KEY,
        customer_key TEXT NOT NULL REFERENCES customers(customer_key),
        stamps INTEGER NOT NULL CHECK(stamps BETWEEN -4 AND 1),
        created_at TEXT NOT NULL
    )""")
    conn.execute("""CREATE INDEX IF NOT EXISTS diner_pass_customer_events
                    ON diner_pass_events(customer_key)""")


def balance(conn, customer_key):
    return conn.execute(
        "SELECT COALESCE(SUM(stamps), 0) FROM diner_pass_events WHERE customer_key=?",
        (customer_key,),
    ).fetchone()[0]


def event(conn, customer_key, event_key, stamps, now):
    conn.execute("""INSERT INTO diner_pass_events(event_key, customer_key, stamps, created_at)
                    VALUES (?, ?, ?, ?) ON CONFLICT(event_key) DO NOTHING""",
                 (event_key, customer_key, stamps, now))


def earn(conn, customer_key, visit_key, now):
    # Record full-tray visits too, so replaying an old visit cannot award a stamp later.
    stamp = int(balance(conn, customer_key) < MAX_STAMPS)
    event(conn, customer_key, visit_key, stamp, now)


def reverse_counter_visit(conn, customer_key, visit_key, now):
    visit = conn.execute(
        "SELECT stamps FROM diner_pass_events WHERE event_key=? AND customer_key=?",
        (visit_key, customer_key),
    ).fetchone()
    if visit and visit[0]:
        event(conn, customer_key, f"void:{visit_key}", -visit[0], now)


def counter_visit_key(sale_id, source_ref):
    if source_ref and source_ref.startswith("staff:"):
        return f"counter:{source_ref.split(':', 2)[1]}"
    return f"sale:{sale_id}"


def reward_at(stamps):
    return REWARDS[stamps - 1] if 1 <= stamps <= MAX_STAMPS else None
