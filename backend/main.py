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
```[cite: 13]

### `sheets_db.py` (name it `sheets_db.py`, not `sheets_bd.py`, so `main.py`'s import works)

```python
import json
import os
import re
import threading
import time
from datetime import date, datetime
from typing import Any, Callable, Optional, TypeVar

import gspread
from google.oauth2.service_account import Credentials

T = TypeVar("T")

SCOPES = [
    "https://www.googleapis.com/auth/spreadsheets",
    "https://www.googleapis.com/auth/drive.readonly",
]

MONTH_TABS = {
    "01": "Jan", "02": "Feb", "03": "Mar", "04": "Apr",
    "05": "May", "06": "Jun", "07": "Jul", "08": "Aug",
    "09": "Sep", "10": "Oct", "11": "Nov", "12": "Dec",
}

FIXED_CATS = {"rent", "health insurance"}
INVESTMENT_CATS = {"stocks"}

TIER_30K = 30000.0
TIER_32K = 32000.0
TIER_33_5K = 33500.0

_SHEET_ERRORS = {"#ref!", "#div/0!", "#value!", "#n/a", "#name?", "#num!", "#null!"}

CACHE_TTL_SECONDS = 90.0
_LOCK = threading.Lock()
_CACHE: dict[str, tuple[float, Any]] = {}
_CLIENT: Optional[gspread.Client] = None
_SPREADSHEETS: dict[str, gspread.Spreadsheet] = {}
_WORKSHEETS: dict[tuple[str, str], gspread.Worksheet] = {}
_YEAR_RE = re.compile(r"^\d{4}$")


def _with_retry(fn: Callable[[], T], attempts: int = 5) -> T:
    delay = 1.5
    for i in range(attempts):
        try:
            return fn()
        except gspread.exceptions.APIError as exc:
            msg = str(exc)
            is_quota = "429" in msg or "Quota exceeded" in msg or "RATE_LIMIT_EXCEEDED" in msg
            if is_quota and i < attempts - 1:
                time.sleep(delay)
                delay = min(delay * 2.0, 12.0)
                continue
            raise


def _get_client() -> gspread.Client:
    global _CLIENT
    if _CLIENT is not None:
        return _CLIENT
    raw_json = os.getenv("GOOGLE_CREDENTIALS_JSON", "").strip()
    if not raw_json:
        raise RuntimeError("GOOGLE_CREDENTIALS_JSON is not set")
    info = json.loads(raw_json)
    creds = Credentials.from_service_account_info(info, scopes=SCOPES)
    _CLIENT = gspread.authorize(creds)
    return _CLIENT


def _default_year() -> str:
    yr = os.getenv("DEFAULT_SHEET_YEAR", "2026").strip()
    return yr if _YEAR_RE.match(yr) else "2026"


def _sheet_ids_by_year() -> dict[str, str]:
    mapping: dict[str, str] = {}
    raw_map = os.getenv("GOOGLE_SHEET_IDS_JSON", "").strip()
    if raw_map:
        parsed = json.loads(raw_map)
        if isinstance(parsed, dict):
            for k, v in parsed.items():
                yr = str(k).strip()
                sid = str(v or "").strip()
                if _YEAR_RE.match(yr) and sid:
                    mapping[yr] = sid

    for k, v in os.environ.items():
        if k.startswith("GOOGLE_SHEET_ID_"):
            yr = k.removeprefix("GOOGLE_SHEET_ID_").strip()
            sid = (v or "").strip()
            if _YEAR_RE.match(yr) and sid:
                mapping[yr] = sid

    fallback_id = os.getenv("GOOGLE_SHEET_ID", "").strip()
    default_yr = _default_year()
    if fallback_id and default_yr not in mapping:
        mapping[default_yr] = fallback_id
    return mapping


def _resolve_sheet_id(year: str) -> str:
    yr = str(year).strip()
    mapping = _sheet_ids_by_year()
    if yr in mapping:
        return mapping[yr]
    fallback_id = os.getenv("GOOGLE_SHEET_ID", "").strip()
    if fallback_id:
        return fallback_id
    raise RuntimeError(f"No Google Sheet ID configured for year {yr}")


