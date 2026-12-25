import os
import sqlite3
from pathlib import Path

DB_PATH = Path(os.getenv("DB_PATH", "money_pulse.db"))


def get_conn() -> sqlite3.Connection:
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(DB_PATH, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    return conn


def init_db() -> None:
    with get_conn() as conn:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS transactions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                amount REAL NOT NULL CHECK (amount > 0),
                category TEXT NOT NULL,
                expense_type TEXT NOT NULL DEFAULT 'variable',
                description TEXT NOT NULL,
                date TEXT NOT NULL,
                source TEXT NOT NULL DEFAULT 'web_app',
                needs_review INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            );

            CREATE TABLE IF NOT EXISTS monthly_budgets (
                month TEXT PRIMARY KEY,
                salary REAL NOT NULL DEFAULT 0,
                monthly_cap REAL NOT NULL DEFAULT 18000,
                updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            );

            CREATE TABLE IF NOT EXISTS extra_inflows (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                month TEXT NOT NULL,
                type TEXT NOT NULL,
                amount REAL NOT NULL CHECK (amount > 0),
                note TEXT NOT NULL,
                origin_date TEXT NOT NULL,
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            );

            CREATE TABLE IF NOT EXISTS savings_entries (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                type TEXT NOT NULL CHECK (type IN ('in', 'out')),
                amount REAL NOT NULL CHECK (amount > 0),
                note TEXT NOT NULL,
                date TEXT NOT NULL,
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            );

            CREATE INDEX IF NOT EXISTS idx_tx_date ON transactions(date);
            CREATE INDEX IF NOT EXISTS idx_inflows_month ON extra_inflows(month);
            CREATE INDEX IF NOT EXISTS idx_savings_date ON savings_entries(date);
            """
        )