import os
import hashlib
import sqlite3
from typing import List, Dict, Optional

DATA_DIR = "/data" if os.path.exists("/data") else "."
DB_PATH = os.path.join(DATA_DIR, "jeeves.db")


def init_db():
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS transactions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                tx_hash TEXT UNIQUE,
                bank TEXT NOT NULL,
                tx_date TEXT NOT NULL,
                amount REAL NOT NULL,
                tx_type TEXT NOT NULL,
                category TEXT,
                merchant TEXT,
                raw_description TEXT
            )
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS goals (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                title TEXT NOT NULL,
                target_amount REAL NOT NULL,
                deadline TEXT,
                created_at TEXT DEFAULT CURRENT_DATE
            )
        """)
        conn.execute("CREATE INDEX IF NOT EXISTS idx_tx_date ON transactions(tx_date)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_tx_type ON transactions(tx_type)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_tx_category ON transactions(category)")
        conn.commit()


def make_tx_hash(bank: str, tx_date: str, amount: float, raw_desc: str) -> str:
    payload = f"{bank}|{tx_date}|{amount:.2f}|{raw_desc.strip()}"
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def save_transactions(transactions: List[Dict]) -> Dict[str, int]:
    inserted, duplicates, transfers = 0, 0, 0
    with sqlite3.connect(DB_PATH) as conn:
        cursor = conn.cursor()
        for tx in transactions:
            tx_hash = make_tx_hash(tx["bank"], tx["tx_date"], tx["amount"], tx["raw_description"])
            try:
                cursor.execute("""
                    INSERT INTO transactions (tx_hash, bank, tx_date, amount, tx_type, category, merchant, raw_description)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """, (
                    tx_hash, tx["bank"], tx["tx_date"], tx["amount"],
                    tx["tx_type"], tx["category"], tx["merchant"], tx["raw_description"]
                ))
                inserted += 1
                if tx["tx_type"] == "transfer":
                    transfers += 1
            except sqlite3.IntegrityError:
                duplicates += 1
        conn.commit()
    return {"inserted": inserted, "duplicates": duplicates, "transfers": transfers}


def get_uncategorized_merchants() -> List[str]:
    with sqlite3.connect(DB_PATH) as conn:
        rows = conn.execute(
            "SELECT DISTINCT merchant FROM transactions "
            "WHERE category = 'Не определено' AND tx_type = 'expense'"
        ).fetchall()
    return [r[0] for r in rows if r[0]]


def update_merchant_category(merchant: str, category: str):
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute(
            "UPDATE transactions SET category = ? WHERE merchant = ? AND category = 'Не определено'",
            (category, merchant)
        )
        conn.commit()


def set_goal(title: str, target_amount: float, deadline: Optional[str] = None):
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute("DELETE FROM goals")  # Держим одну активную главную цель для фокуса
        conn.execute(
            "INSERT INTO goals (title, target_amount, deadline) VALUES (?, ?, ?)",
            (title, target_amount, deadline)
        )
        conn.commit()


def get_active_goal() -> Optional[Dict]:
    with sqlite3.connect(DB_PATH) as conn:
        # ORDER BY id DESC — чтобы при нескольких строках возвращалась последняя, а не произвольная
        row = conn.execute(
            "SELECT title, target_amount, deadline FROM goals ORDER BY id DESC LIMIT 1"
        ).fetchone()
    if not row:
        return None
    return {"title": row[0], "target_amount": row[1], "deadline": row[2]}