def _configured_years() -> list[str]:
    mapping = _sheet_ids_by_year()
    if mapping:
        return sorted(mapping.keys())
    return [_default_year()]


def _year_from_ym(ym: str) -> str:
    parts = (ym or "").split("-")
    if len(parts) != 2 or not _YEAR_RE.match(parts[0]) or parts[1] not in MONTH_TABS:
        raise ValueError(f"Invalid month: {ym}")
    return parts[0]


def _get_spreadsheet(year: str) -> gspread.Spreadsheet:
    yr = str(year).strip()
    with _LOCK:
        ss = _SPREADSHEETS.get(yr)
    if ss is not None:
        return ss
    sheet_id = _resolve_sheet_id(yr)
    ss = _with_retry(lambda: _get_client().open_by_key(sheet_id))
    with _LOCK:
        _SPREADSHEETS[yr] = ss
    return ss


def _get_worksheet(tab: str, year: Optional[str] = None) -> gspread.Worksheet:
    yr = year or _default_year()
    key = (yr, tab)
    with _LOCK:
        ws = _WORKSHEETS.get(key)
    if ws is not None:
        return ws
    ws = _with_retry(lambda: _get_spreadsheet(yr).worksheet(tab))
    with _LOCK:
        _WORKSHEETS[key] = ws
    return ws


def _cache_get(key: str) -> Optional[Any]:
    now = time.monotonic()
    with _LOCK:
        item = _CACHE.get(key)
        if not item:
            return None
        expires_at, value = item
        if now > expires_at:
            _CACHE.pop(key, None)
            return None
        return value


def _cache_set(key: str, value: Any, ttl: float = CACHE_TTL_SECONDS) -> None:
    with _LOCK:
        _CACHE[key] = (time.monotonic() + ttl, value)


def invalidate_cache(prefix: Optional[str] = None) -> None:
    with _LOCK:
        if not prefix:
            _CACHE.clear()
            return
        for k in [k for k in _CACHE if k.startswith(prefix)]:
            _CACHE.pop(k, None)


def classify_expense(category: str) -> str:
    c = (category or "").strip().lower()
    if c in FIXED_CATS:
        return "fixed"
    if c in INVESTMENT_CATS:
        return "investment"
    return "variable"


def _parse_num(val: Any, default: float = 0.0) -> float:
    if val is None or val == "":
        return default
    cleaned = str(val).replace("₹", "").replace(",", "").strip()
    if cleaned.lower() in _SHEET_ERRORS or cleaned.lower().startswith("err:"):
        return default
    try:
        return float(cleaned)
    except ValueError:
        return default


def _normalize_date(raw: Any, ym: str) -> str:
    s = str(raw or "").strip()
    if not s:
        return f"{ym}-01"
    s = s.split("T")[0].split(" ")[0]
    for fmt in (
        "%d/%m/%Y",
        "%d-%m-%Y",
        "%Y-%m-%d",
        "%d/%m/%y",
        "%Y/%m/%d",
        "%m/%d/%Y",
    ):
        try:
            return datetime.strptime(s, fmt).strftime("%Y-%m-%d")
        except ValueError:
            continue
    return f"{ym}-01"


def month_tab_name(ym: str) -> str:
    _year_from_ym(ym)
    return MONTH_TABS[ym.split("-")[1]]


def _grid_cell(grid: list[list[Any]], row_idx: int, col_idx: int) -> Any:
    if len(grid) > row_idx and len(grid[row_idx]) > col_idx:
        return grid[row_idx][col_idx]
    return None


def _ensure_month_headers_on_write(ws: gspread.Worksheet, base_cap: float = TIER_30K) -> None:
    grid = _with_retry(lambda: ws.get("A1:E5")) or []
    updates = []

    b1 = _grid_cell(grid, 0, 1)
    if not str(b1 or "").startswith("="):
        updates.append({"range": "A1:B1", "values": [["Total Spent", "=SUM(E6:E505)"]]})

    e2 = _grid_cell(grid, 1, 4)
    if str(e2 or "").strip() == "":
        updates.append({"range": "D2:E2", "values": [["Monthly Cap", base_cap]]})

    a3 = _grid_cell(grid, 2, 0)
    b3 = _grid_cell(grid, 2, 1)
    if str(a3 or "").strip() == "":
        updates.append({"range": "A3", "values": [["Left"]]})
    if not str(b3 or "").startswith("="):
        updates.append({"range": "B3", "values": [["=B4-B1"]]})

    a4 = _grid_cell(grid, 3, 0)
    if str(a4 or "").strip() == "":
        updates.append({"range": "A4", "values": [["Salary"]]})

    expected_headers = ["SI NO", "Description", "Category", "Date", "Amount"]
    row5 = grid[4] if len(grid) > 4 else []
    if row5[:5] != expected_headers:
        updates.append({"range": "A5:E5", "values": [expected_headers]})

    if updates:
        _with_retry(lambda: ws.batch_update(updates, value_input_option="USER_ENTERED"))


