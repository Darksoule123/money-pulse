import calendar
import hashlib
import os
import re
import sqlite3
from datetime import date, datetime, timedelta
from typing import Optional

import httpx
from fastapi import FastAPI, Header, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel

from analytics import build_analytics_overview
from db import get_conn

app = FastAPI(title="Money Pulse API")

allowed_origins_env = os.getenv("ALLOWED_ORIGINS", "*").strip()
allowed_origins = (
    ["*"]
    if allowed_origins_env == "*"
    else [o.strip() for o in allowed_origins_env.split(",") if o.strip()]
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=allowed_origins,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

FIXED_CATS = {"rent", "health insurance"}
INVESTMENT_CATS = {"stocks"}

TIER_30K = 30000.0
TIER_32K = 32000.0
TIER_33_5K = 33500.0

WEEKDAY_OFFSETS = {
    "mon": 0, "monday": 0,
    "tue": 1, "tuesday": 1,
    "wed": 2, "wednesday": 2,
    "thu": 3, "thursday": 3,
    "fri": 4, "friday": 4,
    "sat": 5, "saturday": 5,
    "sun": 6, "sunday": 6,
}

YM_RE = re.compile(r"^\d{4}-\d{2}$")


def get_telegram_config() -> tuple[str, str]:
    return (
        os.getenv("TELEGRAM_BOT_TOKEN", "").strip(),
        os.getenv("TELEGRAM_CHAT_ID", "").strip(),
    )


class TxCreate(BaseModel):
    description: str
    category: str
    amount: float
    date: Optional[str] = None
    source: str = "web_app"


class TxPatch(BaseModel):
    description: Optional[str] = None
    category: Optional[str] = None
    amount: Optional[float] = None
    date: Optional[str] = None


class BudgetPut(BaseModel):
    salary: float = 0.0
    monthly_cap: float = TIER_30K


class InflowCreate(BaseModel):
    month: str
    type: str
    amount: float
    note: str = ""
    origin_date: Optional[str] = None


class SavingsCreate(BaseModel):
    type: str  # "in" | "out"
    amount: float
    note: str = ""
    date: Optional[str] = None


def classify_expense(category: str) -> str:
    c = (category or "").strip().lower()
    if c in FIXED_CATS:
        return "fixed"
    if c in INVESTMENT_CATS:
        return "investment"
    return "variable"


def ensure_tables(conn) -> None:
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS telegram_tier_alerts (
            month_key TEXT NOT NULL,
            tier TEXT NOT NULL,
            sent_at TEXT NOT NULL,
            PRIMARY KEY (month_key, tier)
        )
        """
    )

    existing_budgets = conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name='budgets'"
    ).fetchone()

    if existing_budgets:
        cols_rows = conn.execute("PRAGMA table_info(budgets)").fetchall()
        col_names = {r["name"] if hasattr(r, "keys") else r[1] for r in cols_rows}

        if "month" not in col_names:
            legacy_name = "budgets_legacy"
            suffix = 1
            while conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
                (legacy_name,),
            ).fetchone():
                suffix += 1
                legacy_name = f"budgets_legacy_{suffix}"

            conn.execute(f"ALTER TABLE budgets RENAME TO {legacy_name}")
            conn.execute(
                """
                CREATE TABLE budgets (
                    month TEXT PRIMARY KEY,
                    salary REAL NOT NULL DEFAULT 0,
                    monthly_cap REAL NOT NULL DEFAULT 30000
                )
                """
            )

            month_src = next(
                (c for c in ("month_key", "ym", "period", "id") if c in col_names),
                None,
            )
            salary_src = "salary" if "salary" in col_names else None
            cap_src = "monthly_cap" if "monthly_cap" in col_names else None

            if month_src and salary_src:
                cap_expr = cap_src if cap_src else "30000"
                conn.execute(
                    f"""
                    INSERT OR IGNORE INTO budgets (month, salary, monthly_cap)
                    SELECT CAST({month_src} AS TEXT), COALESCE({salary_src}, 0), COALESCE({cap_expr}, 30000)
                    FROM {legacy_name}
                    WHERE {month_src} IS NOT NULL
                    """
                )
        else:
            if "monthly_cap" not in col_names:
                conn.execute("ALTER TABLE budgets ADD COLUMN monthly_cap REAL NOT NULL DEFAULT 30000")
    else:
        conn.execute(
            """
            CREATE TABLE budgets (
                month TEXT PRIMARY KEY,
                salary REAL NOT NULL DEFAULT 0,
                monthly_cap REAL NOT NULL DEFAULT 30000
            )
            """
        )

    conn.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_budgets_month ON budgets(month)")

    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS budget_inflows (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            month TEXT NOT NULL,
            type TEXT NOT NULL,
            amount REAL NOT NULL,
            note TEXT NOT NULL DEFAULT '',
            origin_date TEXT
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS savings_entries (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            type TEXT NOT NULL,
            amount REAL NOT NULL,
            note TEXT NOT NULL DEFAULT '',
            date TEXT NOT NULL
        )
        """
    )
    conn.commit()


