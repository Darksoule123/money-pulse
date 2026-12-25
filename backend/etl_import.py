import hashlib
import re
import sqlite3
from datetime import datetime as dt
import pandas as pd

DB_PATH = "money_pulse.db"
XLSX_PATH = "Expenses_26.xlsx"

# Exact tabs from Expenses 26 (skipping 'Stocks' and 'Jan 26')
MONTH_TABS = {
    "Feb 26": ("2026-02", 2026, 2),
    "March 26": ("2026-03", 2026, 3),
    "April 26": ("2026-04", 2026, 4),
    "May26": ("2026-05", 2026, 5),
    "June 26": ("2026-06", 2026, 6),
    "July 26": ("2026-07", 2026, 7),
    "Aug 26": ("2026-08", 2026, 8),
    "Sept 26": ("2026-09", 2026, 9),
    "Oct 26": ("2026-10", 2026, 10),
    "Nov 26": ("2026-11", 2026, 11),
    "Dec 26": ("2026-12", 2026, 12),
}

FIXED_CATS = {"rent", "health insurance"}
INVESTMENT_CATS = {"stocks"}

def classify_expense(category: str) -> str:
    c = category.strip().lower()
    if c in FIXED_CATS:
        return "fixed"
    if c in INVESTMENT_CATS:
        return "investment"
    return "variable"

def make_hash(tab: str, row_idx: int, desc: str, amt: float) -> str:
    raw = f"{tab}|{row_idx}|{desc.strip().lower()}|{amt:.2f}"
    return hashlib.sha256(raw.encode()).hexdigest()[:16]

def clean_amount(val):
    if pd.isna(val):
        return None
    s = re.sub(r"[^\d.\-]", "", str(val))
    try:
        return float(s) if s else None
    except ValueError:
        return None

def parse_indian_date(val, exp_year: int, exp_month: int):
    if pd.isna(val):
        return None, 1, "Missing date"

    if isinstance(val, (pd.Timestamp, dt)):
        d = val.date()
        # Fix classic MM/DD vs DD/MM flip if month matches day inside the tab
        if (d.year, d.month) != (exp_year, exp_month) and d.day == exp_month and 1 <= d.month <= 12:
            try:
                d = d.replace(year=exp_year, month=exp_month, day=d.month)
            except ValueError:
                pass
    else:
        parsed = pd.to_datetime(str(val).strip(), dayfirst=True, errors="coerce")
        if pd.isna(parsed):
            return None, 1, "Unparseable date"
        d = parsed.date()

    if d.year != exp_year or d.month != exp_month:
        return d.isoformat(), 1, f"Date {d.isoformat()} outside tab"
    return d.isoformat(), 0, None

def init_db(conn):
    with open("schema.sql", "r", encoding="utf-8") as f:
        conn.executescript(f.read())
    starter_budgets = [
        ("TOTAL_VARIABLE", 18000.0),
        ("Food", 7000.0),
        ("Transport", 2500.0),
        ("Personal", 3000.0),
    ]
    conn.executemany(
        "INSERT OR IGNORE INTO budgets (category, monthly_cap) VALUES (?, ?)",
        starter_budgets,
    )

def main():
    conn = sqlite3.connect(DB_PATH)
    init_db(conn)

    # Clear prior imported rows so re-imports reflect the updated date logic
    conn.execute("DELETE FROM transactions WHERE source = 'sheet_import'")
    conn.commit()

    total_inserted = 0
    total_flagged = 0

    for tab, (ym_key, exp_year, exp_month) in MONTH_TABS.items():
        df = pd.read_excel(XLSX_PATH, sheet_name=tab, usecols="A:E", skiprows=4)
        df.columns = ["si_no", "description", "category", "date", "price"]
        df = df.dropna(subset=["description", "price"])

        for idx, row in df.iterrows():
            desc = str(row["description"]).strip()
            raw_cat = "" if pd.isna(row["category"]) else str(row["category"]).strip()
            amt = clean_amount(row["price"])

            if not desc or amt is None or amt == 0:
                continue

            date_str, needs_review, review_note = parse_indian_date(row["date"], exp_year, exp_month)
            exp_type = classify_expense(raw_cat)
            tx_hash = make_hash(tab, idx, desc, amt)

            cur = conn.execute(
                """
                INSERT OR IGNORE INTO transactions
                (tx_hash, date, month_tab, description, category, expense_type, amount, needs_review, review_note, source)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'sheet_import')
                """,
                (
                    tx_hash,
                    date_str,
                    tab,
                    desc,
                    raw_cat or "Uncategorised",
                    exp_type,
                    amt,
                    needs_review,
                    review_note,
                ),
            )
            if cur.rowcount:
                total_inserted += 1
                if needs_review:
                    total_flagged += 1

    conn.commit()
    conn.close()
    print(f"Done! Inserted {total_inserted} rows ({total_flagged} flagged for review).")

if __name__ == "__main__":
    main()