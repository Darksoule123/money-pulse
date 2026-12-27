import calendar
import os
import re
from datetime import date, datetime, timedelta
from typing import Optional

import httpx
from fastapi import FastAPI, Header, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel

from sheets_db import (
    TIER_30K,
    classify_expense,
    compute_tiered_caps,
    create_savings_in_sheet,
    create_transaction_in_sheet,
    delete_savings_from_sheet,
    delete_transaction_from_sheet,
    get_budget_from_sheet,
    list_savings_from_sheet,
    list_transactions_from_sheet,
    patch_transaction_in_sheet,
    put_budget_to_sheet,
)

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


class SavingsCreate(BaseModel):
    type: str  # "in" | "out"
    amount: float
    note: str = ""
    date: Optional[str] = None


async def send_telegram(text: str, chat_id: Optional[str] = None) -> bool:
    token, default_chat_id = get_telegram_config()
    target_chat = (chat_id or default_chat_id).strip()
    if not token or not target_chat:
        return False
    url = f"https://api.telegram.org/bot{token}/sendMessage"
    async with httpx.AsyncClient(timeout=15) as client:
        resp = await client.post(url, json={"chat_id": target_chat, "text": text})
        return resp.status_code == 200


def compute_forecast_from_sheets(ym: str) -> dict:
    year, month = map(int, ym.split("-"))
    days_in_month = calendar.monthrange(year, month)[1]
    today = date.today()
    if (today.year, today.month) == (year, month):
        days_elapsed = max(today.day, 1)
    elif (year, month) < (today.year, today.month):
        days_elapsed = days_in_month
    else:
        days_elapsed = 1

    budget = get_budget_from_sheet(ym)
    txs = list_transactions_from_sheet(month=ym)

    variable_spent = sum(t["amount"] for t in txs if t["expense_type"] == "variable")
    fixed_spent = sum(t["amount"] for t in txs if t["expense_type"] == "fixed")
    investment_spent = sum(t["amount"] for t in txs if t["expense_type"] == "investment")
    rent_spent = sum(t["amount"] for t in txs if t["category"].strip().lower() == "rent")

    projected_variable = round((variable_spent / days_elapsed) * days_in_month, 2)
    tiers = compute_tiered_caps(rent_spent, variable_spent, base_cap=budget["monthly_cap"])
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


@app.get("/health")
def health():
    return {"status": "ok"}


@app.get("/summary")
def summary(month: Optional[str] = None):
    ym = month or datetime.now().strftime("%Y-%m")
    if not YM_RE.match(ym):
        raise HTTPException(status_code=400, detail="Invalid month; expected YYYY-MM")
    forecast = compute_forecast_from_sheets(ym)
    all_txs = list_transactions_from_sheet(limit=1000)

    by_month: dict[str, dict[str, float]] = {}
    for t in all_txs:
        m = (t.get("date") or "")[:7]
        if not YM_RE.match(m):
            continue
        bucket = by_month.setdefault(m, {"month": m, "variable_spend": 0.0, "fixed_spend": 0.0, "investment_spend": 0.0})
        if t["expense_type"] == "variable":
            bucket["variable_spend"] += t["amount"]
        elif t["expense_type"] == "fixed":
            bucket["fixed_spend"] += t["amount"]
        else:
            bucket["investment_spend"] += t["amount"]

    monthly_series = [
        {
            "month": v["month"],
            "variable_spend": round(v["variable_spend"], 2),
            "fixed_spend": round(v["fixed_spend"], 2),
            "investment_spend": round(v["investment_spend"], 2),
        }
        for _, v in sorted(by_month.items())
    ]

    return {
        "forecast": forecast,
        "monthly_series": monthly_series,
        "dow_series": [],
        "top_descriptions": [],
        "review_count": 0,
    }


@app.get("/analytics/overview")
def analytics_overview(month: Optional[str] = None):
    ym = month or datetime.now().strftime("%Y-%m")
    forecast = compute_forecast_from_sheets(ym)
    txs = list_transactions_from_sheet(month=ym)
    var_txs = sorted(
        [t for t in txs if t["expense_type"] == "variable"],
        key=lambda x: x["amount"],
        reverse=True,
    )
    total_var = sum(t["amount"] for t in var_txs) or 1.0
    cum = 0.0
    pareto = []
    for t in var_txs[:10]:
        cum += t["amount"]
        pareto.append({
            "description": t["description"],
            "category": t["category"],
            "amount": t["amount"],
            "cum_pct": round((cum / total_var) * 100, 1),
        })
    median_ticket = var_txs[len(var_txs) // 2]["amount"] if var_txs else 0.0
    return {
        "month": ym,
        "forecast": forecast,
        "median_variable_ticket": median_ticket,
        "zero_spend_streak_best_days": 0,
        "anomalies": [],
        "sources": [{"source": "sheets", "count": len(txs)}],
        "category_deltas": [],
        "wow_dow": [],
        "pareto_top": pareto,
    }


@app.get("/transactions")
def list_transactions(month: Optional[str] = None, needs_review: Optional[int] = None, limit: int = 500):
    if needs_review == 1:
        return []
    try:
        return list_transactions_from_sheet(month=month, limit=limit)
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"Sheets read error: {exc}") from exc


