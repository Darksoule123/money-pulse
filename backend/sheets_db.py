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


def _ensure_hidden_summary_formulas(ws: gspread.Worksheet) -> None:
    existing = _with_retry(lambda: ws.get("A600:B603")) or []
    expected = [
        ["Rent", '=SUMIF(C6:C599,"Rent",E6:E599)'],
        ["Stocks", '=SUMIF(C6:C599,"Stocks",E6:E599)'],
        ["Health Insurance", '=SUMIF(C6:C599,"Health Insurance",E6:E599)'],
        ["Variable Spend", "=SUM(E6:E599)-B600-B601-B602"],
    ]
    needs_update = len(existing) < 4
    if not needs_update:
        for i, target in enumerate(expected):
            row = existing[i]
            label = str(row[0]).strip() if len(row) > 0 else ""
            formula = str(row[1]).strip() if len(row) > 1 else ""
            if label != target[0] or not formula.startswith("="):
                needs_update = True
                break
    if needs_update:
        _with_retry(
            lambda: ws.update("A600:B603", expected, value_input_option="USER_ENTERED")
        )


def _ensure_month_headers_on_write(ws: gspread.Worksheet, base_cap: float = TIER_30K) -> None:
    grid = _with_retry(lambda: ws.get("A1:E5")) or []
    updates = []

    b1 = _grid_cell(grid, 0, 1)
    if not str(b1 or "").startswith("="):
        updates.append({"range": "A1:B1", "values": [["Total Spent", "=SUM(E6:E)"]]})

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

    _ensure_hidden_summary_formulas(ws)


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
    grid = _with_retry(lambda: ws.get("A1:E")) or []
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


def _get_or_create_inflows_ws(year: str) -> gspread.Worksheet:
    key = (year, "Inflows")
    with _LOCK:
        ws = _WORKSHEETS.get(key)
    if ws is not None:
        return ws
    ss = _get_spreadsheet(year)
    try:
        ws = _with_retry(lambda: ss.worksheet("Inflows"))
    except gspread.exceptions.WorksheetNotFound:
        ws = _with_retry(lambda: ss.add_worksheet(title="Inflows", rows=200, cols=5))
        _with_retry(
            lambda: ws.update(
                "A1:E1",
                [["Month", "Type", "Amount", "Note", "OriginDate"]],
                value_input_option="USER_ENTERED",
            )
        )
    with _LOCK:
        _WORKSHEETS[key] = ws
    return ws


def list_inflows_from_sheet(ym: Optional[str] = None, year: Optional[str] = None) -> list[dict[str, Any]]:
    yr = _year_from_ym(ym) if ym else (year or _default_year())
    cache_key = f"inflows:{yr}:all"
    rows = _cache_get(cache_key)
    if rows is None:
        try:
            ws = _get_or_create_inflows_ws(yr)
            raw = _with_retry(lambda: ws.get("A2:E")) or []
        except Exception:
            raw = []
        rows = []
        for idx, r in enumerate(raw, start=2):
            if not any(str(c).strip() for c in r):
                continue
            m = str(r[0]).strip() if len(r) > 0 else ""
            rows.append({
                "id": f"{yr}-{idx}",
                "month": m,
                "type": str(r[1]).strip() if len(r) > 1 else "Refund",
                "amount": _parse_num(r[2] if len(r) > 2 else 0.0),
                "note": str(r[3]).strip() if len(r) > 3 else "",
                "origin_date": str(r[4]).strip() if len(r) > 4 else "",
            })
        _cache_set(cache_key, rows)
    if ym:
        return [r for r in rows if r["month"] == ym]
    return rows


def create_inflow_in_sheet(
    month: str,
    inflow_type: str,
    amount: float,
    note: str = "",
    origin_date: str = "",
) -> dict[str, Any]:
    yr = _year_from_ym(month)
    ws = _get_or_create_inflows_ws(yr)
    existing = _with_retry(lambda: ws.get("A2:E")) or []
    next_row = 2 + len(existing)
    clean_note = (note or "").strip() or inflow_type
    clean_date = _normalize_date(origin_date, month) if origin_date else f"{month}-01"
    _with_retry(
        lambda: ws.update(
            f"A{next_row}:E{next_row}",
            [[month, inflow_type, float(amount), clean_note, clean_date]],
            value_input_option="USER_ENTERED",
        )
    )

    budget = get_budget_from_sheet(month)
    new_b4 = float(budget.get("salary", 0.0)) + float(amount)
    put_budget_to_sheet(month, new_b4, budget.get("monthly_cap", TIER_30K))

    invalidate_cache(f"inflows:{yr}:")
    invalidate_cache(f"budget:{yr}:{month}")
    invalidate_cache("summary")
    return {
        "id": f"{yr}-{next_row}",
        "month": month,
        "type": inflow_type,
        "amount": float(amount),
        "note": clean_note,
        "origin_date": clean_date,
    }