async def send_telegram(text: str, chat_id: Optional[str] = None) -> bool:
    token, default_chat_id = get_telegram_config()
    target_chat = (chat_id or default_chat_id).strip()
    if not token or not target_chat:
        return False
    url = f"https://api.telegram.org/bot{token}/sendMessage"
    async with httpx.AsyncClient(timeout=15) as client:
        resp = await client.post(url, json={"chat_id": target_chat, "text": text})
        return resp.status_code == 200


def compute_tiered_caps(rent_spent: float, variable_spent: float):
    combined = rent_spent + variable_spent
    cap_30k = max(TIER_30K - rent_spent, 0.0)
    cap_32k = max(TIER_32K - rent_spent, 0.0)
    cap_33_5k = max(TIER_33_5K - rent_spent, 0.0)

    if combined >= TIER_33_5K:
        tier_name, active_combined_target, active_var_cap = "33.5k_reached", TIER_33_5K, cap_33_5k
    elif combined >= TIER_32K:
        tier_name, active_combined_target, active_var_cap = "32k_reached", TIER_33_5K, cap_33_5k
    elif combined >= TIER_30K:
        tier_name, active_combined_target, active_var_cap = "30k_reached", TIER_32K, cap_32k
    else:
        tier_name, active_combined_target, active_var_cap = "under_30k", TIER_30K, cap_30k

    return {
        "rent_spent": round(rent_spent, 2),
        "combined_rent_variable": round(combined, 2),
        "tier_name": tier_name,
        "active_combined_target": active_combined_target,
        "var_cap_30k": round(cap_30k, 2),
        "var_cap_32k": round(cap_32k, 2),
        "var_cap_33_5k": round(cap_33_5k, 2),
        "active_var_cap": round(active_var_cap, 2),
        "remaining_active_var": round(active_var_cap - variable_spent, 2),
    }


def compute_forecast(conn, ym: str):
    year, month = map(int, ym.split("-"))
    days_in_month = calendar.monthrange(year, month)[1]
    today = date.today()
    if (today.year, today.month) == (year, month):
        days_elapsed = max(today.day, 1)
    elif (year, month) < (today.year, today.month):
        days_elapsed = days_in_month
    else:
        days_elapsed = 1

    rows = conn.execute(
        """
        SELECT expense_type, category, COALESCE(SUM(amount), 0) AS total
        FROM transactions
        WHERE substr(date, 1, 7) = ?
        GROUP BY expense_type, category
        """,
        (ym,),
    ).fetchall()

    variable_spent = sum(r["total"] for r in rows if r["expense_type"] == "variable")
    fixed_spent = sum(r["total"] for r in rows if r["expense_type"] == "fixed")
    investment_spent = sum(r["total"] for r in rows if r["expense_type"] == "investment")
    rent_spent = sum(r["total"] for r in rows if (r["category"] or "").strip().lower() == "rent")

    projected_variable = round((variable_spent / days_elapsed) * days_in_month, 2)
    tiers = compute_tiered_caps(rent_spent, variable_spent)
    active_cap = tiers["active_var_cap"]
    remaining_days = max(days_in_month - days_elapsed, 0)
    remaining_cap = max(active_cap - variable_spent, 0.0)
    safe_daily = round(remaining_cap / remaining_days, 2) if remaining_days else 0.0

    return {
        "month": ym,
        "variable_spent": round(variable_spent, 2),
        "fixed_spent": round(fixed_spent, 2),
        "investment_spent": round(investment_spent, 2),
        "total_cash_out": round(variable_spent + fixed_spent + investment_spent, 2),
        "monthly_cap": active_cap,
        "projected_variable": projected_variable,
        "days_elapsed": days_elapsed,
        "days_in_month": days_in_month,
        "remaining_days": remaining_days,
        "safe_daily_spend": safe_daily,
        "pct_of_cap": round((variable_spent / active_cap) * 100, 1) if active_cap else 0.0,
        **tiers,
    }