def _ensure_savings_headers_on_write(ws: gspread.Worksheet) -> None:
    grid = _with_retry(lambda: ws.get("A1:E3")) or []
    updates = []

    b1 = _grid_cell(grid, 0, 1)
    if not str(b1 or "").startswith("="):
        updates.append({
            "range": "A1:B1",
            "values": [["Savings Balance", '=SUMIF(C4:C,"in",E4:E)-SUMIF(C4:C,"out",E4:E)']],
        })

    expected = ["SI NO", "Description", "IN/OUT", "Date", "Amount"]
    row3 = grid[2] if len(grid) > 2 else []
    if row3[:5] != expected:
        updates.append({"range": "A3:E3", "values": [expected]})

    if updates:
        _with_retry(lambda: ws.batch_update(updates, value_input_option="USER_ENTERED"))


def _read_month_grid(ym: str) -> list[list[Any]]:
    yr = _year_from_ym(ym)
    cache_key = f"month_grid:{yr}:{ym}"
    cached = _cache_get(cache_key)
    if cached is not None:
        return cached
    tab = month_tab_name(ym)
    ws = _get_worksheet(tab, year=yr)
    grid = _with_retry(lambda: ws.get("A1:E505")) or []
    _cache_set(cache_key, grid)
    return grid


def compute_tiered_caps(rent_spent: float, variable_spent: float, base_cap: float = TIER_30K) -> dict[str, Any]:
    tier_1 = float(base_cap or TIER_30K)
    tier_2 = tier_1 + 2000.0
    tier_3 = tier_2 + 1500.0

    combined = rent_spent + variable_spent
    cap_1 = max(tier_1 - rent_spent, 0.0)
    cap_2 = max(tier_2 - rent_spent, 0.0)
    cap_3 = max(tier_3 - rent_spent, 0.0)

    if combined >= tier_3:
        tier_name, active_combined_target, active_var_cap = "tier_3_reached", tier_3, cap_3
    elif combined >= tier_2:
        tier_name, active_combined_target, active_var_cap = "tier_2_reached", tier_3, cap_3
    elif combined >= tier_1:
        tier_name, active_combined_target, active_var_cap = "tier_1_reached", tier_2, cap_2
    else:
        tier_name, active_combined_target, active_var_cap = "under_tier_1", tier_1, cap_1

    return {
        "rent_spent": round(rent_spent, 2),
        "combined_rent_variable": round(combined, 2),
        "tier_name": tier_name,
        "base_cap": round(tier_1, 2),
        "tier_2_cap": round(tier_2, 2),
        "tier_3_cap": round(tier_3, 2),
        "active_combined_target": active_combined_target,
        "var_cap_30k": round(cap_1, 2),
        "var_cap_32k": round(cap_2, 2),
        "var_cap_33_5k": round(cap_3, 2),
        "active_var_cap": round(active_var_cap, 2),
        "remaining_active_var": round(active_var_cap - variable_spent, 2),
    }


