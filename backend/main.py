import calendar
import hashlib
import os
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
    "mon": 0,
    "monday": 0,
    "tue": 1,
    "tuesday": 1,
    "wed": 2,
    "wednesday": 2,
    "thu": 3,
    "thursday": 3,
    "fri": 4,
    "friday": 4,
    "sat": 5,
    "saturday": 5,
    "sun": 6,
    "sunday": 6,
}


def get_telegram_config() -> tuple[str, str]:
    return (
        os.getenv("TELEGRAM_BOT_TOKEN", "").strip(),
        os.getenv("TELEGRAM_CHAT_ID", "").strip(),
    )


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


async def send_telegram(text: str, chat_id: Optional[str] = None) -> bool:
    token, default_chat_id = get_telegram_config()
    target_chat = (chat_id or default_chat_id).strip()
    if not token or not target_chat:
        return False
    url = f"https://api.telegram.org/bot{token}/sendMessage"
    async with httpx.AsyncClient(timeout=15) as client:
        resp = await client.post(url, json={"chat_id": target_chat, "text": text})
        return resp.status_code == 200


def ensure_tier_alerts_table(conn) -> None:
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
    conn.commit()


def compute_tiered_caps(rent_spent: float, variable_spent: float):
    combined = rent_spent + variable_spent
    cap_30k = max(TIER_30K - rent_spent, 0.0)
    cap_32k = max(TIER_32K - rent_spent, 0.0)
    cap_33_5k = max(TIER_33_5K - rent_spent, 0.0)

    if combined >= TIER_33_5K:
        tier_name = "33.5k_reached"
        active_combined_target = TIER_33_5K
        active_var_cap = cap_33_5k
    elif combined >= TIER_32K:
        tier_name = "32k_reached"
        active_combined_target = TIER_33_5K
        active_var_cap = cap_33_5k
    elif combined >= TIER_30K:
        tier_name = "30k_reached"
        active_combined_target = TIER_32K
        active_var_cap = cap_32k
    else:
        tier_name = "under_30k"
        active_combined_target = TIER_30K
        active_var_cap = cap_30k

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
    rent_spent = sum(
        r["total"] for r in rows if (r["category"] or "").strip().lower() == "rent"
    )

    daily_rate = variable_spent / days_elapsed
    projected_variable = round(daily_rate * days_in_month, 2)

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
    ensure_tier_alerts_table(conn)
    combined = forecast["combined_rent_variable"]
    sent_tiers: list[str] = []

    thresholds = [
        (
            "30k",
            TIER_30K,
            f"You're out of ₹30k (Rent + Variable: ₹{combined:,.0f}). Be careful with spends — variable cap is now ₹{forecast['var_cap_32k']:,.0f} (Rent - ₹32k).",
        ),
        (
            "32k",
            TIER_32K,
            f"₹32k combined limit is gone too (Rent + Variable: ₹{combined:,.0f}). Variable cap is now ₹{forecast['var_cap_33_5k']:,.0f} (Rent - ₹33.5k).",
        ),
        (
            "33.5k",
            TIER_33_5K,
            f"Hard ceiling hit: ₹33.5k combined limit crossed (Rent + Variable: ₹{combined:,.0f}). No extra buffer left.",
        ),
    ]

    for tier_key, cutoff, message in thresholds:
        if combined < cutoff:
            continue
        already = conn.execute(
            "SELECT 1 FROM telegram_tier_alerts WHERE month_key = ? AND tier = ?",
            (ym, tier_key),
        ).fetchone()
        if already:
            continue
        ok = await send_telegram(message, chat_id=chat_id)
        if ok:
            conn.execute(
                "INSERT INTO telegram_tier_alerts (month_key, tier, sent_at) VALUES (?, ?, ?)",
                (ym, tier_key, datetime.utcnow().isoformat()),
            )
            conn.commit()
            sent_tiers.append(tier_key)

    return sent_tiers


