import calendar
import os
import re
import statistics
from collections import defaultdict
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
    create_inflow_in_sheet,
    create_savings_in_sheet,
    create_transaction_in_sheet,
    delete_inflow_from_sheet,
    delete_savings_from_sheet,
    delete_transaction_from_sheet,
    get_account_balance_from_sheet,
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

DOW_LABELS = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]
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
    type: str = "Refund"
    amount: float
    note: str = ""
    origin_date: str = ""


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


def _parse_iso_date(raw: Optional[str]) -> Optional[date]:
    s = (raw or "").strip()
    if not s:
        return None
    s = s.split(" ")[0]
    for fmt in ("%Y-%m-%d", "%d/%m/%Y", "%d-%m-%Y"):
        try:
            return datetime.strptime(s, fmt).date()
        except ValueError:
            continue
    return None


def _prev_ym(ym: str) -> str:
    year, month = map(int, ym.split("-"))
    if month == 1:
        return f"{year - 1}-12"
    return f"{year}-{month - 1:02d}"


def _iter_ym_range(start_ym: str, end_ym: str) -> list[str]:
    sy, sm = map(int, start_ym.split("-"))
    ey, em = map(int, end_ym.split("-"))
    if (sy, sm) > (ey, em):
        return []
    out: list[str] = []
    y, m = sy, sm
    while (y, m) <= (ey, em):
        out.append(f"{y:04d}-{m:02d}")
        if m == 12:
            y += 1
            m = 1
        else:
            m += 1
    return out


def _best_zero_spend_streak(ym: str, spend_dates: set[date]) -> int:
    year, month = map(int, ym.split("-"))
    days_in_month = calendar.monthrange(year, month)[1]
    start = date(year, month, 1)
    end = date(year, month, days_in_month)
    today = date.today()
    if (year, month) == (today.year, today.month):
        end = min(end, today)
    elif (year, month) > (today.year, today.month):
        return 0

    best = 0
    streak = 0
    cur = start
    while cur <= end:
        if cur in spend_dates:
            streak = 0
        else:
            streak += 1
            if streak > best:
                best = streak
        cur += timedelta(days=1)
    return best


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
    year_prefix = ym[:4]
    forecast = compute_forecast_from_sheets(ym)
    account_balance = get_account_balance_from_sheet(ym)
    all_txs = list_transactions_from_sheet(limit=5000, years=[year_prefix])

    by_month: dict[str, dict[str, float]] = {}
    dow_totals = [0.0] * 7
    dow_counts = [0] * 7
    desc_totals: dict[str, float] = defaultdict(float)

    for t in all_txs:
        m = (t.get("date") or "")[:7]
        if not YM_RE.match(m):
            continue
        bucket = by_month.setdefault(
            m,
            {"month": m, "variable_spend": 0.0, "fixed_spend": 0.0, "investment_spend": 0.0},
        )
        amt = float(t.get("amount") or 0.0)
        exp_type = t.get("expense_type")
        if exp_type == "variable":
            bucket["variable_spend"] += amt
        elif exp_type == "fixed":
            bucket["fixed_spend"] += amt
        else:
            bucket["investment_spend"] += amt

        if m == ym:
            parsed = _parse_iso_date(t.get("date"))
            if parsed is not None and exp_type == "variable":
                wd = parsed.weekday()
                dow_totals[wd] += amt
                dow_counts[wd] += 1
            label = str(t.get("description") or t.get("category") or "Item").strip()
            desc_totals[label] += amt

    current_ym = datetime.now().strftime("%Y-%m")
    start_ym = f"{year_prefix}-01"
    max_present = max(by_month.keys(), default=ym)
    end_ym = max(ym, current_ym if current_ym.startswith(year_prefix) else max_present)
    if max_present.startswith(year_prefix):
        end_ym = max(end_ym, max_present)

    monthly_series = []
    for m_key in _iter_ym_range(start_ym, end_ym):
        v = by_month.get(
            m_key,
            {"month": m_key, "variable_spend": 0.0, "fixed_spend": 0.0, "investment_spend": 0.0},
        )
        monthly_series.append({
            "month": m_key,
            "variable_spend": round(v["variable_spend"], 2),
            "fixed_spend": round(v["fixed_spend"], 2),
            "investment_spend": round(v["investment_spend"], 2),
        })

    dow_series = [
        {
            "dow": DOW_LABELS[i],
            "total": round(dow_totals[i], 2),
            "avg": round(dow_totals[i] / dow_counts[i], 2) if dow_counts[i] else 0.0,
            "count": dow_counts[i],
        }
        for i in range(7)
    ]

    top_descriptions = [
        {"description": k, "amount": round(v, 2)}
        for k, v in sorted(desc_totals.items(), key=lambda item: item[1], reverse=True)[:10]
    ]

    return {
        "forecast": forecast,
        "account_balance": account_balance,
        "total_account_balance": account_balance["total_account_balance"],
        "savings_balance": account_balance["savings_balance"],
        "month_left": account_balance["month_left"],
        "monthly_series": monthly_series,
        "dow_series": dow_series,
        "top_descriptions": top_descriptions,
        "review_count": 0,
    }