def _parse_month_rows_from_grid(ym: str, grid: list[list[Any]]) -> list[dict[str, Any]]:
    rows = grid[5:] if len(grid) > 5 else []
    out: list[dict[str, Any]] = []
    for idx, r in enumerate(rows, start=6):
        if not any(str(c).strip() for c in r):
            continue

        si_raw = str(r[0]).strip() if len(r) > 0 else ""
        desc = str(r[1]).strip() if len(r) > 1 else ""
        cat = str(r[2]).strip() if len(r) > 2 else ""
        dt_raw = str(r[3]).strip() if len(r) > 3 else ""
        amt_raw = str(r[4]).strip() if len(r) > 4 else ""

        if desc.lower() in {"description", "total", "subtotal", "si no"} or cat.lower() == "category":
            continue
        if not desc and not cat and not dt_raw and not amt_raw:
            continue

        amt = _parse_num(amt_raw, default=0.0)
        if amt == 0.0 and not desc and not cat:
            continue
        if amt_raw == "" and not dt_raw:
            continue

        dt = _normalize_date(dt_raw, ym)
        cat_clean = cat or "Uncategorised"

        out.append({
            "id": f"{ym}-{idx}",
            "row_number": idx,
            "si_no": si_raw or str(idx - 5),
            "description": desc or cat_clean,
            "category": cat_clean,
            "expense_type": classify_expense(cat_clean),
            "date": dt,
            "amount": amt,
            "source": "sheets",
            "needs_review": 0,
        })
    return out


def get_budget_from_sheet(ym: str) -> dict[str, Any]:
    yr = _year_from_ym(ym)
    cache_key = f"budget:{yr}:{ym}"
    cached = _cache_get(cache_key)
    if cached is not None:
        return cached

    grid = _read_month_grid(ym)
    salary = _parse_num(_grid_cell(grid, 3, 1), 0.0)       # B4
    base_cap = _parse_num(_grid_cell(grid, 1, 4), TIER_30K)  # E2
    total_spent = _parse_num(_grid_cell(grid, 0, 1), 0.0)  # B1
    txs = _parse_month_rows_from_grid(ym, grid)
    if total_spent == 0.0 and txs:
        total_spent = sum(t["amount"] for t in txs)

    left_raw = _grid_cell(grid, 2, 1)  # B3
    left = _parse_num(left_raw, salary - total_spent) if str(left_raw or "").strip() != "" else (salary - total_spent)

    rent_spent = sum(t["amount"] for t in txs if t["category"].strip().lower() == "rent")
    var_spent = sum(t["amount"] for t in txs if t["expense_type"] == "variable")
    tiered = compute_tiered_caps(rent_spent, var_spent, base_cap=base_cap)

    result = {
        "month": ym,
        "salary": round(salary, 2),
        "monthly_cap": round(base_cap, 2),
        "active_cap": tiered["active_var_cap"],
        "total_spent": round(total_spent, 2),
        "left": round(left, 2),
        "extras": [],
        "tiers": tiered,
    }
    _cache_set(cache_key, result)
    return result


def put_budget_to_sheet(ym: str, salary: float, monthly_cap: float = TIER_30K) -> dict[str, Any]:
    yr = _year_from_ym(ym)
    tab = month_tab_name(ym)
    ws = _get_worksheet(tab, year=yr)
    _ensure_month_headers_on_write(ws, base_cap=monthly_cap)

    _with_retry(
        lambda: ws.batch_update(
            [
                {"range": "B4", "values": [[float(salary)]]},
                {"range": "E2", "values": [[float(monthly_cap)]]},
                {"range": "B3", "values": [["=B4-B1"]]},
            ],
            value_input_option="USER_ENTERED",
        )
    )
    invalidate_cache(f"month_grid:{yr}:{ym}")
    invalidate_cache(f"budget:{yr}:{ym}")
    invalidate_cache(f"txs:{yr}:")
    invalidate_cache("summary")
    return {"status": "saved", "month": ym, "salary": float(salary), "monthly_cap": float(monthly_cap)}


def list_transactions_from_sheet(
    month: Optional[str] = None,
    limit: int = 500,
    years: Optional[list[str]] = None,
) -> list[dict[str, Any]]:
    if month:
        yr = _year_from_ym(month)
        cache_key = f"txs:{yr}:{month}:{limit}"
        cached = _cache_get(cache_key)
        if cached is not None:
            return cached
        grid = _read_month_grid(month)
        rows = _parse_month_rows_from_grid(month, grid)
        rows.sort(key=lambda r: (r.get("date") or "", r.get("row_number") or 0), reverse=True)
        out = rows[:limit]
        _cache_set(cache_key, out)
        return out

    target_years = years or [_default_year()]
    all_rows: list[dict[str, Any]] = []
    for yr in target_years:
        cache_key = f"txs:{yr}:all"
        cached = _cache_get(cache_key)
        if cached is not None:
            all_rows.extend(cached)
            continue
        yr_rows: list[dict[str, Any]] = []
        for m in MONTH_TABS:
            ym = f"{yr}-{m}"
            try:
                grid = _read_month_grid(ym)
                yr_rows.extend(_parse_month_rows_from_grid(ym, grid))
            except Exception:
                continue
        _cache_set(cache_key, yr_rows)
        all_rows.extend(yr_rows)

    all_rows.sort(key=lambda r: (r.get("date") or "", r.get("row_number") or 0), reverse=True)
    return all_rows[:limit]


