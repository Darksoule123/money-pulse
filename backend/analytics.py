from datetime import date, timedelta
from statistics import median
from typing import Any, Optional

from fastapi import APIRouter

router = APIRouter(prefix="/analytics", tags=["analytics"])


def _pct_delta(curr: float, prev: float) -> Optional[float]:
    if prev == 0:
        return None if curr == 0 else 100.0
    return round(((curr - prev) / prev) * 100.0, 1)


def build_analytics_overview(conn, ym: str, compute_forecast_fn) -> dict[str, Any]:
    forecast = compute_forecast_fn(conn, ym)
    year, month = map(int, ym.split("-"))
    prev_year, prev_month = (year - 1, 12) if month == 1 else (year, month - 1)
    prev_ym = f"{prev_year:04d}-{prev_month:02d}"

    # 1. Cumulative variable burn vs straight-line pace
    day_rows = conn.execute(
        """
        SELECT date, COALESCE(SUM(amount), 0) AS total
        FROM transactions
        WHERE substr(date, 1, 7) = ? AND expense_type = 'variable'
        GROUP BY date
        ORDER BY date
        """,
        (ym,),
    ).fetchall()
    by_date = {r["date"]: float(r["total"]) for r in day_rows}

    days_in_month = forecast["days_in_month"]
    active_cap = float(forecast["monthly_cap"] or 0.0)
    cumulative_curve = []
    running = 0.0
    streak = 0
    best_streak = 0
    today_str = date.today().isoformat()
    for d in range(1, days_in_month + 1):
        ds = f"{ym}-{d:02d}"
        amt = by_date.get(ds, 0.0)
        running += amt
        if amt == 0.0 and ds <= today_str:
            streak += 1
            best_streak = max(best_streak, streak)
        else:
            streak = 0
        cumulative_curve.append(
            {
                "date": ds,
                "day": d,
                "daily_variable": round(amt, 2),
                "cumulative_variable": round(running, 2),
                "ideal_pace": round((active_cap * d) / days_in_month, 2),
            }
        )

    # 2. Week-over-week day-of-week (Mon=0..Sun=6)
    today = date.today()
    this_monday = today - timedelta(days=today.weekday())
    prev_monday = this_monday - timedelta(days=7)
    wow_dow = []
    for i in range(7):
        d_curr = (this_monday + timedelta(days=i)).isoformat()
        d_prev = (prev_monday + timedelta(days=i)).isoformat()
        c_val = conn.execute(
            "SELECT COALESCE(SUM(amount), 0) AS s FROM transactions WHERE date = ? AND expense_type = 'variable'",
            (d_curr,),
        ).fetchone()["s"]
        p_val = conn.execute(
            "SELECT COALESCE(SUM(amount), 0) AS s FROM transactions WHERE date = ? AND expense_type = 'variable'",
            (d_prev,),
        ).fetchone()["s"]
        wow_dow.append(
            {
                "dow_index": i,
                "label": ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"][i],
                "current_week": round(float(c_val), 2),
                "prior_week": round(float(p_val), 2),
            }
        )

    # 3. Category month-over-month deltas
    curr_cats = {
        r["category"]: float(r["total"])
        for r in conn.execute(
            """
            SELECT COALESCE(NULLIF(TRIM(category), ''), 'Uncategorised') AS category,
                   SUM(amount) AS total
            FROM transactions
            WHERE substr(date, 1, 7) = ? AND expense_type = 'variable'
            GROUP BY 1
            """,
            (ym,),
        ).fetchall()
    }
    prev_cats = {
        r["category"]: float(r["total"])
        for r in conn.execute(
            """
            SELECT COALESCE(NULLIF(TRIM(category), ''), 'Uncategorised') AS category,
                   SUM(amount) AS total
            FROM transactions
            WHERE substr(date, 1, 7) = ? AND expense_type = 'variable'
            GROUP BY 1
            """,
            (prev_ym,),
        ).fetchall()
    }
    all_cats = sorted(set(curr_cats) | set(prev_cats))
    category_deltas = [
        {
            "category": c,
            "current": round(curr_cats.get(c, 0.0), 2),
            "previous": round(prev_cats.get(c, 0.0), 2),
            "delta": round(curr_cats.get(c, 0.0) - prev_cats.get(c, 0.0), 2),
            "pct_change": _pct_delta(curr_cats.get(c, 0.0), prev_cats.get(c, 0.0)),
        }
        for c in all_cats
    ]
    category_deltas.sort(key=lambda x: x["current"], reverse=True)

    # 4. Pareto (80/20) + median ticket + source split
    tx_rows = conn.execute(
        """
        SELECT id, date, description, category, amount, source
        FROM transactions
        WHERE substr(date, 1, 7) = ? AND expense_type = 'variable'
        ORDER BY amount DESC
        """,
        (ym,),
    ).fetchall()
    amounts = [float(r["amount"]) for r in tx_rows]
    var_total = sum(amounts) or 1.0
    pareto = []
    acc = 0.0
    for r in tx_rows[:15]:
        acc += float(r["amount"])
        pareto.append(
            {
                "description": r["description"],
                "category": r["category"],
                "amount": round(float(r["amount"]), 2),
                "cum_pct": round((acc / var_total) * 100.0, 1),
            }
        )

    sources = [
        dict(r)
        for r in conn.execute(
            """
            SELECT COALESCE(source, 'unknown') AS source,
                   COUNT(*) AS count,
                   ROUND(SUM(amount), 2) AS total
            FROM transactions
            WHERE substr(date, 1, 7) = ?
            GROUP BY 1
            ORDER BY total DESC
            """,
            (ym,),
        ).fetchall()
    ]

    # 5. Spike anomalies (at least 2x category median when >= 3 entries)
    by_cat_vals: dict[str, list[dict[str, Any]]] = {}
    for r in tx_rows:
        by_cat_vals.setdefault(r["category"] or "Uncategorised", []).append(dict(r))
    anomalies = []
    for cat, items in by_cat_vals.items():
        if len(items) < 3:
            continue
        med = median(x["amount"] for x in items)
        if med <= 0:
            continue
        for x in items:
            if x["amount"] >= 2.0 * med:
                anomalies.append(
                    {
                        "id": x["id"],
                        "date": x["date"],
                        "description": x["description"],
                        "category": cat,
                        "amount": x["amount"],
                        "median": round(med, 2),
                    }
                )

    # 6. Sankey nodes & links
    sankey_nodes = [{"id": "Month Outflow"}]
    sankey_links = []
    for bucket, key in (
        ("Fixed", "fixed_spent"),
        ("Variable", "variable_spent"),
        ("Stocks", "investment_spent"),
    ):
        val = float(forecast.get(key) or 0.0)
        if val > 0:
            sankey_nodes.append({"id": bucket})
            sankey_links.append({"source": "Month Outflow", "target": bucket, "value": round(val, 2)})
    for item in category_deltas[:6]:
        if item["current"] > 0:
            nid = f"Var: {item['category']}"
            sankey_nodes.append({"id": nid})
            sankey_links.append({"source": "Variable", "target": nid, "value": item["current"]})

    return {
        "month": ym,
        "forecast": forecast,
        "median_variable_ticket": round(median(amounts), 2) if amounts else 0.0,
        "zero_spend_streak_best_days": best_streak,
        "cumulative_curve": cumulative_curve,
        "wow_dow": wow_dow,
        "category_deltas": category_deltas,
        "pareto_top": pareto,
        "sources": sources,
        "anomalies": anomalies[:10],
        "sankey": {"nodes": sankey_nodes, "links": sankey_links},
    }