import os
from datetime import datetime, timezone
from fastapi import FastAPI, Header, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware

from db import get_conn
from telegram_summary import (
    build_summary_text,
    maybe_send_threshold_alert,
    send_telegram_message,
)

# Optional: import your existing router if you have one, e.g.:
# from routes_sync import router as sync_router

app = FastAPI(title="Money Pulse API")

allowed_origins_env = os.getenv("ALLOWED_ORIGINS", "*")
allowed_origins = (
    ["*"]
    if allowed_origins_env.strip() == "*"
    else [o.strip() for o in allowed_origins_env.split(",") if o.strip()]
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=allowed_origins,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# app.include_router(sync_router)

CRON_SECRET = os.getenv("CRON_SECRET", "").strip()


def _parse_expense_text(text: str) -> tuple[float, str, str] | None:
    """Parses messages like '85 Food chai' -> (85.0, 'Food', 'chai')."""
    parts = text.strip().split(maxsplit=2)
    if len(parts) < 2:
        return None
    try:
        amount = float(parts[0].replace("₹", "").replace(",", ""))
    except ValueError:
        return None
    category = parts[1].strip()
    note = parts[2].strip() if len(parts) > 2 else ""
    return amount, category, note


def _insert_transaction(amount: float, category: str, note: str) -> None:
    now_iso = datetime.now(timezone.utc).isoformat()
    conn = get_conn()
    try:
        conn.execute(
            """
            INSERT INTO transactions (amount, category, note, created_at)
            VALUES (?, ?, ?, ?)
            """,
            (amount, category, note, now_iso),
        )
        conn.commit()
    finally:
        conn.close()


@app.get("/health")
def health():
    return {"status": "ok"}


@app.post("/telegram/webhook")
async def telegram_webhook(request: Request):
    payload = await request.json()
    message = payload.get("message") or payload.get("edited_message") or {}
    text = (message.get("text") or "").strip()
    chat = message.get("chat") or {}
    chat_id = str(chat.get("id") or "").strip()

    if not text or not chat_id:
        return {"ok": True}

    configured_chat_id = os.getenv("TELEGRAM_CHAT_ID", "").strip()
    if configured_chat_id and chat_id != configured_chat_id:
        return {"ok": True}

    cmd = text.lower()
    if cmd in ("/summary", "/today", "summary", "today"):
        conn = get_conn()
        try:
            summary_text, _, _, _ = build_summary_text(conn)
        finally:
            conn.close()
        await send_telegram_message(summary_text, chat_id=chat_id)
        return {"ok": True}

    parsed = _parse_expense_text(text)
    if not parsed:
        await send_telegram_message(
            "Send an expense like `85 Food chai`, or send `/summary` for your breakdown.",
            chat_id=chat_id,
        )
        return {"ok": True}

    amount, category, note = parsed
    _insert_transaction(amount, category, note)

    conn = get_conn()
    try:
        summary_text, should_alert, alert_level, remaining_variable = build_summary_text(conn)
        note_suffix = f" ({note})" if note else ""
        reply = (
            f"Logged ₹{amount:,.0f} under {category}{note_suffix}.\n\n"
            f"{summary_text}"
        )
        await send_telegram_message(reply, chat_id=chat_id)
        if should_alert:
            await maybe_send_threshold_alert(
                conn,
                alert_level=alert_level,
                remaining_variable=remaining_variable,
                chat_id=chat_id,
            )
    finally:
        conn.close()

    return {"ok": True}


@app.post("/telegram/daily-summary")
async def telegram_daily_summary(x_cron_secret: str | None = Header(default=None)):
    if CRON_SECRET and x_cron_secret != CRON_SECRET:
        raise HTTPException(status_code=401, detail="Unauthorized")

    conn = get_conn()
    try:
        summary_text, should_alert, alert_level, remaining_variable = build_summary_text(conn)
        sent = await send_telegram_message(summary_text)
        alerted = False
        if should_alert:
            alerted = await maybe_send_threshold_alert(
                conn,
                alert_level=alert_level,
                remaining_variable=remaining_variable,
            )
    finally:
        conn.close()

    return {"sent": sent, "alerted": alerted, "level": alert_level}