def create_transaction_in_sheet(
    description: str,
    category: str,
    amount: float,
    tx_date: Optional[str] = None,
    source: str = "web_app",
) -> dict[str, Any]:
    dt = _normalize_date(tx_date, (tx_date or date.today().isoformat())[:7]) if tx_date else date.today().isoformat()
    ym = dt[:7]
    yr = _year_from_ym(ym)
    tab = month_tab_name(ym)
    ws = _get_worksheet(tab, year=yr)
    _ensure_month_headers_on_write(ws)

    existing = _with_retry(lambda: ws.get("A6:E505")) or []
    next_row = 6
    last_si = 0
    for offset, r in enumerate(existing):
        if any(str(c).strip() for c in r):
            next_row = 6 + offset + 1
            parsed_si = int(_parse_num(r[0] if r else 0, 0))
            if parsed_si > last_si:
                last_si = parsed_si

    si_no = last_si + 1
    cat = (category or "").strip() or "Uncategorised"
    desc = (description or "").strip() or cat
    _with_retry(
        lambda: ws.update(
            f"A{next_row}:E{next_row}",
            [[si_no, desc, cat, dt, float(amount)]],
            value_input_option="USER_ENTERED",
        )
    )

    invalidate_cache(f"month_grid:{yr}:{ym}")
    invalidate_cache(f"budget:{yr}:{ym}")
    invalidate_cache(f"txs:{yr}:")
    invalidate_cache("summary")
    return {
        "id": f"{ym}-{next_row}",
        "si_no": si_no,
        "description": desc,
        "category": cat,
        "expense_type": classify_expense(cat),
        "date": dt,
        "amount": float(amount),
        "source": source,
    }


def patch_transaction_in_sheet(
    tx_id: str,
    description: Optional[str] = None,
    category: Optional[str] = None,
    amount: Optional[float] = None,
    tx_date: Optional[str] = None,
) -> bool:
    ym, row_str = tx_id.rsplit("-", 1)
    row_num = int(row_str)
    yr = _year_from_ym(ym)
    tab = month_tab_name(ym)
    ws = _get_worksheet(tab, year=yr)
    current = _with_retry(lambda: ws.get(f"A{row_num}:E{row_num}"))
    if not current or not current[0]:
        return False
    row = current[0]
    si_no = row[0] if len(row) > 0 else row_num - 5
    desc = description.strip() if description is not None else (row[1] if len(row) > 1 else "")
    cat = category.strip() if category is not None else (row[2] if len(row) > 2 else "Uncategorised")
    dt_raw = tx_date if tx_date is not None else (row[3] if len(row) > 3 else "")
    dt = _normalize_date(dt_raw, ym)
    amt = float(amount) if amount is not None else _parse_num(row[4] if len(row) > 4 else 0.0)
    _with_retry(
        lambda: ws.update(
            f"A{row_num}:E{row_num}",
            [[si_no, desc, cat, dt, amt]],
            value_input_option="USER_ENTERED",
        )
    )
    invalidate_cache(f"month_grid:{yr}:{ym}")
    invalidate_cache(f"budget:{yr}:{ym}")
    invalidate_cache(f"txs:{yr}:")
    invalidate_cache("summary")
    return True


def delete_transaction_from_sheet(tx_id: str) -> bool:
    ym, row_str = tx_id.rsplit("-", 1)
    row_num = int(row_str)
    yr = _year_from_ym(ym)
    tab = month_tab_name(ym)
    ws = _get_worksheet(tab, year=yr)
    current = _with_retry(lambda: ws.get(f"A{row_num}:E{row_num}"))
    if not current or not current[0]:
        return False
    _with_retry(lambda: ws.delete_rows(row_num))
    invalidate_cache(f"month_grid:{yr}:{ym}")
    invalidate_cache(f"budget:{yr}:{ym}")
    invalidate_cache(f"txs:{yr}:")
    invalidate_cache("summary")
    return True