@app.get("/analytics/overview")
def analytics_overview(month: Optional[str] = None):
    ym = month or datetime.now().strftime("%Y-%m")
    if not YM_RE.match(ym):
        raise HTTPException(status_code=400, detail="Invalid month; expected YYYY-MM")

    forecast = compute_forecast_from_sheets(ym)
    account_balance = get_account_balance_from_sheet(ym)
    txs = list_transactions_from_sheet(month=ym)
    prev_ym = _prev_ym(ym)
    try:
        prev_txs = list_transactions_from_sheet(month=prev_ym)
    except Exception:
        prev_txs = []

    var_txs = sorted(
        [t for t in txs if t["expense_type"] == "variable"],
        key=lambda x: x["amount"],
        reverse=True,
    )
    var_amounts = [float(t["amount"]) for t in var_txs if float(t["amount"]) > 0]
    median_ticket = round(float(statistics.median(var_amounts)), 2) if var_amounts else 0.0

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

    curr_cats: dict[str, float] = defaultdict(float)
    prev_cats: dict[str, float] = defaultdict(float)
    cat_counts: dict[str, int] = defaultdict(int)
    spend_dates: set[date] = set()

    for t in txs:
        cat = str(t.get("category") or "Uncategorised").strip()
        amt = float(t.get("amount") or 0.0)
        curr_cats[cat] += amt
        cat_counts[cat] += 1

        parsed = _parse_iso_date(t.get("date"))
        if parsed is not None:
            spend_dates.add(parsed)

    for t in prev_txs:
        cat = str(t.get("category") or "Uncategorised").strip()
        prev_cats[cat] += float(t.get("amount") or 0.0)

    category_deltas = []
    for cat in sorted(set(curr_cats) | set(prev_cats)):
        cur_val = round(curr_cats[cat], 2)
        prev_val = round(prev_cats[cat], 2)
        delta = round(cur_val - prev_val, 2)
        pct_change = round((delta / prev_val) * 100, 1) if prev_val > 0 else None
        category_deltas.append({
            "category": cat,
            "current": cur_val,
            "previous": prev_val,
            "delta": delta,
            "pct_change": pct_change,
        })
    category_deltas.sort(key=lambda item: abs(item["delta"]), reverse=True)

    cat_amounts_map: dict[str, list[float]] = defaultdict(list)
    for t in var_txs:
        amt = float(t.get("amount") or 0.0)
        if amt > 0:
            cat_amounts_map[str(t.get("category") or "Uncategorised").strip()].append(amt)

    cat_medians = {
        cat: float(statistics.median(vals))
        for cat, vals in cat_amounts_map.items()
        if len(vals) >= 3
    }

    anomalies = []
    for t in var_txs:
        cat = str(t.get("category") or "Uncategorised").strip()
        med = cat_medians.get(cat)
        amt = float(t.get("amount") or 0.0)
        if med and med > 0 and amt >= med * 2.0:
            anomalies.append({
                "id": t["id"],
                "description": t["description"],
                "category": cat,
                "date": t["date"],
                "amount": round(amt, 2),
                "category_median": round(med, 2),
                "median": round(med, 2),
                "ratio_to_median": round(amt / med, 2),
            })

    total_all = sum(curr_cats.values()) or 1.0
    category_breakdown = [
        {
            "category": cat,
            "amount": round(amt, 2),
            "count": cat_counts[cat],
            "share_pct": round((amt / total_all) * 100, 1),
        }
        for cat, amt in sorted(curr_cats.items(), key=lambda item: item[1], reverse=True)
    ]

    month_elapsed_pct = round((forecast["days_elapsed"] / forecast["days_in_month"]) * 100, 1)
    spending_pace = {
        "month_elapsed_pct": month_elapsed_pct,
        "cap_used_pct": forecast["pct_of_cap"],
        "pace_delta_pct": round(forecast["pct_of_cap"] - month_elapsed_pct, 1),
        "status": (
            "ahead"
            if forecast["pct_of_cap"] > month_elapsed_pct + 5
            else ("behind" if forecast["pct_of_cap"] < month_elapsed_pct - 5 else "on_track")
        ),
    }

    return {
        "month": ym,
        "previous_month": prev_ym,
        "forecast": forecast,
        "account_balance": account_balance,
        "total_account_balance": account_balance["total_account_balance"],
        "savings_balance": account_balance["savings_balance"],
        "month_left": account_balance["month_left"],
        "median_variable_ticket": median_ticket,
        "zero_spend_streak_best_days": _best_zero_spend_streak(ym, spend_dates),
        "anomalies": anomalies,
        "sources": [{"source": "sheets", "count": len(txs)}],
        "category_deltas": category_deltas,
        "pareto_top": pareto,
        "top_variable_spends": pareto,
        "category_breakdown": category_breakdown,
        "spending_pace": spending_pace,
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
        account_balance = get_account_balance_from_sheet(ym)
        return {
            "status": "saved",
            "id": created["id"],
            "forecast": forecast,
            "account_balance": account_balance,
            "alerts_sent": [],
        }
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


@app.post("/budget/inflows")
def create_inflow(payload: InflowCreate):
    if payload.amount <= 0:
        raise HTTPException(status_code=400, detail="Amount must be positive")
    if not YM_RE.match(payload.month):
        raise HTTPException(status_code=400, detail="Invalid month format; expected YYYY-MM")
    try:
        return create_inflow_in_sheet(
            month=payload.month,
            inflow_type=payload.type,
            amount=payload.amount,
            note=payload.note,
            origin_date=payload.origin_date,
        )
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"Inflow write error: {exc}") from exc


@app.delete("/budget/inflows/{inflow_id}")
def delete_inflow(inflow_id: str):
    try:
        ok = delete_inflow_from_sheet(inflow_id)
        if not ok:
            raise HTTPException(status_code=404, detail="Inflow not found")
        return {"status": "deleted", "id": inflow_id}
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"Inflow delete error: {exc}") from exc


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