def delete_inflow_from_sheet(inflow_id: str) -> bool:
    yr, row_num = _parse_savings_id(inflow_id, _default_year())
    ws = _get_or_create_inflows_ws(yr)
    current = _with_retry(lambda: ws.get(f"A{row_num}:E{row_num}"))
    if not current or not current[0]:
        return False

    row = current[0]
    month = str(row[0]).strip() if len(row) > 0 else ""
    amt = _parse_num(row[2] if len(row) > 2 else 0.0)

    _with_retry(lambda: ws.delete_rows(row_num))

    if month and amt > 0:
        budget = get_budget_from_sheet(month)
        new_b4 = max(0.0, float(budget.get("salary", 0.0)) - amt)
        put_budget_to_sheet(month, new_b4, budget.get("monthly_cap", TIER_30K))

    invalidate_cache(f"inflows:{yr}:")
    invalidate_cache(f"budget:{yr}:")
    invalidate_cache("summary")
    return True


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
        "extras": list_inflows_from_sheet(ym=ym),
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

    existing = _with_retry(lambda: ws.get("A6:E")) or []
    next_row = 6
    last_si = 0
    for offset, r in enumerate(existing):
        row_num = 6 + offset
        if row_num >= 600:
            continue
        desc_cell = str(r[1]).strip() if len(r) > 1 else ""
        cat_cell = str(r[2]).strip() if len(r) > 2 else ""
        dt_cell = str(r[3]).strip() if len(r) > 3 else ""
        amt_cell = str(r[4]).strip() if len(r) > 4 else ""

        if desc_cell.lower() in {"description", "total", "subtotal", "si no"} or cat_cell.lower() == "category":
            continue
        if not (desc_cell or cat_cell or dt_cell or amt_cell):
            continue

        next_row = row_num + 1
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
            rows = _with_retry(lambda: ws.get("A4:E")) or []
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

    existing = _with_retry(lambda: ws.get("A4:E")) or []
    next_row = 4
    last_si = 0
    for offset, r in enumerate(existing):
        note_cell = str(r[1]).strip() if len(r) > 1 else ""
        dir_cell = str(r[2]).strip() if len(r) > 2 else ""
        dt_cell = str(r[3]).strip() if len(r) > 3 else ""
        amt_cell = str(r[4]).strip() if len(r) > 4 else ""
        if not (note_cell or dir_cell or dt_cell or amt_cell):
            continue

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
    invalidate_cache(f"savings_b1:{yr}")
    invalidate_cache("summary")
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
    invalidate_cache(f"savings_b1:{yr}")
    invalidate_cache("summary")
    return True


def get_savings_balance_cell(year: Optional[str] = None) -> float:
    yr = year or _default_year()
    cache_key = f"savings_b1:{yr}"
    cached = _cache_get(cache_key)
    if cached is not None:
        return cached
    try:
        ws = _get_worksheet("Savings", year=yr)
        try:
            raw = _with_retry(lambda: ws.acell("B1", value_render_option="UNFORMATTED_VALUE").value)
        except TypeError:
            raw = _with_retry(lambda: ws.acell("B1").value)
        val = _parse_num(raw, 0.0)
    except Exception:
        val = 0.0
    _cache_set(cache_key, val)
    return val


def get_account_balance_from_sheet(ym: str) -> dict[str, Any]:
    yr = _year_from_ym(ym)
    budget = get_budget_from_sheet(ym)
    month_left = float(budget.get("left", 0.0))
    savings_balance = get_savings_balance_cell(year=yr)
    return {
        "month": ym,
        "year": yr,
        "month_left": round(month_left, 2),
        "savings_balance": round(savings_balance, 2),
        "total_account_balance": round(month_left + savings_balance, 2),
    }