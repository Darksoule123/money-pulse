import os
import sqlite3
from datetime import datetime, timezone
import httpx

TARGET_TOTAL = 30000.0
SOFT_LIMIT = 32000.0
HARD_CEILING = 33500.0

GOLD_OR_NON_VARIABLE_CATEGORIES = (
    "rent",
    "health insurance",
    "stocks",
    "salary",
    "extras",
    "income",
)


def get_bot_token() -> str:
    return os.getenv("TELEGRAM_BOT_TOKEN", "").strip()


def get_chat_id() -> str:
    return os.getenv("TELEGRAM_CHAT_ID", "").strip()


def current_month_key() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m")


def current_date_key() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d")


def ensure_alert_state_table(conn: sqlite3.Connection) -> None:
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS telegram_alert_state (
            month_key TEXT NOT NULL,
            alert_level TEXT NOT NULL,
            sent_date TEXT NOT NULL,
            PRIMARY KEY (month_key, alert_level)
        )
        """
    )
    conn.commit()


def get_rent_for_month(conn: sqlite3.Connection, month: str) -> float:
    row = conn.execute(
        """
        SELECT COALESCE(SUM(amount), 0) AS total
        FROM transactions
        WHERE substr(created_at, 1, 7) = ?
          AND lower(trim(category)) = 'rent'
        """,
        (month,),
    ).fetchone()
    return float(row["total"] if row and row["total"] is not None else 0.0)


def get_today_variable_total(conn: sqlite3.Connection, day_key: str) -> float:
    row = conn.execute(
        """
        SELECT COALESCE(SUM(amount), 0) AS total
        FROM transactions
        WHERE substr(created_at, 1, 10) = ?
          AND lower(trim(category)) NOT IN ('rent', 'health insurance', 'stocks', 'salary', 'extras', 'income')
        """,
        (day_key,),
    ).fetchone()
    return float(row["total"] if row and row["total"] is not None else 0.0)


def build_summary_text(conn: sqlite3.Connection, month: str | None = None) -> tuple[str, bool, str, float]:
    month = month or current_month_key()
    today_key = current_date_key()
    rent = get_rent_for_month(conn, month)
    variable_cap = max(0.0, TARGET_TOTAL - rent)
    today_spent = get_today_variable_total(conn, today_key)

    rows = conn.execute(
        """
        SELECT
            COALESCE(NULLIF(trim(category), ''), 'Uncategorized') AS category,
            COALESCE(SUM(amount), 0) AS total,
            COUNT(*) AS tx_count
        FROM transactions
        WHERE substr(created_at, 1, 7) = ?
          AND lower(trim(category)) NOT IN ('rent', 'health insurance', 'stocks', 'salary', 'extras', 'income')
        GROUP BY category
        ORDER BY total DESC
        """,
        (month,),
    ).fetchall()

    variable_spent = sum(float(r["total"]) for r in rows)
    combined_total = rent + variable_spent
    remaining_variable = variable_cap - variable_spent

    lines = [
        f"Money Pulse Summary ({month})",
        f"Today variable: ₹{today_spent:,.0f}",
        f"Variable spent: ₹{variable_spent:,.0f} / ₹{variable_cap:,.0f}",
        f"Rent + Variable: ₹{combined_total:,.0f} (Target ₹{TARGET_TOTAL:,.0f})",
    ]

    if rows:
        lines.append("")
        lines.append("Where it went:")
        for r in rows:
            lines.append(f"• {r['category']}: ₹{float(r['total']):,.0f} ({r['tx_count']})")
    else:
        lines.append("No variable expenses logged yet this month.")

    alert_level = "none"
    should_alert = False

    if combined_total >= HARD_CEILING or (variable_cap > 0 and variable_spent >= variable_cap):
        alert_level = "hard"
        should_alert = True
        lines.append("")
        lines.append(
            f"ALERT: You've hit the limit. Combined ₹{combined_total:,.0f} vs ₹{HARD_CEILING:,.0f} ceiling; variable left: ₹{remaining_variable:,.0f}."
        )
    elif combined_total >= SOFT_LIMIT or (variable_cap > 0 and variable_spent >= 0.85 * variable_cap):
        alert_level = "soft"
        should_alert = True
        lines.append("")
        lines.append(
            f"Heads up: You're close to your limit. Variable left: ₹{remaining_variable:,.0f}."
        )

    return "\n".join(lines), should_alert, alert_level, remaining_variable


async def send_telegram_message(text: str, chat_id: str | None = None) -> bool:
    token = get_bot_token()
    target_chat_id = (chat_id or get_chat_id()).strip()
    if not token or not target_chat_id:
        return False

    url = f"https://api.telegram.org/bot{token}/sendMessage"
    async with httpx.AsyncClient(timeout=15) as client:
        resp = await client.post(url, json={"chat_id": target_chat_id, "text": text})
        return resp.status_code == 200


async def maybe_send_threshold_alert(
    conn: sqlite3.Connection,
    alert_level: str,
    remaining_variable: float,
    chat_id: str | None = None,
) -> bool:
    if alert_level not in ("soft", "hard"):
        return False

    month = current_month_key()
    today = current_date_key()
    ensure_alert_state_table(conn)

    existing = conn.execute(
        """
        SELECT sent_date FROM telegram_alert_state
        WHERE month_key = ? AND alert_level = ?
        """,
        (month, alert_level),
    ).fetchone()

    if existing and existing["sent_date"] == today:
        return False

    if alert_level == "hard":
        msg = (
            f"ALERT: You're at/over your spending limit for {month}. "
            f"Variable remaining: ₹{remaining_variable:,.0f}."
        )
    else:
        msg = (
            f"Heads up: You're close to your spending limit for {month}. "
            f"Variable remaining: ₹{remaining_variable:,.0f}."
        )

    sent = await send_telegram_message(msg, chat_id=chat_id)
    if sent:
        conn.execute(
            """
            INSERT INTO telegram_alert_state (month_key, alert_level, sent_date)
            VALUES (?, ?, ?)
            ON CONFLICT(month_key, alert_level)
            DO UPDATE SET sent_date = excluded.sent_date
            """,
            (month, alert_level, today),
        )
        conn.commit()
    return sent