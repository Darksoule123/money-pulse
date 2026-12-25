import calendar
import hashlib
import os
from datetime import date, datetime
from typing import Optional

import httpx
from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel

from db import get_conn
from routes_sync import router as sync_router

app = FastAPI(title="Money Pulse API")

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],  # tighten to your Vercel URL once deployed
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

app.include_router(sync_router)

FIXED_CATS = {"rent", "health insurance"}
INVESTMENT_CATS = {"stocks"}

TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "")
TELEGRAM_CHAT_ID = os.getenv("TELEGRAM_CHAT_ID", "")


class TxCreate(BaseModel):
    description: str
    category: str
    amount: float
    date: Optional[str] = None  # YYYY-MM-DD
    source: str = "web_app"


def classify_expense(category: str) -> str:
    c = category.strip().lower()
    if c in FIXED_CATS:
        return "fixed"
    if c in INVESTMENT_CATS:
        return "investment"
    return "variable"


async def send_telegram(text: str):
    if not TELEGRAM_BOT_TOKEN or not TELEGRAM_CHAT_ID:
        return
    url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage"
    async with httpx.AsyncClient(timeout=10) as client:
        await client.post(url, json={"chat_id": TELEGRAM_CHAT_ID, "text": text})


def compute_forecast(conn, ym: str):
    year, month = map(int, ym.split("-"))
    days_in_month = calendar.monthrange(year, month)[1]
    today = date.today()
    if today.year == year and today.month == month:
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

    daily_rate = variable_spent / days_elapsed
    projected_variable = round(daily_rate * days_in_month, 2)

    cap_row = conn.execute(
        "SELECT monthly_cap FROM budgets WHERE category = 'TOTAL_VARIABLE'"
    ).fetchone()
    monthly_cap = cap_row["monthly_cap"] if cap_row else 30000.0

    remaining_days = max(days_in_month - days_elapsed, 0)
    remaining_cap = max(monthly_cap - variable_spent, 0.0)
    safe_daily = round(remaining_cap / remaining_days, 2) if remaining_days else 0.0

    return {
        "month": ym,
        "variable_spent": round(variable_spent, 2),
        "fixed_spent": round(fixed_spent, 2),
        "investment_spent": round(investment_spent, 2),
        "total_cash_out": round(variable_spent + fixed_spent + investment_spent, 2),
        "monthly_cap": monthly_cap,
        "projected_variable": projected_variable,
        "days_elapsed": days_elapsed,
        "days_in_month": days_in_month,
        "safe_daily_spend": safe_daily,
        "pct_of_cap": round((variable_spent / monthly_cap) * 100, 1) if monthly_cap else 0.0,
    }


@app.get("/health")
def health():
    return {"status": "ok"}


@app.get("/summary")
def summary(month: Optional[str] = None):
    ym = month or datetime.now().strftime("%Y-%m")
    conn = get_conn()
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
    conn.close()

    return {
        "forecast": forecast,
        "monthly_series": monthly_series,
        "dow_series": dow_series,
        "top_descriptions": top_descriptions,
        "review_count": review_count,
    }


@app.get("/transactions")
def list_transactions(
    month: Optional[str] = None,
    needs_review: Optional[int] = None,
    limit: int = 100,
):
    conn = get_conn()
    clauses = []
    params = []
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
    conn.close()
    return [dict(r) for r in rows]


@app.post("/transactions")
async def create_transaction(tx: TxCreate):
    if tx.amount <= 0:
        raise HTTPException(status_code=400, detail="Amount must be positive")
    tx_date = tx.date or date.today().isoformat()
    ym = tx_date[:7]
    cat = tx.category.strip() or "Uncategorised"
    exp_type = classify_expense(cat)
    tx_hash = hashlib.sha256(
        f"{tx.source}|{tx_date}|{tx.description.strip().lower()}|{tx.amount:.2f}|{datetime.utcnow().timestamp()}".encode()
    ).hexdigest()[:16]

    conn = get_conn()
    cur = conn.execute(
        """
        INSERT INTO transactions (tx_hash, date, month_tab, description, category, expense_type, amount, source)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (tx_hash, tx_date, ym, tx.description.strip(), cat, exp_type, tx.amount, tx.source),
    )
    tx_id = cur.lastrowid
    conn.commit()
    forecast = compute_forecast(conn, ym)

    budget_row = conn.execute(
        "SELECT monthly_cap, alert_80_sent_month, alert_forecast_sent_month FROM budgets WHERE category = 'TOTAL_VARIABLE'"
    ).fetchone()

    if budget_row and exp_type == "variable":
        cap = budget_row["monthly_cap"]
        ratio = forecast["variable_spent"] / cap if cap else 0
        if ratio >= 0.8 and budget_row["alert_80_sent_month"] != ym:
            await send_telegram(
                f"Money Pulse: Variable spend hit {round(ratio*100)}% of ₹{cap:,.0f} cap in {ym} (₹{forecast['variable_spent']:,.0f} spent, ₹{forecast['safe_daily_spend']:,.0f}/day safe left)."
            )
            conn.execute(
                "UPDATE budgets SET alert_80_sent_month = ? WHERE category = 'TOTAL_VARIABLE'",
                (ym,),
            )
            conn.commit()
        elif forecast["projected_variable"] > cap and budget_row["alert_forecast_sent_month"] != ym:
            await send_telegram(
                f"Money Pulse Forecast Alert: At current pace, {ym} variable spend is projected at ₹{forecast['projected_variable']:,.0f} vs ₹{cap:,.0f} cap."
            )
            conn.execute(
                "UPDATE budgets SET alert_forecast_sent_month = ? WHERE category = 'TOTAL_VARIABLE'",
                (ym,),
            )
            conn.commit()

    conn.close()
    return {"status": "saved", "id": tx_id, "forecast": forecast}


@app.post("/telegram/webhook")
async def telegram_webhook(payload: dict):
    msg = (payload.get("message") or {}).get("text", "").strip()
    if not msg:
        return {"ok": True}
    parts = msg.split(maxsplit=2)
    if len(parts) < 3:
        await send_telegram("Format: <amount> <Category> <description>  (e.g. 85 Food chai)")
        return {"ok": True}
    try:
        amt = float(parts[0])
    except ValueError:
        await send_telegram("First word should be the amount, e.g. 85 Food chai")
        return {"ok": True}

    res = await create_transaction(
        TxCreate(amount=amt, category=parts[1], description=parts[2], source="telegram")
    )
    f = res["forecast"]
    await send_telegram(
        f"Logged ₹{amt:,.0f} ({parts[1]}). {f['month']} variable: ₹{f['variable_spent']:,.0f} | Projected: ₹{f['projected_variable']:,.0f}"
    )
    return {"ok": True}