async def send_new_tier_alerts(conn, ym: str, forecast: dict, chat_id: Optional[str] = None) -> list[str]:
    ensure_tables(conn)
    combined = forecast["combined_rent_variable"]
    sent_tiers: list[str] = []
    thresholds = [
        ("30k", TIER_30K, f"You're out of ₹30k (Rent + Variable: ₹{combined:,.0f}). Variable cap is now ₹{forecast['var_cap_32k']:,.0f}."),
        ("32k", TIER_32K, f"₹32k combined limit is gone too (Rent + Variable: ₹{combined:,.0f}). Variable cap is now ₹{forecast['var_cap_33_5k']:,.0f}."),
        ("33.5k", TIER_33_5K, f"Hard ceiling hit: ₹33.5k combined limit crossed (Rent + Variable: ₹{combined:,.0f})."),
    ]
    for tier_key, cutoff, message in thresholds:
        if combined < cutoff:
            continue
        if conn.execute(
            "SELECT 1 FROM telegram_tier_alerts WHERE month_key = ? AND tier = ?", (ym, tier_key)
        ).fetchone():
            continue
        if await send_telegram(message, chat_id=chat_id):
            conn.execute(
                "INSERT INTO telegram_tier_alerts (month_key, tier, sent_at) VALUES (?, ?, ?)",
                (ym, tier_key, datetime.utcnow().isoformat()),
            )
            conn.commit()
            sent_tiers.append(tier_key)
    return sent_tiers


@app.get("/health")
def health():
    return {"status": "ok"}


@app.get("/analytics/overview")
def analytics_overview(month: Optional[str] = None):
    ym = month or datetime.now().strftime("%Y-%m")
    conn = get_conn()
    try:
        ensure_tables(conn)
        return build_analytics_overview(conn, ym, compute_forecast)
    finally:
        conn.close()


@app.get("/summary")
def summary(month: Optional[str] = None):
    ym = month or datetime.now().strftime("%Y-%m")
    conn = get_conn()
    try:
        ensure_tables(conn)
        forecast = compute_forecast(conn, ym)
        monthly_series = [
            dict(r)
            for r in conn.execute(
                """
                SELECT substr(date, 1, 7) AS month,
                       ROUND(SUM(CASE WHEN expense_type='variable' THEN amount ELSE 0 END), 2) AS variable_spend,
                       ROUND(SUM(CASE WHEN expense_type='fixed' THEN amount ELSE 0 END), 2) AS fixed_spend,
                       ROUND(SUM(CASE WHEN expense_type='investment' THEN amount ELSE 0 END), 2) AS investment_spend
                FROM transactions
                WHERE date IS NOT NULL
                GROUP BY substr(date, 1, 7)
                ORDER BY month
                """
            ).fetchall()
        ]
        dow_series = [
            dict(r)
            for r in conn.execute(
                """
                SELECT CAST(strftime('%w', date) AS INTEGER) AS dow,
                       ROUND(SUM(amount), 2) AS total,
                       COUNT(*) AS tx_count
                FROM transactions
                WHERE date IS NOT NULL AND expense_type = 'variable'
                GROUP BY dow
                ORDER BY dow
                """
            ).fetchall()
        ]
        top_descriptions = [
            dict(r)
            for r in conn.execute(
                """
                SELECT description, category, COUNT(*) AS tx_count, ROUND(SUM(amount), 2) AS total
                FROM transactions
                WHERE expense_type = 'variable'
                GROUP BY LOWER(TRIM(description)), category
                ORDER BY total DESC
                LIMIT 10
                """
            ).fetchall()
        ]
        review_count = conn.execute(
            "SELECT COUNT(*) AS c FROM transactions WHERE needs_review = 1"
        ).fetchone()["c"]
        return {
            "forecast": forecast,
            "monthly_series": monthly_series,
            "dow_series": dow_series,
            "top_descriptions": top_descriptions,
            "review_count": review_count,
        }
    finally:
        conn.close()