def build_daily_breakdown_message(conn, ym: Optional[str] = None) -> tuple[str, str]:
    ym = ym or datetime.now().strftime("%Y-%m")
    today_str = date.today().isoformat()
    forecast = compute_forecast(conn, ym)

    today_rows = conn.execute(
        """
        SELECT description, category, amount
        FROM transactions
        WHERE date = ?
        ORDER BY id DESC
        """,
        (today_str,),
    ).fetchall()
    today_total = sum(float(r["amount"]) for r in today_rows)

    cat_rows = conn.execute(
        """
        SELECT COALESCE(NULLIF(TRIM(category), ''), 'Uncategorised') AS category,
               ROUND(SUM(amount), 2) AS total,
               COUNT(*) AS tx_count
        FROM transactions
        WHERE substr(date, 1, 7) = ? AND expense_type = 'variable'
        GROUP BY LOWER(TRIM(category))
        ORDER BY total DESC
        """,
        (ym,),
    ).fetchall()

    lines = [
        f"Money Pulse Summary ({ym})",
        f"Today ({today_str}): ₹{today_total:,.0f}",
        f"Variable: ₹{forecast['variable_spent']:,.0f} / ₹{forecast['active_var_cap']:,.0f} ({forecast['pct_of_cap']}%)",
        f"Rent + Variable: ₹{forecast['combined_rent_variable']:,.0f} (Next target: ₹{forecast['active_combined_target']:,.0f})",
        f"Safe daily left: ₹{forecast['safe_daily_spend']:,.0f}/day | Projected var: ₹{forecast['projected_variable']:,.0f}",
    ]

    if today_rows:
        lines.append("")
        lines.append("Spent today:")
        for r in today_rows[:10]:
            lines.append(f"• {r['description']} ({r['category']}): ₹{float(r['amount']):,.0f}")

    if cat_rows:
        lines.append("")
        lines.append("Where it went this month (variable):")
        for r in cat_rows:
            lines.append(f"• {r['category']}: ₹{float(r['total']):,.0f} ({r['tx_count']})")

    return "\n".join(lines), forecast["tier_name"]


def _resolve_week_date(day_token: str, ref_date: Optional[date] = None) -> date:
    ref = ref_date or date.today()
    monday = ref - timedelta(days=ref.weekday())
    offset = WEEKDAY_OFFSETS[day_token.strip().lower()]
    return monday + timedelta(days=offset)


def build_date_summary_message(conn, target_date: str) -> str:
    rows = conn.execute(
        """
        SELECT description, category, expense_type, amount
        FROM transactions
        WHERE date = ?
        ORDER BY id DESC
        """,
        (target_date,),
    ).fetchall()

    total = sum(float(r["amount"]) for r in rows)
    var_total = sum(float(r["amount"]) for r in rows if r["expense_type"] == "variable")

    lines = [
        f"Money Pulse ({target_date})",
        f"Total: ₹{total:,.0f} (Variable: ₹{var_total:,.0f})",
    ]

    if not rows:
        lines.append("No transactions logged on this date.")
        return "\n".join(lines)

    by_cat: dict[str, float] = {}
    for r in rows:
        cat = (r["category"] or "Uncategorised").strip()
        by_cat[cat] = by_cat.get(cat, 0.0) + float(r["amount"])

    lines.append("")
    lines.append("By category:")
    for cat, amt in sorted(by_cat.items(), key=lambda x: x[1], reverse=True):
        lines.append(f"• {cat}: ₹{amt:,.0f}")

    lines.append("")
    lines.append("Entries:")
    for r in rows[:15]:
        lines.append(f"• {r['description']} ({r['category']}): ₹{float(r['amount']):,.0f}")

    return "\n".join(lines)


def build_range_summary_message(conn, start_date: str, end_date: str) -> str:
    rows = conn.execute(
        """
        SELECT date, description, category, expense_type, amount
        FROM transactions
        WHERE date BETWEEN ? AND ?
        ORDER BY date DESC, id DESC
        """,
        (start_date, end_date),
    ).fetchall()

    total = sum(float(r["amount"]) for r in rows)
    var_total = sum(float(r["amount"]) for r in rows if r["expense_type"] == "variable")

    lines = [
        f"Money Pulse ({start_date} to {end_date})",
        f"Total: ₹{total:,.0f} (Variable: ₹{var_total:,.0f}) | {len(rows)} entries",
    ]

    if not rows:
        lines.append("No transactions logged in this range.")
        return "\n".join(lines)

    by_cat: dict[str, float] = {}
    for r in rows:
        cat = (r["category"] or "Uncategorised").strip()
        by_cat[cat] = by_cat.get(cat, 0.0) + float(r["amount"])

    lines.append("")
    lines.append("Where it went:")
    for cat, amt in sorted(by_cat.items(), key=lambda x: x[1], reverse=True):
        lines.append(f"• {cat}: ₹{amt:,.0f}")

    return "\n".join(lines)


@app.get("/health")
def health():
    return {"status": "ok"}