def _parse_savings_id(entry_id: str, fallback_year: str) -> tuple[str, int]:
    s = str(entry_id).strip()
    if "-" in s:
        yr_part, row_part = s.rsplit("-", 1)
        if _YEAR_RE.match(yr_part):
            return yr_part, int(row_part)
    return fallback_year, int(s)


def list_savings_from_sheet(
    year: Optional[str] = None,
    years: Optional[list[str]] = None,
) -> list[dict[str, Any]]:
    target_years = [year] if year else (years or [_default_year()])
    entries: list[dict[str, Any]] = []

    for yr in target_years:
        cache_key = f"savings:{yr}:all"
        cached = _cache_get(cache_key)
        if cached is not None:
            entries.extend(cached)
            continue
        try:
            ws = _get_worksheet("Savings", year=yr)
            rows = _with_retry(lambda: ws.get("A4:E505")) or []
        except Exception:
            continue
        yr_entries: list[dict[str, Any]] = []
        for idx, r in enumerate(rows, start=4):
            if not any(str(c).strip() for c in r):
                continue
            direction = str(r[2] if len(r) > 2 else "in").strip().lower()
            yr_entries.append({
                "id": f"{yr}-{idx}",
                "year": yr,
                "row_number": idx,
                "si_no": str(r[0] if len(r) > 0 else idx - 3).strip(),
                "note": str(r[1] if len(r) > 1 else "Deposit").strip(),
                "type": "out" if direction.startswith("out") else "in",
                "date": str(r[3] if len(r) > 3 else date.today().isoformat()).strip(),
                "amount": _parse_num(r[4] if len(r) > 4 else 0.0),
            })
        _cache_set(cache_key, yr_entries)
        entries.extend(yr_entries)

    entries.sort(key=lambda e: (e.get("date") or "", e.get("row_number") or 0), reverse=True)
    return entries


def create_savings_in_sheet(
    entry_type: str,
    amount: float,
    note: str,
    tx_date: Optional[str] = None,
    year: Optional[str] = None,
) -> dict[str, Any]:
    dt = _normalize_date(tx_date, (tx_date or date.today().isoformat())[:7]) if tx_date else date.today().isoformat()
    yr = year or (dt[:4] if _YEAR_RE.match(dt[:4]) else _default_year())
    ws = _get_worksheet("Savings", year=yr)
    _ensure_savings_headers_on_write(ws)

    existing = _with_retry(lambda: ws.get("A4:E505")) or []
    next_row = 4
    last_si = 0
    for offset, r in enumerate(existing):
        if any(str(c).strip() for c in r):
            next_row = 4 + offset + 1
            parsed_si = int(_parse_num(r[0] if r else 0, 0))
            if parsed_si > last_si:
                last_si = parsed_si

    si_no = last_si + 1
    direction = "out" if str(entry_type).lower() == "out" else "in"
    label = (note or "").strip() or ("Withdrawal" if direction == "out" else "Deposit")
    _with_retry(
        lambda: ws.update(
            f"A{next_row}:E{next_row}",
            [[si_no, label, direction, dt, float(amount)]],
            value_input_option="USER_ENTERED",
        )
    )
    invalidate_cache(f"savings:{yr}:")
    return {
        "id": f"{yr}-{next_row}",
        "year": yr,
        "si_no": si_no,
        "type": direction,
        "amount": float(amount),
        "note": label,
        "date": dt,
    }


def delete_savings_from_sheet(entry_id: str, year: Optional[str] = None) -> bool:
    fallback_yr = year or _default_year()
    yr, row_num = _parse_savings_id(entry_id, fallback_yr)
    ws = _get_worksheet("Savings", year=yr)
    current = _with_retry(lambda: ws.get(f"A{row_num}:E{row_num}"))
    if not current or not current[0]:
        return False
    _with_retry(lambda: ws.delete_rows(row_num))
    invalidate_cache(f"savings:{yr}:")
    return True