@app.get("/transactions")
def list_transactions(month: Optional[str] = None, needs_review: Optional[int] = None, limit: int = 500):
    conn = get_conn()
    try:
        clauses, params = [], []
        if month:
            clauses.append("substr(date, 1, 7) = ?")
            params.append(month)
        if needs_review is not None:
            clauses.append("needs_review = ?")
            params.append(needs_review)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        rows = conn.execute(
            f"SELECT * FROM transactions {where} ORDER BY COALESCE(date, '9999-99-99') DESC, id DESC LIMIT ?",
            (*params, limit),
        ).fetchall()
        return [dict(r) for r in rows]
    finally:
        conn.close()


@app.post("/transactions")
async def create_transaction(tx: TxCreate):
    if tx.amount <= 0:
        raise HTTPException(status_code=400, detail="Amount must be positive")
    tx_date = tx.date or date.today().isoformat()
    ym = tx_date[:7]
    cat = (tx.category or "").strip() or "Uncategorised"
    exp_type = classify_expense(cat)
    tx_hash = hashlib.sha256(
        f"{tx.source}|{tx_date}|{tx.description.strip().lower()}|{tx.amount:.2f}|{datetime.utcnow().timestamp()}".encode()
    ).hexdigest()[:16]

    conn = get_conn()
    try:
        ensure_tables(conn)
        cur = conn.execute(
            """
            INSERT INTO transactions (tx_hash, date, month_tab, description, category, expense_type, amount, source)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (tx_hash, tx_date, ym, tx.description.strip(), cat, exp_type, tx.amount, tx.source),
        )
        conn.commit()
        forecast = compute_forecast(conn, ym)
        sent_tiers = await send_new_tier_alerts(conn, ym, forecast)
        return {"status": "saved", "id": cur.lastrowid, "forecast": forecast, "alerts_sent": sent_tiers}
    finally:
        conn.close()


@app.patch("/transactions/{tx_id}")
def patch_transaction(tx_id: int, patch: TxPatch):
    conn = get_conn()
    try:
        row = conn.execute("SELECT * FROM transactions WHERE id = ?", (tx_id,)).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="Transaction not found")
        new_amount = patch.amount if patch.amount is not None else row["amount"]
        new_cat = (patch.category if patch.category is not None else row["category"]).strip()
        new_desc = (patch.description if patch.description is not None else row["description"]).strip()
        new_date = patch.date or row["date"]
        new_type = classify_expense(new_cat)
        conn.execute(
            """
            UPDATE transactions
            SET amount = ?, category = ?, expense_type = ?, description = ?, date = ?, month_tab = ?
            WHERE id = ?
            """,
            (new_amount, new_cat, new_type, new_desc, new_date, new_date[:7], tx_id),
        )
        conn.commit()
        return {"status": "updated", "id": tx_id}
    finally:
        conn.close()


@app.delete("/transactions/{tx_id}")
def delete_transaction(tx_id: int):
    conn = get_conn()
    try:
        cur = conn.execute("DELETE FROM transactions WHERE id = ?", (tx_id,))
        conn.commit()
        if cur.rowcount == 0:
            raise HTTPException(status_code=404, detail="Transaction not found")
        return {"status": "deleted", "id": tx_id}
    finally:
        conn.close()


@app.get("/budget/{ym}")
def get_budget(ym: str):
    if not YM_RE.match(ym):
        raise HTTPException(status_code=400, detail="Invalid month format; expected YYYY-MM")
    conn = get_conn()
    try:
        ensure_tables(conn)
        row = conn.execute("SELECT salary, monthly_cap FROM budgets WHERE month = ?", (ym,)).fetchone()
        extras = [
            dict(r)
            for r in conn.execute(
                "SELECT id, month, type, amount, note, origin_date FROM budget_inflows WHERE month = ? ORDER BY id DESC",
                (ym,),
            ).fetchall()
        ]
        return {
            "month": ym,
            "salary": float(row["salary"]) if row and row["salary"] is not None else 0.0,
            "monthly_cap": float(row["monthly_cap"]) if row and row["monthly_cap"] is not None else TIER_30K,
            "extras": extras,
        }
    except sqlite3.Error as exc:
        raise HTTPException(status_code=500, detail=f"Budget read error: {exc}") from exc
    finally:
        conn.close()


@app.put("/budget/{ym}")
def put_budget(ym: str, payload: BudgetPut):
    if not YM_RE.match(ym):
        raise HTTPException(status_code=400, detail="Invalid month format; expected YYYY-MM")
    salary = float(payload.salary or 0.0)
    monthly_cap = float(payload.monthly_cap or TIER_30K)
    conn = get_conn()
    try:
        ensure_tables(conn)
        conn.execute(
            """
            INSERT INTO budgets (month, salary, monthly_cap) VALUES (?, ?, ?)
            ON CONFLICT(month) DO UPDATE SET salary = excluded.salary, monthly_cap = excluded.monthly_cap
            """,
            (ym, salary, monthly_cap),
        )
        conn.commit()
        return {"status": "saved", "month": ym, "salary": salary, "monthly_cap": monthly_cap}
    except sqlite3.Error as exc:
        conn.rollback()
        raise HTTPException(status_code=500, detail=f"Budget write error: {exc}") from exc
    finally:
        conn.close()


@app.post("/budget/inflows")
def create_inflow(payload: InflowCreate):
    if payload.amount <= 0:
        raise HTTPException(status_code=400, detail="Amount must be positive")
    conn = get_conn()
    try:
        ensure_tables(conn)
        cur = conn.execute(
            "INSERT INTO budget_inflows (month, type, amount, note, origin_date) VALUES (?, ?, ?, ?, ?)",
            (payload.month, payload.type, payload.amount, payload.note, payload.origin_date),
        )
        conn.commit()
        return {
            "id": cur.lastrowid,
            "month": payload.month,
            "type": payload.type,
            "amount": payload.amount,
            "note": payload.note,
            "origin_date": payload.origin_date,
        }
    finally:
        conn.close()


@app.delete("/budget/inflows/{inflow_id}")
def delete_inflow(inflow_id: int):
    conn = get_conn()
    try:
        cur = conn.execute("DELETE FROM budget_inflows WHERE id = ?", (inflow_id,))
        conn.commit()
        if cur.rowcount == 0:
            raise HTTPException(status_code=404, detail="Inflow not found")
        return {"status": "deleted", "id": inflow_id}
    finally:
        conn.close()


@app.get("/savings")
def get_savings():
    conn = get_conn()
    try:
        ensure_tables(conn)
        entries = [
            dict(r)
            for r in conn.execute(
                "SELECT id, type, amount, note, date FROM savings_entries ORDER BY date DESC, id DESC"
            ).fetchall()
        ]
        return {"entries": entries}
    finally:
        conn.close()


@app.post("/savings")
def create_savings(payload: SavingsCreate):
    if payload.amount <= 0:
        raise HTTPException(status_code=400, detail="Amount must be positive")
    tx_date = payload.date or date.today().isoformat()
    conn = get_conn()
    try:
        ensure_tables(conn)
        cur = conn.execute(
            "INSERT INTO savings_entries (type, amount, note, date) VALUES (?, ?, ?, ?)",
            (payload.type, payload.amount, payload.note, tx_date),
        )
        conn.commit()
        return {
            "id": cur.lastrowid,
            "type": payload.type,
            "amount": payload.amount,
            "note": payload.note,
            "date": tx_date,
        }
    finally:
        conn.close()


@app.delete("/savings/{entry_id}")
def delete_savings(entry_id: int):
    conn = get_conn()
    try:
        cur = conn.execute("DELETE FROM savings_entries WHERE id = ?", (entry_id,))
        conn.commit()
        if cur.rowcount == 0:
            raise HTTPException(status_code=404, detail="Savings entry not found")
        return {"status": "deleted", "id": entry_id}
    finally:
        conn.close()


@app.post("/telegram/webhook")
async def telegram_webhook(payload: dict):
    message = payload.get("message") or payload.get("edited_message") or {}
    chat_id = str((message.get("chat") or {}).get("id") or "").strip() or None
    msg = (message.get("text") or "").strip()
    if not msg:
        return {"ok": True}
    lowered = msg.lower()

    if lowered in ("/summary", "/today", "summary", "today"):
        conn = get_conn()
        try:
            f = compute_forecast(conn, datetime.now().strftime("%Y-%m"))
            text = (
                f"Money Pulse ({f['month']})\n"
                f"Variable: ₹{f['variable_spent']:,.0f} / ₹{f['active_var_cap']:,.0f}\n"
                f"Rent + Variable: ₹{f['combined_rent_variable']:,.0f}\n"
                f"Safe daily left: ₹{f['safe_daily_spend']:,.0f}/day"
            )
        finally:
            conn.close()
        await send_telegram(text, chat_id=chat_id)
        return {"ok": True}

    date_str = lowered if (len(lowered) == 10 and lowered[4] == "-" and lowered[7] == "-") else (
        lowered.split(maxsplit=1)[1].strip() if lowered.startswith("/date ") else None
    )
    if date_str:
        try:
            parsed = date.fromisoformat(date_str).isoformat()
        except ValueError:
            await send_telegram("Use YYYY-MM-DD, e.g. /date 2026-12-21", chat_id=chat_id)
            return {"ok": True}
        conn = get_conn()
        try:
            rows = conn.execute(
                "SELECT description, category, amount FROM transactions WHERE date = ? ORDER BY id DESC",
                (parsed,),
            ).fetchall()
            total = sum(float(r["amount"]) for r in rows)
            lines = [f"Money Pulse ({parsed}) — Total: ₹{total:,.0f}"] + [
                f"• {r['description']} ({r['category']}): ₹{float(r['amount']):,.0f}" for r in rows[:15]
            ]
        finally:
            conn.close()
        await send_telegram("\n".join(lines), chat_id=chat_id)
        return {"ok": True}

    day_key = lowered.removeprefix("/day ").strip()
    if day_key in WEEKDAY_OFFSETS:
        ref = date.today()
        monday = ref - timedelta(days=ref.weekday())
        target = (monday + timedelta(days=WEEKDAY_OFFSETS[day_key])).isoformat()
        return await telegram_webhook({"message": {"chat": {"id": chat_id}, "text": f"/date {target}"}})

    if lowered in ("/week", "week"):
        today = date.today()
        monday = (today - timedelta(days=today.weekday())).isoformat()
        conn = get_conn()
        try:
            rows = conn.execute(
                "SELECT category, amount FROM transactions WHERE date BETWEEN ? AND ?",
                (monday, today.isoformat()),
            ).fetchall()
            total = sum(float(r["amount"]) for r in rows)
            text = f"Week ({monday} to {today.isoformat()}): ₹{total:,.0f} ({len(rows)} entries)"
        finally:
            conn.close()
        await send_telegram(text, chat_id=chat_id)
        return {"ok": True}

    if lowered.startswith("/range "):
        parts = lowered.split()
        if len(parts) != 3:
            await send_telegram("Use /range YYYY-MM-DD YYYY-MM-DD", chat_id=chat_id)
            return {"ok": True}
        start_d, end_d = sorted([date.fromisoformat(parts[1]).isoformat(), date.fromisoformat(parts[2]).isoformat()])
        conn = get_conn()
        try:
            rows = conn.execute(
                "SELECT amount FROM transactions WHERE date BETWEEN ? AND ?", (start_d, end_d)
            ).fetchall()
            total = sum(float(r["amount"]) for r in rows)
            text = f"Range ({start_d} to {end_d}): ₹{total:,.0f} ({len(rows)} entries)"
        finally:
            conn.close()
        await send_telegram(text, chat_id=chat_id)
        return {"ok": True}

    parts = msg.split(maxsplit=2)
    if len(parts) < 3:
        await send_telegram("Format: <amount> <Category> <description>", chat_id=chat_id)
        return {"ok": True}
    amt = float(parts[0].replace("₹", "").replace(",", ""))
    res = await create_transaction(TxCreate(amount=amt, category=parts[1], description=parts[2], source="telegram"))
    f = res["forecast"]
    await send_telegram(
        f"Logged ₹{amt:,.0f} ({parts[1]}). Variable: ₹{f['variable_spent']:,.0f} / ₹{f['active_var_cap']:,.0f}",
        chat_id=chat_id,
    )
    return {"ok": True}


@app.post("/telegram/daily-summary")
async def telegram_daily_summary(x_cron_secret: Optional[str] = Header(default=None)):
    cron_secret = os.getenv("CRON_SECRET", "").strip()
    if cron_secret and x_cron_secret != cron_secret:
        raise HTTPException(status_code=401, detail="Unauthorized")
    conn = get_conn()
    try:
        ym = datetime.now().strftime("%Y-%m")
        f = compute_forecast(conn, ym)
        text = f"Money Pulse ({ym}) — Variable: ₹{f['variable_spent']:,.0f} / ₹{f['active_var_cap']:,.0f}"
        sent = await send_telegram(text)
        alerts_sent = await send_new_tier_alerts(conn, ym, f)
        return {"sent": sent, "tier_name": f["tier_name"], "alerts_sent": alerts_sent}
    finally:
        conn.close()