@app.get("/analytics/overview")
def analytics_overview(month: Optional[str] = None):
    ym = month or datetime.now().strftime("%Y-%m")
    conn = get_conn()
    try:
        return build_analytics_overview(conn, ym, compute_forecast)
    finally:
        conn.close()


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
    conn.execute(
        """
        INSERT INTO transactions (tx_hash, date, month_tab, description, category, expense_type, amount, source)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (tx_hash, tx_date, ym, tx.description.strip(), cat, exp_type, tx.amount, tx.source),
    )
    conn.commit()
    forecast = compute_forecast(conn, ym)
    sent_tiers = await send_new_tier_alerts(conn, ym, forecast)
    conn.close()
    return {"status": "saved", "forecast": forecast, "alerts_sent": sent_tiers}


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
            text, _ = build_daily_breakdown_message(conn)
        finally:
            conn.close()
        await send_telegram(text, chat_id=chat_id)
        return {"ok": True}

    date_str = None
    if len(lowered) == 10 and lowered[4] == "-" and lowered[7] == "-":
        date_str = lowered
    elif lowered.startswith("/date "):
        date_str = lowered.split(maxsplit=1)[1].strip()

    if date_str:
        try:
            parsed_date = date.fromisoformat(date_str).isoformat()
        except ValueError:
            await send_telegram("Use YYYY-MM-DD, e.g. /date 2026-12-21", chat_id=chat_id)
            return {"ok": True}
        conn = get_conn()
        try:
            text = build_date_summary_message(conn, parsed_date)
        finally:
            conn.close()
        await send_telegram(text, chat_id=chat_id)
        return {"ok": True}

    day_key = lowered.removeprefix("/day ").strip()
    if day_key in WEEKDAY_OFFSETS:
        target = _resolve_week_date(day_key).isoformat()
        conn = get_conn()
        try:
            text = build_date_summary_message(conn, target)
        finally:
            conn.close()
        await send_telegram(text, chat_id=chat_id)
        return {"ok": True}

    if lowered in ("/week", "week"):
        today = date.today()
        monday = (today - timedelta(days=today.weekday())).isoformat()
        conn = get_conn()
        try:
            text = build_range_summary_message(conn, monday, today.isoformat())
        finally:
            conn.close()
        await send_telegram(text, chat_id=chat_id)
        return {"ok": True}

    if lowered.startswith("/range "):
        parts = lowered.split()
        if len(parts) != 3:
            await send_telegram("Use /range YYYY-MM-DD YYYY-MM-DD", chat_id=chat_id)
            return {"ok": True}
        try:
            start_d = date.fromisoformat(parts[1]).isoformat()
            end_d = date.fromisoformat(parts[2]).isoformat()
        except ValueError:
            await send_telegram("Invalid dates. Use YYYY-MM-DD YYYY-MM-DD", chat_id=chat_id)
            return {"ok": True}
        if start_d > end_d:
            start_d, end_d = end_d, start_d
        conn = get_conn()
        try:
            text = build_range_summary_message(conn, start_d, end_d)
        finally:
            conn.close()
        await send_telegram(text, chat_id=chat_id)
        return {"ok": True}

    parts = msg.split(maxsplit=2)
    if len(parts) < 3:
        await send_telegram(
            "Format: <amount> <Category> <description> (e.g. 85 Food chai) or send /summary, /week, /date YYYY-MM-DD, /range YYYY-MM-DD YYYY-MM-DD",
            chat_id=chat_id,
        )
        return {"ok": True}
    try:
        amt = float(parts[0].replace("₹", "").replace(",", ""))
    except ValueError:
        await send_telegram("First word should be the amount, e.g. 85 Food chai", chat_id=chat_id)
        return {"ok": True}

    res = await create_transaction(
        TxCreate(amount=amt, category=parts[1], description=parts[2], source="telegram")
    )
    f = res["forecast"]
    await send_telegram(
        f"Logged ₹{amt:,.0f} ({parts[1]}). Variable: ₹{f['variable_spent']:,.0f} / ₹{f['active_var_cap']:,.0f} | Safe daily: ₹{f['safe_daily_spend']:,.0f}",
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
        forecast = compute_forecast(conn, ym)
        text, tier_name = build_daily_breakdown_message(conn, ym)
        sent = await send_telegram(text)
        alerts_sent = await send_new_tier_alerts(conn, ym, forecast)
    finally:
        conn.close()

    return {"sent": sent, "tier_name": tier_name, "alerts_sent": alerts_sent}