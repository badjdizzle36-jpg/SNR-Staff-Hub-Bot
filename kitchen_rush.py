"""Server-scored, account-bound rounds of Casey's Kitchen Rush."""
from datetime import datetime
import hashlib
import json
import random
import secrets
import time
from zoneinfo import ZoneInfo

from snr_core import utc_now

DURATION = 45
TARGET = 700
FOOD = {"burger": "Burger", "fries": "Fries", "milkshake": "Chocolate shake", "dessert": "Dessert"}
LONDON = ZoneInfo("Europe/London")


def daily_ticket(day, index):
    seed = hashlib.sha256(f"caseys-kitchen-v1:{day}:{index}".encode()).digest()
    rng = random.Random(seed)
    if index < 8:
        return rng.sample(list(FOOD), k=2 + index // 4)
    return rng.choices(list(FOOD), k=4)


class KitchenRush:
    def __init__(self, db):
        self.db = db
        with db.connect() as conn:
            conn.executescript("""
                CREATE TABLE IF NOT EXISTS kitchen_rounds (
                    id TEXT PRIMARY KEY, owner TEXT NOT NULL REFERENCES customers(customer_key),
                    day TEXT NOT NULL, started REAL NOT NULL, deadline REAL NOT NULL,
                    ranked INTEGER NOT NULL, score INTEGER NOT NULL DEFAULT 0,
                    streak INTEGER NOT NULL DEFAULT 0, ticket INTEGER NOT NULL DEFAULT 0,
                    last_serve REAL NOT NULL, finished INTEGER NOT NULL DEFAULT 0
                );
                CREATE INDEX IF NOT EXISTS kitchen_rounds_owner ON kitchen_rounds(owner, started DESC);
                CREATE UNIQUE INDEX IF NOT EXISTS kitchen_ranked_day
                    ON kitchen_rounds(owner, day) WHERE ranked=1;
                CREATE INDEX IF NOT EXISTS kitchen_board ON kitchen_rounds(day, ranked, finished, score DESC);
                CREATE TABLE IF NOT EXISTS kitchen_daily_rewards (
                    owner TEXT NOT NULL REFERENCES customers(customer_key), day TEXT NOT NULL,
                    round_id TEXT NOT NULL REFERENCES kitchen_rounds(id),
                    PRIMARY KEY(owner, day)
                );
            """)

    def _finish(self, conn, row):
        conn.execute("UPDATE kitchen_rounds SET finished=1 WHERE id=?", (row["id"],))
        if row["ranked"] and row["score"] >= TARGET:
            award = conn.execute("""INSERT INTO kitchen_daily_rewards VALUES(?,?,?)
                ON CONFLICT(owner,day) DO NOTHING""", (row["owner"], row["day"], row["id"]))
            if award.rowcount:
                now = utc_now()
                conn.execute("UPDATE customers SET loyalty_points=loyalty_points+1,updated_at=? WHERE customer_key=?",
                             (now, row["owner"]))
                conn.execute("INSERT INTO audit_log(action,details,created_at) VALUES (?,?,?)",
                             ("kitchen_rush_reward", json.dumps({"customer": row["owner"], "day": row["day"]}), now))
        return conn.execute("SELECT * FROM kitchen_rounds WHERE id=?", (row["id"],)).fetchone()

    def play(self, owner, action="state", data=None):
        data = data or {}
        with self.db.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            now = time.time()
            day = datetime.fromtimestamp(now, LONDON).date().isoformat()
            row = conn.execute("SELECT * FROM kitchen_rounds WHERE owner=? ORDER BY started DESC LIMIT 1",
                               (owner,)).fetchone()
            if row and not row["finished"] and now >= row["deadline"]:
                row = self._finish(conn, row)
            if action == "start" and (not row or row["finished"]):
                ranked = not conn.execute("SELECT 1 FROM kitchen_rounds WHERE owner=? AND day=? AND ranked=1",
                                          (owner, day)).fetchone()
                round_id = secrets.token_urlsafe(16)
                conn.execute("""INSERT INTO kitchen_rounds(id,owner,day,started,deadline,ranked,last_serve)
                    VALUES(?,?,?,?,?,?,?)""", (round_id, owner, day, now, now + DURATION, int(ranked), now))
                row = conn.execute("SELECT * FROM kitchen_rounds WHERE id=?", (round_id,)).fetchone()
            feedback = ""
            if action == "serve":
                if not row or row["id"] != data.get("round_id"):
                    raise ValueError("That round is no longer active.")
                if not row["finished"] and str(row["ticket"]) == data.get("ticket") and now - row["last_serve"] >= .4:
                    selected = data.get("foods", "").split(",")
                    target = daily_ticket(row["day"], row["ticket"])
                    correct = sorted(selected) == sorted(target)
                    streak = row["streak"] + 1 if correct else 0
                    score = 100 + (25 if streak >= 3 else 0) if correct else 0
                    feedback = (f"Order served! +{score}" if correct else "Wrong ingredients. Streak reset.")
                    conn.execute("""UPDATE kitchen_rounds SET score=score+?,streak=?,ticket=ticket+?,last_serve=?
                        WHERE id=?""", (score, streak, int(correct), now, row["id"]))
                    row = conn.execute("SELECT * FROM kitchen_rounds WHERE id=?", (row["id"],)).fetchone()
            leaderboard = conn.execute("""SELECT c.display_name AS name, r.score FROM kitchen_rounds r
                JOIN customers c ON c.customer_key=r.owner WHERE r.day=? AND r.ranked=1 AND (r.finished=1 OR r.deadline<=?)
                ORDER BY r.score DESC, r.started, r.id LIMIT 5""", (day, now)).fetchall()
            best = conn.execute("SELECT MAX(score) FROM kitchen_rounds WHERE owner=? AND finished=1",
                                (owner,)).fetchone()[0] or 0
            played = conn.execute("SELECT 1 FROM kitchen_rounds WHERE owner=? AND day=? AND ranked=1",
                                  (owner, day)).fetchone()
            reward = conn.execute("SELECT round_id FROM kitchen_daily_rewards WHERE owner=? AND day=?",
                                  (owner, day)).fetchone()
            current = None
            if row:
                remaining = max(0, round((row["deadline"] - now) * 1000))
                current = {"id": row["id"], "remaining": remaining, "ranked": bool(row["ranked"]),
                           "finished": bool(row["finished"]), "score": row["score"],
                           "streak": row["streak"], "ticket": row["ticket"],
                           "foods": daily_ticket(row["day"], row["ticket"]) if not row["finished"] else [],
                           "earned": bool(reward and reward["round_id"] == row["id"])}
            points = conn.execute("SELECT loyalty_points FROM customers WHERE customer_key=?",
                                  (owner,)).fetchone()[0]
            return {"round": current, "leaderboard": [dict(entry) for entry in leaderboard], "best": best,
                    "played": bool(played), "reward": bool(reward), "feedback": feedback,
                    "loyalty_points": points}
