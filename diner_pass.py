"""Diner Pass stamps and reward descriptions shared by web and Discord."""
from dataclasses import asdict, dataclass
import json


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
ARTWORK = ("fries", "milkshake", "burger", "dessert")


def initialize(conn):
    conn.execute("""CREATE TABLE IF NOT EXISTS diner_pass_events (
        event_key TEXT PRIMARY KEY,
        customer_key TEXT NOT NULL REFERENCES customers(customer_key),
        stamps INTEGER NOT NULL CHECK(stamps BETWEEN -4 AND 1),
        created_at TEXT NOT NULL
    )""")
    conn.execute("""CREATE INDEX IF NOT EXISTS diner_pass_customer_events
                    ON diner_pass_events(customer_key)""")

    conn.execute("""CREATE TABLE IF NOT EXISTS diner_pass_rewards (
        visit INTEGER PRIMARY KEY CHECK(visit BETWEEN 1 AND 4),
        item TEXT NOT NULL, artwork TEXT NOT NULL, title TEXT NOT NULL, contents TEXT NOT NULL
    )""")
    conn.executemany("""INSERT OR IGNORE INTO diner_pass_rewards (visit,item,artwork,title,contents)
        VALUES(?,?,?,?,?)""", ((visit, reward.item, reward.artwork, reward.title, reward.contents)
                              for visit, reward in enumerate(REWARDS, 1)))
    conn.execute("""CREATE TABLE IF NOT EXISTS diner_pass_settings (
        id INTEGER PRIMARY KEY CHECK(id=1), point_cost INTEGER NOT NULL DEFAULT 4
    )""")
    conn.execute("INSERT OR IGNORE INTO diner_pass_settings(id) VALUES (1)")


def reward_tiers(conn):
    return tuple(dict(row) for row in conn.execute(
        "SELECT item,artwork,title,contents FROM diner_pass_rewards ORDER BY visit"
    ))


def point_cost(conn):
    return int(conn.execute("SELECT point_cost FROM diner_pass_settings WHERE id=1").fetchone()[0])


def save_reward(conn, visit, item, title, contents, artwork):
    item, title, contents = (" ".join(value.split()) for value in (item, title, contents))
    artwork = artwork.strip().lower()
    if (not 1 <= visit <= MAX_STAMPS or not 1 <= len(item) <= 32
            or not 1 <= len(title) <= 70 or not 1 <= len(contents) <= 240 or artwork not in ARTWORK):
        raise ValueError("Enter a card label, reward name, fulfilment instructions, and an artwork choice.")
    conn.execute("""UPDATE diner_pass_rewards SET item=?,title=?,contents=?,artwork=? WHERE visit=?""",
                 (item, title, contents, artwork, visit))


def snapshot(reward):
    return json.dumps(asdict(reward)) if reward else None


def order_reward(order):
    saved = order.get("diner_pass_reward_snapshot")
    if saved:
        return Reward(**json.loads(saved))
    return reward_at(order.get("diner_pass_stamps", 0))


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


def reward_at(stamps, tiers=None):
    if not 1 <= stamps <= MAX_STAMPS:
        return None
    return Reward(**tiers[stamps - 1]) if tiers else REWARDS[stamps - 1]
