from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field

from db import get_conn

router = APIRouter(tags=["sync"])

FIXED_CATS = {"rent", "health insurance"}
INVESTMENT_CATS = {"stocks"}


def classify_expense(category: str) -> str:
    c = category.strip().lower()
    if c in FIXED_CATS:
        return "fixed"
    if c in INVESTMENT_CATS:
        return "investment"
    return "variable"


class TxPatch(BaseModel):
    amount: float | None = Field(default=None, gt=0)
    category: str | None = None
    description: str | None = None
    date: str | None = None
    needs_review: int | None = None


class BudgetPut(BaseModel):
    salary: float = Field(ge=0)
    monthly_cap: float = Field(default=30000, gt=0)


class InflowCreate(BaseModel):
    month: str
    type: str
    amount: float = Field(gt=0)
    note: str = ""
    origin_date: str


class SavingsCreate(BaseModel):
    type: str
    amount: float = Field(gt=0)
    note: str = ""
    date: str


def ensure_sync_tables(conn) -> None:
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS monthly_salaries (
            month TEXT PRIMARY KEY,
            salary REAL NOT NULL DEFAULT 0,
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
        """
    )


@router.patch("/transactions/{tx_id}")
def patch_transaction(tx_id: int, body: TxPatch):
    updates = {k: v for k, v in body.model_dump().items() if v is not None}
    if not updates:
        raise HTTPException(status_code=400, detail="No fields to update")
    if "category" in updates:
        updates["expense_type"] = classify_expense(updates["category"])
    if "date" in updates:
        updates["month_tab"] = updates["date"][:7]

    set_clause = ", ".join(f"{k} = ?" for k in updates)
    conn = get_conn()
    try:
        cur = conn.execute(
            f"UPDATE transactions SET {set_clause} WHERE id = ?",
            (*updates.values(), tx_id),
        )
        conn.commit()
        if cur.rowcount == 0:
            raise HTTPException(status_code=404, detail="Transaction not found")
        row = conn.execute("SELECT * FROM transactions WHERE id = ?", (tx_id,)).fetchone()
        return dict(row)
    finally:
        conn.close()


@router.delete("/transactions/{tx_id}")
def delete_transaction(tx_id: int):
    conn = get_conn()
    try:
        cur = conn.execute("DELETE FROM transactions WHERE id = ?", (tx_id,))
        conn.commit()
        if cur.rowcount == 0:
            raise HTTPException(status_code=404, detail="Transaction not found")
        return {"deleted": True, "id": tx_id}
    finally:
        conn.close()


@router.get("/budget/{month}")
def get_budget(month: str):
    conn = get_conn()
    try:
        ensure_sync_tables(conn)
        sal = conn.execute(
            "SELECT salary FROM monthly_salaries WHERE month = ?",
            (month,),
        ).fetchone()
        cap = conn.execute(
            "SELECT monthly_cap FROM budgets WHERE category = 'TOTAL_VARIABLE'"
        ).fetchone()
        inflows = conn.execute(
            """
            SELECT id, month, type, amount, note, origin_date
            FROM extra_inflows
            WHERE month = ?
            ORDER BY id DESC
            """,
            (month,),
        ).fetchall()
        return {
            "month": month,
            "salary": sal["salary"] if sal else 0.0,
            "monthly_cap": cap["monthly_cap"] if cap else 30000.0,
            "extras": [dict(r) for r in inflows],
        }
    finally:
        conn.close()


@router.put("/budget/{month}")
def put_budget(month: str, body: BudgetPut):
    conn = get_conn()
    try:
        ensure_sync_tables(conn)
        conn.execute(
            """
            INSERT INTO monthly_salaries (month, salary, updated_at)
            VALUES (?, ?, CURRENT_TIMESTAMP)
            ON CONFLICT(month) DO UPDATE SET
                salary = excluded.salary,
                updated_at = CURRENT_TIMESTAMP
            """,
            (month, body.salary),
        )
        conn.execute(
            "UPDATE budgets SET monthly_cap = ? WHERE category = 'TOTAL_VARIABLE'",
            (body.monthly_cap,),
        )
        conn.commit()
        return {"month": month, "salary": body.salary, "monthly_cap": body.monthly_cap}
    finally:
        conn.close()


@router.post("/budget/inflows")
def create_inflow(body: InflowCreate):
    conn = get_conn()
    try:
        ensure_sync_tables(conn)
        cur = conn.execute(
            """
            INSERT INTO extra_inflows (month, type, amount, note, origin_date)
            VALUES (?, ?, ?, ?, ?)
            """,
            (
                body.month,
                body.type,
                body.amount,
                body.note.strip() or body.type,
                body.origin_date,
            ),
        )
        conn.commit()
        row = conn.execute("SELECT * FROM extra_inflows WHERE id = ?", (cur.lastrowid,)).fetchone()
        return dict(row)
    finally:
        conn.close()


@router.delete("/budget/inflows/{inflow_id}")
def delete_inflow(inflow_id: int):
    conn = get_conn()
    try:
        ensure_sync_tables(conn)
        cur = conn.execute("DELETE FROM extra_inflows WHERE id = ?", (inflow_id,))
        conn.commit()
        if cur.rowcount == 0:
            raise HTTPException(status_code=404, detail="Inflow not found")
        return {"deleted": True, "id": inflow_id}
    finally:
        conn.close()


@router.get("/savings")
def list_savings():
    conn = get_conn()
    try:
        ensure_sync_tables(conn)
        rows = conn.execute(
            """
            SELECT id, type, amount, note, date
            FROM savings_entries
            ORDER BY date DESC, id DESC
            """
        ).fetchall()
        balance = sum(r["amount"] if r["type"] == "in" else -r["amount"] for r in rows)
        return {"balance": balance, "entries": [dict(r) for r in rows]}
    finally:
        conn.close()


@router.post("/savings")
def create_savings(body: SavingsCreate):
    if body.type not in ("in", "out"):
        raise HTTPException(status_code=400, detail="type must be 'in' or 'out'")
    conn = get_conn()
    try:
        ensure_sync_tables(conn)
        cur = conn.execute(
            """
            INSERT INTO savings_entries (type, amount, note, date)
            VALUES (?, ?, ?, ?)
            """,
            (
                body.type,
                body.amount,
                body.note.strip() or ("Deposit" if body.type == "in" else "Withdrawal"),
                body.date,
            ),
        )
        conn.commit()
        row = conn.execute("SELECT * FROM savings_entries WHERE id = ?", (cur.lastrowid,)).fetchone()
        return dict(row)
    finally:
        conn.close()


@router.delete("/savings/{entry_id}")
def delete_savings(entry_id: int):
    conn = get_conn()
    try:
        ensure_sync_tables(conn)
        cur = conn.execute("DELETE FROM savings_entries WHERE id = ?", (entry_id,))
        conn.commit()
        if cur.rowcount == 0:
            raise HTTPException(status_code=404, detail="Savings entry not found")
        return {"deleted": True, "id": entry_id}
    finally:
        conn.close()