@app.post("/transactions")
async def create_transaction(tx: TxCreate):
    if tx.amount <= 0:
        raise HTTPException(status_code=400, detail="Amount must be positive")
    tx_date = tx.date or date.today().isoformat()
    ym = tx_date[:7]
    if not YM_RE.match(ym):
        raise HTTPException(status_code=400, detail="Invalid date; expected YYYY-MM-DD")
    try:
        created = create_transaction_in_sheet(
            description=tx.description,
            category=tx.category,
            amount=tx.amount,
            tx_date=tx_date,
            source=tx.source,
        )
        forecast = compute_forecast_from_sheets(ym)
        return {"status": "saved", "id": created["id"], "forecast": forecast, "alerts_sent": []}
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"Sheets write error: {exc}") from exc


@app.patch("/transactions/{tx_id}")
def patch_transaction(tx_id: str, patch: TxPatch):
    try:
        ok = patch_transaction_in_sheet(
            tx_id=tx_id,
            description=patch.description,
            category=patch.category,
            amount=patch.amount,
            tx_date=patch.date,
        )
        if not ok:
            raise HTTPException(status_code=404, detail="Transaction not found")
        return {"status": "updated", "id": tx_id}
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"Sheets update error: {exc}") from exc


@app.delete("/transactions/{tx_id}")
def delete_transaction(tx_id: str):
    try:
        ok = delete_transaction_from_sheet(tx_id)
        if not ok:
            raise HTTPException(status_code=404, detail="Transaction not found")
        return {"status": "deleted", "id": tx_id}
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"Sheets delete error: {exc}") from exc


@app.get("/budget/{ym}")
def get_budget(ym: str):
    if not YM_RE.match(ym):
        raise HTTPException(status_code=400, detail="Invalid month format; expected YYYY-MM")
    try:
        return get_budget_from_sheet(ym)
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"Budget read error: {exc}") from exc


@app.put("/budget/{ym}")
def put_budget(ym: str, payload: BudgetPut):
    if not YM_RE.match(ym):
        raise HTTPException(status_code=400, detail="Invalid month format; expected YYYY-MM")
    try:
        return put_budget_to_sheet(ym, payload.salary, payload.monthly_cap)
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"Budget write error: {exc}") from exc


@app.get("/savings")
def get_savings():
    try:
        return {"entries": list_savings_from_sheet()}
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"Savings read error: {exc}") from exc


@app.post("/savings")
def create_savings(payload: SavingsCreate):
    if payload.amount <= 0:
        raise HTTPException(status_code=400, detail="Amount must be positive")
    try:
        return create_savings_in_sheet(payload.type, payload.amount, payload.note, payload.date)
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"Savings write error: {exc}") from exc


@app.delete("/savings/{entry_id}")
def delete_savings(entry_id: str):
    try:
        ok = delete_savings_from_sheet(entry_id)
        if not ok:
            raise HTTPException(status_code=404, detail="Savings entry not found")
        return {"status": "deleted", "id": entry_id}
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"Savings delete error: {exc}") from exc


@app.post("/telegram/webhook")
async def telegram_webhook(payload: dict):
    message = payload.get("message") or payload.get("edited_message") or {}
    chat_id = str((message.get("chat") or {}).get("id") or "").strip() or None
    msg = (message.get("text") or "").strip()
    if not msg:
        return {"ok": True}
    lowered = msg.lower()

    if lowered in ("/summary", "/today", "summary", "today"):
        f = compute_forecast_from_sheets(datetime.now().strftime("%Y-%m"))
        text = (
            f"Money Pulse ({f['month']})\n"
            f"Variable: ₹{f['variable_spent']:,.0f} / ₹{f['active_var_cap']:,.0f}\n"
            f"Rent + Variable: ₹{f['combined_rent_variable']:,.0f}\n"
            f"Safe daily left: ₹{f['safe_daily_spend']:,.0f}/day"
        )
        await send_telegram(text, chat_id=chat_id)
        return {"ok": True}

    day_key = lowered.removeprefix("/day ").strip()
    if day_key in WEEKDAY_OFFSETS:
        ref = date.today()
        monday = ref - timedelta(days=ref.weekday())
        target = (monday + timedelta(days=WEEKDAY_OFFSETS[day_key])).isoformat()
        rows = [t for t in list_transactions_from_sheet(month=target[:7]) if t["date"] == target]
        total = sum(t["amount"] for t in rows)
        await send_telegram(f"Money Pulse ({target}) — Total: ₹{total:,.0f} ({len(rows)} entries)", chat_id=chat_id)
        return {"ok": True}

    parts = msg.split(maxsplit=2)
    if len(parts) < 3:
        await send_telegram("Format: <amount> <Category> <description>", chat_id=chat_id)
        return {"ok": True}
    amt = float(parts[0].replace("₹", "").replace(",", ""))
    create_transaction_in_sheet(amount=amt, category=parts[1], description=parts[2], source="telegram")
    f = compute_forecast_from_sheets(datetime.now().strftime("%Y-%m"))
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
    ym = datetime.now().strftime("%Y-%m")
    f = compute_forecast_from_sheets(ym)
    text = f"Money Pulse ({ym}) — Variable: ₹{f['variable_spent']:,.0f} / ₹{f['active_var_cap']:,.0f}"
    sent = await send_telegram(text)
    return {"sent": sent, "tier_name": f["tier_name"]}