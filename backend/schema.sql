CREATE TABLE IF NOT EXISTS transactions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    tx_hash TEXT UNIQUE NOT NULL,       -- prevents duplicates if you re-run import
    date TEXT,                          -- YYYY-MM-DD (NULL if missing/invalid)
    month_tab TEXT NOT NULL,            -- e.g. 'Feb 26'
    description TEXT NOT NULL,
    category TEXT NOT NULL,             -- trimmed: Food, Transport, Rent, etc.
    expense_type TEXT NOT NULL,         -- 'variable' | 'fixed' | 'investment'
    amount REAL NOT NULL,
    needs_review INTEGER DEFAULT 0,     -- 1 if blank date or year/month mismatch
    review_note TEXT,
    source TEXT DEFAULT 'sheet_import', -- 'sheet_import' | 'web_app' | 'telegram'
    created_at TEXT DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS monthly_snapshots (
    month TEXT PRIMARY KEY,             -- '2026-02' to '2026-12'
    saving_sai REAL,
    saving_akka REAL,
    total_in_acc REAL,
    money_left REAL
);

CREATE TABLE IF NOT EXISTS budgets (
    category TEXT PRIMARY KEY,          -- 'TOTAL_VARIABLE', 'Food', 'Transport', etc.
    monthly_cap REAL NOT NULL,
    alert_80_sent_month TEXT,           -- e.g. '2026-12' (stops alert spam)
    alert_forecast_sent_month TEXT
);