import { useCallback, useEffect, useMemo, useRef, useState } from "react";

const API = import.meta.env.VITE_API_URL || "http://127.0.0.1:8000";

const CATEGORIES = [
  "Food",
  "Food office",
  "Transport",
  "Personal",
  "Grocery",
  "Gym",
  "Fun/Cool Stuff",
  "Travelling",
  "Gift",
  "Rent",
  "Health Insurance",
  "Stocks",
];

const EXTRA_TYPES = ["Refund", "Interest", "Cashback", "Reimbursement", "Bonus"];
const MONTHS = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"];
const DOW = ["Sun", "Mon", "Tue", "Wed", "Thu", "Fri", "Sat"];

const COMBINED_CAP_TARGET = 30000;
const COMBINED_CAP_SOFT_MAX = 32000;
const COMBINED_CAP_HARD_MAX = 33500;

const fmt = (n) => {
  const num = Number(n || 0);
  const rounded = Math.round(num * 100) / 100;
  return `₹${rounded.toLocaleString("en-IN", {
    minimumFractionDigits: 0,
    maximumFractionDigits: 2,
  })}`;
};

function toISO(d) {
  const y = d.getFullYear();
  const m = String(d.getMonth() + 1).padStart(2, "0");
  const day = String(d.getDate()).padStart(2, "0");
  return `${y}-${m}-${day}`;
}

function todayISO() {
  return toISO(new Date());
}

function prevMonthStr(ym) {
  const [y, m] = ym.split("-").map(Number);
  const d = new Date(y, m - 2, 1);
  return `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, "0")}`;
}

function cleanAmount(raw) {
  const s = raw.replace(/[^0-9.]/g, "");
  const parts = s.split(".");
  if (parts.length > 2) return `${parts[0]}.${parts.slice(1).join("")}`;
  if (parts[1]?.length > 2) return `${parts[0]}.${parts[1].slice(0, 2)}`;
  return s;
}

function formatShortDate(iso) {
  const [y, m, d] = (iso || "").split("-").map(Number);
  if (!y || !m || !d) return iso || "Pick date";
  return `${d} ${MONTHS[m - 1]}`;
}

function startOfWeekSun(iso) {
  const d = new Date(`${iso}T00:00:00`);
  d.setDate(d.getDate() - d.getDay());
  return d;
}

function clampDateToScope(iso, yearNum, monthNum, scope) {
  const day = Math.min(
    Number((iso || "").split("-")[2]) || 1,
    new Date(yearNum, monthNum, 0).getDate()
  );
  if (scope === "month") {
    return `${yearNum}-${String(monthNum).padStart(2, "0")}-${String(day).padStart(2, "0")}`;
  }
  const currentYear = (iso || "").split("-")[0];
  if (currentYear === String(yearNum)) return iso;
  return `${yearNum}-${String(monthNum).padStart(2, "0")}-${String(day).padStart(2, "0")}`;
}

function buildCalCells(yearNum, monthNum) {
  const firstDow = new Date(yearNum, monthNum - 1, 1).getDay();
  const totalDays = new Date(yearNum, monthNum, 0).getDate();
  const cells = [];
  for (let i = 0; i < firstDow; i++) cells.push(null);
  for (let d = 1; d <= totalDays; d++) {
    cells.push({
      day: d,
      iso: `${yearNum}-${String(monthNum).padStart(2, "0")}-${String(d).padStart(2, "0")}`,
    });
  }
  return cells;
}

function normCat(category) {
  return (category || "").trim().toLowerCase();
}

function isGoldCategory(category) {
  const k = normCat(category);
  return k === "rent" || k === "health insurance" || k === "stocks";
}

function classifyType(category) {
  const k = normCat(category);
  if (k === "rent" || k === "health insurance") return "fixed";
  if (k === "stocks") return "investment";
  return "variable";
}

function normalizeSavingsList(raw) {
  const list = Array.isArray(raw)
    ? raw
    : raw?.entries || raw?.items || raw?.savings || raw?.data || [];
  if (!Array.isArray(list)) return [];
  return list
    .map((e) => ({
      id: e.id,
      type: e.type === "out" ? "out" : "in",
      amount: Number(e.amount) || 0,
      note: e.note || (e.type === "out" ? "Withdrawal" : "Deposit"),
      date: String(e.date || todayISO()).slice(0, 10),
    }))
    .sort(
      (a, b) =>
        (b.date || "").localeCompare(a.date || "") || Number(b.id || 0) - Number(a.id || 0)
    );
}

function clampTooltip(clientX, clientY, containerEl, tooltipW = 240, tooltipH = 58) {
  const rect = containerEl?.getBoundingClientRect();
  if (!rect) return { left: 8, top: 8 };
  const relX = clientX - rect.left;
  const relY = clientY - rect.top;
  const left = Math.min(
    Math.max(relX - tooltipW / 2, 8),
    Math.max(rect.width - tooltipW - 8, 8)
  );
  const top =
    relY - tooltipH - 12 >= 8
      ? relY - tooltipH - 12
      : Math.min(relY + 14, Math.max(rect.height - tooltipH - 8, 8));
  return { left, top };
}

function MonthlyLineChart({ series, activeMonth, onSelectMonth }) {
  const [hover, setHover] = useState(null);
  const wrapRef = useRef(null);

  if (!series.length) {
    return (
      <div style={{ fontSize: 12, color: "var(--muted)", padding: "18px 0" }}>
        No monthly data yet.
      </div>
    );
  }

  const w = 780;
  const h = 190;
  const padL = 18;
  const padR = 18;
  const padT = 22;
  const padB = 30;
  const plotW = w - padL - padR;
  const plotH = h - padT - padB;

  const totals = series.map((m) => m.variable_spend + m.fixed_spend + m.investment_spend);
  const maxVal = Math.max(1, ...totals);

  const pts = series.map((m, i) => {
    const total = totals[i];
    const x = series.length === 1 ? w / 2 : padL + (i / (series.length - 1)) * plotW;
    const y = padT + plotH - (total / maxVal) * plotH;
    return { ...m, total, x, y };
  });

  const linePath = pts.map((p, i) => `${i === 0 ? "M" : "L"} ${p.x} ${p.y}`).join(" ");
  const areaPath = `${linePath} L ${pts[pts.length - 1].x} ${padT + plotH} L ${pts[0].x} ${padT + plotH} Z`;

  function updateHover(e, p) {
    const pos = clampTooltip(e.clientX, e.clientY, wrapRef.current, 260, 58);
    setHover({ ...p, ...pos });
  }

  return (
    <div ref={wrapRef} style={{ position: "relative" }}>
      <svg viewBox={`0 0 ${w} ${h}`} style={{ width: "100%", height: 190, overflow: "visible" }}>
        <line
          x1={padL}
          y1={padT + plotH}
          x2={w - padR}
          y2={padT + plotH}
          stroke="currentColor"
          strokeOpacity={0.16}
        />
        <path d={areaPath} fill="#d4af37" fillOpacity={0.12} />
        <path
          d={linePath}
          fill="none"
          stroke="#d4af37"
          strokeWidth={2.5}
          strokeLinecap="round"
          strokeLinejoin="round"
        />
        {pts.map((p) => {
          const isAct = p.month === activeMonth;
          return (
            <g
              key={p.month}
              style={{ cursor: "pointer" }}
              onClick={() => onSelectMonth(Number(p.month.slice(5)))}
              onMouseEnter={(e) => updateHover(e, p)}
              onMouseMove={(e) => updateHover(e, p)}
              onMouseLeave={() => setHover(null)}
            >
              <circle cx={p.x} cy={p.y} r={14} fill="transparent" />
              <circle
                cx={p.x}
                cy={p.y}
                r={isAct ? 5.5 : 4}
                fill={isAct ? "#eab308" : "#d4af37"}
                stroke="#09090b"
                strokeWidth={1.5}
              />
              <text
                x={p.x}
                y={h - 8}
                textAnchor="middle"
                fill="currentColor"
                fillOpacity={isAct ? 1 : 0.65}
                fontSize="11"
                fontWeight={isAct ? "700" : "400"}
              >
                {p.month.slice(5)}
              </text>
            </g>
          );
        })}
      </svg>

      {hover && (
        <div
          style={{
            position: "absolute",
            top: hover.top,
            left: hover.left,
            width: 260,
            background: "var(--surface, #141416)",
            border: "1px solid rgba(212,175,55,0.45)",
            borderRadius: 8,
            padding: "8px 10px",
            fontSize: 12,
            pointerEvents: "none",
            zIndex: 10,
            boxShadow: "var(--shadow)",
          }}
        >
          <div style={{ fontWeight: 700, color: "var(--gold)" }}>
            {hover.month} · {fmt(hover.total)}
          </div>
          <div style={{ color: "var(--muted)" }}>
            Var {fmt(hover.variable_spend)} · Fixed {fmt(hover.fixed_spend)} · Stocks{" "}
            {fmt(hover.investment_spend)}
          </div>
        </div>
      )}
    </div>
  );
}

function WeeklyDowBarChart({ rows, currentWeekStart, prevWeekStart }) {
  const [hover, setHover] = useState(null);
  const wrapRef = useRef(null);

  const w = 780;
  const h = 200;
  const padL = 16;
  const padR = 16;
  const padT = 22;
  const padB = 30;
  const plotW = w - padL - padR;
  const plotH = h - padT - padB;

  const maxVal = Math.max(1, ...rows.flatMap((r) => [r.currTotal, r.prevTotal]));
  const groupW = plotW / 7;
  const barW = Math.min(24, groupW * 0.34);

  function updateHover(e, payload) {
    const pos = clampTooltip(e.clientX, e.clientY, wrapRef.current, 230, 56);
    setHover({ ...payload, ...pos });
  }

  return (
    <div ref={wrapRef} style={{ position: "relative" }}>
      <svg viewBox={`0 0 ${w} ${h}`} style={{ width: "100%", height: 200, overflow: "visible" }}>
        <line
          x1={padL}
          y1={padT + plotH}
          x2={w - padR}
          y2={padT + plotH}
          stroke="currentColor"
          strokeOpacity={0.16}
        />
        {rows.map((r, i) => {
          const cx = padL + i * groupW + groupW / 2;
          const prevH = Math.max((r.prevTotal / maxVal) * plotH, r.prevTotal > 0 ? 4 : 0);
          const currH = Math.max((r.currTotal / maxVal) * plotH, r.currTotal > 0 ? 4 : 0);

          const prevPayload = {
            label: `${DOW[r.dow]} · Last week (${r.prevDate})`,
            amount: r.prevTotal,
            count: r.prevCount,
          };
          const currPayload = {
            label: `${DOW[r.dow]} · This week (${r.currDate})`,
            amount: r.currTotal,
            count: r.currCount,
          };

          return (
            <g key={r.dow}>
              <rect
                x={cx - barW - 2}
                y={padT + plotH - prevH}
                width={barW}
                height={prevH}
                rx={3}
                fill="#71717a"
                style={{ cursor: "pointer" }}
                onMouseEnter={(e) => updateHover(e, prevPayload)}
                onMouseMove={(e) => updateHover(e, prevPayload)}
                onMouseLeave={() => setHover(null)}
              />
              <rect
                x={cx + 2}
                y={padT + plotH - currH}
                width={barW}
                height={currH}
                rx={3}
                fill={r.dow === 0 || r.dow === 6 ? "#eab308" : "#d4af37"}
                style={{ cursor: "pointer" }}
                onMouseEnter={(e) => updateHover(e, currPayload)}
                onMouseMove={(e) => updateHover(e, currPayload)}
                onMouseLeave={() => setHover(null)}
              />
              <text
                x={cx}
                y={h - 8}
                textAnchor="middle"
                fill="currentColor"
                fillOpacity={0.78}
                fontSize="11"
              >
                {DOW[r.dow]}
              </text>
            </g>
          );
        })}
      </svg>

      {hover && (
        <div
          style={{
            position: "absolute",
            top: hover.top,
            left: hover.left,
            width: 230,
            background: "var(--surface, #141416)",
            border: "1px solid rgba(212,175,55,0.45)",
            borderRadius: 8,
            padding: "8px 10px",
            fontSize: 12,
            pointerEvents: "none",
            zIndex: 10,
            boxShadow: "var(--shadow)",
          }}
        >
          <div style={{ fontWeight: 700, color: "var(--gold)" }}>{hover.label}</div>
          <div style={{ color: "var(--muted)" }}>
            {fmt(hover.amount)} · {hover.count} {hover.count === 1 ? "entry" : "entries"}
          </div>
        </div>
      )}

      <div style={{ fontSize: 11, color: "var(--muted)", marginTop: 4 }}>
        Grey = Last week ({prevWeekStart}) · Gold = This week ({currentWeekStart})
      </div>
    </div>
  );
}

const PALETTE = ["#d4af37", "#eab308", "#a1a1aa", "#71717a", "#52525b", "#3f3f46"];

function CategorySankeyDiagram({ income, extras, txs, savings, remaining }) {
  const poolInflows = Number(income || 0) + Number(extras || 0);

  const byCategory = new Map();
  txs.forEach((t) => {
    const cat = (t.category || "Uncategorised").trim();
    byCategory.set(cat, (byCategory.get(cat) || 0) + Number(t.amount || 0));
  });

  const categoryFlows = Array.from(byCategory.entries())
    .filter(([, v]) => v > 0)
    .sort((a, b) => b[1] - a[1])
    .map(([label, value], idx) => ({
      label,
      value,
      color: isGoldCategory(label) ? "#d4af37" : PALETTE[(idx + 2) % PALETTE.length],
    }));

  const flows = [
    ...categoryFlows,
    ...(savings > 0 ? [{ label: "Savings", value: savings, color: "#eab308" }] : []),
    ...(remaining > 0 ? [{ label: "Remaining", value: remaining, color: "#fafafa" }] : []),
  ];

  const totalOut = flows.reduce((a, b) => a + b.value, 0);
  const scaleBase = Math.max(poolInflows, totalOut, 1);

  const w = 780;
  const h = Math.max(210, flows.length * 30 + 36);
  const leftX = 152;
  const rightX = 560;
  let yCursor = 16;

  return (
    <svg viewBox={`0 0 ${w} ${h}`} style={{ width: "100%", height: h }}>
      <rect
        x={12}
        y={16}
        width={leftX - 12}
        height={Math.max(h - 32, 48)}
        rx={6}
        fill="#d4af37"
        opacity={0.9}
      />
      <text x={20} y={40} fill="#09090b" fontSize="11" fontWeight="700">
        INFLOWS · {fmt(poolInflows)}
      </text>

      {flows.map((flow) => {
        const bandH = Math.max((flow.value / scaleBase) * (h - 36), 14);
        const y = yCursor;
        yCursor += bandH + 6;
        const path = `M ${leftX} ${y + bandH / 2} C ${(leftX + rightX) / 2} ${y + bandH / 2}, ${(leftX + rightX) / 2} ${y + bandH / 2}, ${rightX} ${y + bandH / 2}`;
        return (
          <g key={flow.label}>
            <path
              d={path}
              fill="none"
              stroke={flow.color}
              strokeOpacity={isGoldCategory(flow.label) ? 0.45 : 0.28}
              strokeWidth={bandH}
            />
            <rect x={rightX} y={y} width={16} height={bandH} rx={3} fill={flow.color} />
            <text
              x={rightX + 24}
              y={y + bandH / 2 + 4}
              fill={isGoldCategory(flow.label) ? "#d4af37" : "currentColor"}
              fontWeight={isGoldCategory(flow.label) ? "600" : "400"}
              fontSize="11.5"
            >
              {flow.label} · {fmt(flow.value)}
            </text>
          </g>
        );
      })}
    </svg>
  );
}

export default function App() {
  const now = useMemo(() => new Date(), []);
  const currentYear = now.getFullYear();
  const currentMonth = now.getMonth() + 1;
  const todayStr = toISO(now);
  const currentYM = `${currentYear}-${String(currentMonth).padStart(2, "0")}`;

  const [theme, setTheme] = useState(() => localStorage.getItem("mp_theme") || "dark");
  const [page, setPage] = useState("overview");
  const [yearNum, setYearNum] = useState(currentYear);
  const [monthNum, setMonthNum] = useState(currentMonth);
  const [scope, setScope] = useState("month");
  const month = `${yearNum}-${String(monthNum).padStart(2, "0")}`;

  const [data, setData] = useState(null);
  const [analyticsData, setAnalyticsData] = useState(null);
  const [analyticsLoading, setAnalyticsLoading] = useState(false);
  const [analyticsError, setAnalyticsError] = useState("");
  const [apiTxs, setApiTxs] = useState([]);
  const [allTxs, setAllTxs] = useState([]);
  const [localTxs, setLocalTxs] = useState(() => {
    try {
      return JSON.parse(localStorage.getItem("mp_local_txs") || "[]");
    } catch {
      return [];
    }
  });
  const [seenMonths, setSeenMonths] = useState(() => {
    try {
      return JSON.parse(localStorage.getItem("mp_seen_months") || "[]");
    } catch {
      return [];
    }
  });
  const [sankeyMonth, setSankeyMonth] = useState(null);

  const [listMode, setListMode] = useState("ledger");
  const [toast, setToast] = useState("");
  const [editing, setEditing] = useState(null);

  // Cross-device savings sync state & activity feed
  const [savingsSyncing, setSavingsSyncing] = useState(false);
  const [savingsSyncError, setSavingsSyncError] = useState("");
  const [lastSavingsSyncAt, setLastSavingsSyncAt] = useState("");
  const [savingsActivity, setSavingsActivity] = useState(() => {
    try {
      return JSON.parse(localStorage.getItem("mp_savings_activity") || "[]");
    } catch {
      return [];
    }
  });

  // Cross-device budget sync state
  const [budgetSyncing, setBudgetSyncing] = useState(false);
  const [budgetSyncError, setBudgetSyncError] = useState("");
  const [lastBudgetSyncAt, setLastBudgetSyncAt] = useState("");
  const incomeDraftDirtyRef = useRef(false);

  const [form, setForm] = useState({
    amount: "",
    category: "Food",
    description: "",
    date: todayStr,
  });
  const [catOpen, setCatOpen] = useState(false);
  const catRef = useRef(null);

  const [calOpen, setCalOpen] = useState(false);
  const [calMonth, setCalMonth] = useState(currentMonth);
  const calRef = useRef(null);

  const [incomes, setIncomes] = useState(() => {
    try {
      return JSON.parse(localStorage.getItem("mp_incomes") || "{}");
    } catch {
      return {};
    }
  });
  const [incomeDraft, setIncomeDraft] = useState("");

  const [extras, setExtras] = useState(() => {
    try {
      return JSON.parse(localStorage.getItem("mp_extras") || "{}");
    } catch {
      return {};
    }
  });
  const [extraForm, setExtraForm] = useState({
    type: "Refund",
    amount: "",
    note: "",
    originDate: todayStr,
  });
  const [extraCalOpen, setExtraCalOpen] = useState(false);
  const extraCalRef = useRef(null);

  const [savings, setSavings] = useState(() => {
    try {
      return normalizeSavingsList(JSON.parse(localStorage.getItem("mp_savings") || "[]"));
    } catch {
      return [];
    }
  });
  const [savForm, setSavForm] = useState({
    type: "in",
    amount: "",
    note: "",
    date: todayStr,
  });
  const [savCalOpen, setSavCalOpen] = useState(false);
  const savCalRef = useRef(null);

  useEffect(() => {
    document.documentElement.setAttribute("data-theme", theme);
    localStorage.setItem("mp_theme", theme);
  }, [theme]);
  useEffect(() => {
    localStorage.setItem("mp_local_txs", JSON.stringify(localTxs));
  }, [localTxs]);
  useEffect(() => {
    localStorage.setItem("mp_seen_months", JSON.stringify(seenMonths));
  }, [seenMonths]);
  useEffect(() => {
    localStorage.setItem("mp_incomes", JSON.stringify(incomes));
  }, [incomes]);
  useEffect(() => {
    localStorage.setItem("mp_extras", JSON.stringify(extras));
  }, [extras]);
  useEffect(() => {
    localStorage.setItem("mp_savings", JSON.stringify(savings));
  }, [savings]);
  useEffect(() => {
    localStorage.setItem("mp_savings_activity", JSON.stringify(savingsActivity.slice(0, 25)));
  }, [savingsActivity]);

  useEffect(() => {
    function onDoc(e) {
      if (catRef.current && !catRef.current.contains(e.target)) setCatOpen(false);
      if (calRef.current && !calRef.current.contains(e.target)) setCalOpen(false);
      if (extraCalRef.current && !extraCalRef.current.contains(e.target)) setExtraCalOpen(false);
      if (savCalRef.current && !savCalRef.current.contains(e.target)) setSavCalOpen(false);
    }
    document.addEventListener("mousedown", onDoc);
    return () => document.removeEventListener("mousedown", onDoc);
  }, []);

  function flash(msg) {
    setToast(msg);
    setTimeout(() => setToast(""), 2600);
  }

  const recordSavingsDiff = useCallback((prevList, nextList, sourceLabel = "sync") => {
    const prevMap = new Map(prevList.map((item) => [String(item.id), item]));
    const nextMap = new Map(nextList.map((item) => [String(item.id), item]));
    const events = [];
    const ts = new Date().toLocaleTimeString("en-IN", { hour: "2-digit", minute: "2-digit" });

    nextMap.forEach((item, key) => {
      if (!prevMap.has(key)) {
        events.push({
          id: `add-${key}-${Date.now()}-${Math.random().toString(36).slice(2, 6)}`,
          action: "added",
          type: item.type,
          amount: item.amount,
          note: item.note,
          date: item.date,
          time: ts,
          source: sourceLabel,
        });
      }
    });

    prevMap.forEach((item, key) => {
      if (!nextMap.has(key)) {
        events.push({
          id: `del-${key}-${Date.now()}-${Math.random().toString(36).slice(2, 6)}`,
          action: "deleted",
          type: item.type,
          amount: item.amount,
          note: item.note,
          date: item.date,
          time: ts,
          source: sourceLabel,
        });
      }
    });

    if (events.length) {
      setSavingsActivity((prev) => [...events, ...prev].slice(0, 25));
    }
    return events;
  }, []);

  const syncSavings = useCallback(
    async ({ silent = false, sourceLabel = "remote" } = {}) => {
      if (!silent) setSavingsSyncing(true);
      try {
        const res = await fetch(`${API}/savings`, { cache: "no-store" });
        if (!res.ok) {
          const errText = await res.text();
          const msg = `GET /savings ${res.status}: ${errText.slice(0, 80)}`;
          setSavingsSyncError(msg);
          if (!silent) flash(msg);
          return null;
        }
        const raw = await res.json();
        const normalized = normalizeSavingsList(raw);
        let diffEvents = [];
        setSavings((prev) => {
          diffEvents = recordSavingsDiff(prev, normalized, sourceLabel);
          return normalized;
        });
        setSavingsSyncError("");
        setLastSavingsSyncAt(
          new Date().toLocaleTimeString("en-IN", {
            hour: "2-digit",
            minute: "2-digit",
            second: "2-digit",
          })
        );
        if (!silent) {
          flash(
            diffEvents.length
              ? `Synced (${diffEvents.length} change${diffEvents.length > 1 ? "s" : ""})`
              : "Savings up to date"
          );
        }
        return normalized;
      } catch (err) {
        const msg = `Savings sync error: ${err?.message || "offline"}`;
        setSavingsSyncError(msg);
        if (!silent) flash(msg);
        return null;
      } finally {
        if (!silent) setSavingsSyncing(false);
      }
    },
    [recordSavingsDiff]
  );

  const syncBudget = useCallback(
    async (m = month, { silent = false, forceDraft = false } = {}) => {
      if (!silent) setBudgetSyncing(true);
      try {
        const bRes = await fetch(`${API}/budget/${m}`, { cache: "no-store" });
        if (!bRes.ok) {
          const errText = await bRes.text();
          const msg = `GET /budget/${m} ${bRes.status}: ${errText.slice(0, 80)}`;
          setBudgetSyncError(msg);
          if (!silent) flash(msg);
          return null;
        }
        const b = await bRes.json();
        const serverSalary = Number(b?.salary ?? 0);
        setIncomes((p) => ({ ...p, [m]: serverSalary }));
        if (forceDraft || !incomeDraftDirtyRef.current) {
          setIncomeDraft(serverSalary ? String(serverSalary) : "");
          incomeDraftDirtyRef.current = false;
        }
        const rawExtras = Array.isArray(b?.extras)
          ? b.extras
          : Array.isArray(b?.inflows)
            ? b.inflows
            : [];
        setExtras((p) => ({
          ...p,
          [m]: rawExtras.map((x) => ({
            id: x.id,
            type: x.type,
            amount: Number(x.amount) || 0,
            note: x.note || x.type || "Inflow",
            originDate: x.origin_date || x.originDate || "",
          })),
        }));
        setBudgetSyncError("");
        setLastBudgetSyncAt(
          new Date().toLocaleTimeString("en-IN", {
            hour: "2-digit",
            minute: "2-digit",
            second: "2-digit",
          })
        );
        if (!silent) flash("Budget synced");
        return b;
      } catch (err) {
        const msg = `Budget sync error: ${err?.message || "offline"}`;
        setBudgetSyncError(msg);
        if (!silent) flash(msg);
        return null;
      } finally {
        if (!silent) setBudgetSyncing(false);
      }
    },
    [month]
  );

  function selectMonth(m) {
    incomeDraftDirtyRef.current = false;
    setMonthNum(m);
    setCalMonth(m);
    setScope("month");
    setListMode("ledger");
    setForm((p) => ({ ...p, date: clampDateToScope(p.date, yearNum, m, "month") }));
    setExtraForm((p) => ({
      ...p,
      originDate: clampDateToScope(p.originDate, yearNum, m, "month"),
    }));
  }

  function selectYear() {
    setScope("year");
  }

  function stepYear(delta) {
    const nextY = yearNum + delta;
    setYearNum(nextY);
    setForm((p) => ({ ...p, date: clampDateToScope(p.date, nextY, monthNum, scope) }));
    setExtraForm((p) => ({
      ...p,
      originDate: clampDateToScope(p.originDate, nextY, monthNum, "month"),
    }));
  }

  async function loadSummaryAndTxs(m = month, mode = listMode) {
    const txUrl =
      mode === "review"
        ? `${API}/transactions?needs_review=1&limit=500`
        : `${API}/transactions?month=${m}&limit=500`;
    try {
      const [s, t, all] = await Promise.all([
        fetch(`${API}/summary?month=${m}`, { cache: "no-store" }),
        fetch(txUrl, { cache: "no-store" }),
        fetch(`${API}/transactions?limit=500`, { cache: "no-store" }),
      ]);
      if (s.ok) setData(await s.json());
      if (t.ok) setApiTxs(await t.json());
      if (all.ok) setAllTxs(await all.json());
    } catch {
      // Keep cached state if offline
    }
  }

  async function loadBudgetAndSavings(m = month) {
    incomeDraftDirtyRef.current = false;
    await Promise.all([
      syncBudget(m, { silent: true, forceDraft: true }),
      syncSavings({ silent: true, sourceLabel: "load" }),
    ]);
  }

  useEffect(() => {
    loadSummaryAndTxs(month, listMode);
  }, [month, listMode]);

  useEffect(() => {
    loadBudgetAndSavings(month);
  }, [month]);

  useEffect(() => {
    function onFocus() {
      syncSavings({ silent: true, sourceLabel: "focus" });
      syncBudget(month, { silent: true });
    }
    function onVisibility() {
      if (document.visibilityState === "visible") {
        syncSavings({ silent: true, sourceLabel: "visible" });
        syncBudget(month, { silent: true });
      }
    }
    window.addEventListener("focus", onFocus);
    document.addEventListener("visibilitychange", onVisibility);

    let intervalId = null;
    if (page === "savings") {
      intervalId = setInterval(() => {
        syncSavings({ silent: true, sourceLabel: "poll" });
      }, 12000);
    } else if (page === "budget") {
      intervalId = setInterval(() => {
        syncBudget(month, { silent: true });
      }, 12000);
    }

    return () => {
      window.removeEventListener("focus", onFocus);
      document.removeEventListener("visibilitychange", onVisibility);
      if (intervalId) clearInterval(intervalId);
    };
  }, [page, month, syncSavings, syncBudget]);

  useEffect(() => {
    if (page !== "analytics") return;
    let cancelled = false;
    setAnalyticsLoading(true);
    setAnalyticsError("");

    fetch(`${API}/analytics/overview?month=${encodeURIComponent(month)}`, { cache: "no-store" })
      .then((res) => (res.ok ? res.json() : Promise.reject(new Error(`HTTP ${res.status}`))))
      .then((json) => {
        if (!cancelled) {
          setAnalyticsData(json);
          setAnalyticsLoading(false);
        }
      })
      .catch((err) => {
        if (!cancelled) {
          setAnalyticsError(err.message || "Failed to load analytics");
          setAnalyticsLoading(false);
        }
      });

    return () => {
      cancelled = true;
    };
  }, [page, month]);

  const mergedTxs = useMemo(() => {
    const map = new Map();
    apiTxs.forEach((row) => map.set(String(row.id), row));
    localTxs.forEach((row) => {
      const key = String(row.id);
      if (!map.has(key)) map.set(key, row);
    });
    const list = Array.from(map.values());
    if (listMode === "review") return list.filter((r) => r.needs_review);
    if (scope === "year") return list.filter((r) => (r.date || "").startsWith(String(yearNum)));
    return list.filter((r) => (r.date || "").startsWith(month));
  }, [localTxs, apiTxs, listMode, scope, yearNum, month]);

  const combinedAllTxs = useMemo(() => {
    const map = new Map();
    allTxs.forEach((row) => map.set(String(row.id), row));
    apiTxs.forEach((row) => map.set(String(row.id), row));
    localTxs.forEach((row) => map.set(String(row.id), row));
    return Array.from(map.values());
  }, [allTxs, apiTxs, localTxs]);

  const weeklyDowRows = useMemo(() => {
    const varRows = combinedAllTxs.filter(
      (r) => r.date && (r.expense_type || classifyType(r.category)) === "variable"
    );
    const anchor =
      month === currentYM
        ? todayStr
        : varRows
            .filter((r) => r.date.startsWith(month))
            .map((r) => r.date)
            .sort()
            .pop() || `${month}-01`;

    const currStart = startOfWeekSun(anchor);
    const prevStart = new Date(currStart);
    prevStart.setDate(prevStart.getDate() - 7);

    return DOW.map((_, dowIdx) => {
      const currDateObj = new Date(currStart);
      currDateObj.setDate(currStart.getDate() + dowIdx);
      const currDate = toISO(currDateObj);

      const prevDateObj = new Date(prevStart);
      prevDateObj.setDate(prevStart.getDate() + dowIdx);
      const prevDate = toISO(prevDateObj);

      const currMatches = varRows.filter((r) => r.date === currDate);
      const prevMatches = varRows.filter((r) => r.date === prevDate);

      return {
        dow: dowIdx,
        currDate,
        prevDate,
        currTotal: currMatches.reduce((a, b) => a + Number(b.amount || 0), 0),
        prevTotal: prevMatches.reduce((a, b) => a + Number(b.amount || 0), 0),
        currCount: currMatches.length,
        prevCount: prevMatches.length,
      };
    });
  }, [combinedAllTxs, month, currentYM, todayStr]);

  const lastLogged = useMemo(() => {
    if (!mergedTxs.length) return null;
    return [...mergedTxs].sort(
      (a, b) => (b.date || "").localeCompare(a.date || "") || Number(b.id || 0) - Number(a.id || 0)
    )[0];
  }, [mergedTxs]);

  async function submitExpense(e) {
    e.preventDefault();
    const numeric = Number(form.amount);
    if (!numeric || numeric <= 0) return;

    const txDate =
      scope === "month" ? clampDateToScope(form.date, yearNum, monthNum, "month") : form.date;
    const txYm = txDate.slice(0, 7);
    const payload = {
      amount: numeric,
      category: form.category,
      description: form.description.trim() || form.category,
      date: txDate,
      source: "web_app",
    };

    if (!seenMonths.includes(txYm)) {
      const prev = prevMonthStr(txYm);
      setSeenMonths((p) => [...p, txYm]);
      setSankeyMonth(prev);
      flash(`New month ${txYm} — Sankey for ${prev}`);
    } else {
      flash("Logged");
    }

    setForm((p) => ({ ...p, amount: "", description: "" }));

    try {
      const res = await fetch(`${API}/transactions`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(payload),
      });
      if (res.ok) {
        const created = await res.json();
        if (created.forecast || created.account_balance) {
          setData((prev) => ({
            ...(prev || {}),
            ...(created.forecast ? { forecast: created.forecast } : {}),
            ...(created.account_balance
              ? {
                  account_balance: created.account_balance,
                  total_account_balance: created.account_balance.total_account_balance,
                  savings_balance: created.account_balance.savings_balance,
                  month_left: created.account_balance.month_left,
                }
              : {}),
          }));
        }
        await loadSummaryAndTxs(month, listMode);
        return;
      }
    } catch {
      // Fallback below
    }

    setLocalTxs((prev) => [
      { id: `local-${Date.now()}`, expense_type: classifyType(payload.category), ...payload },
      ...prev,
    ]);
  }

  async function saveEdit(e) {
    e.preventDefault();
    if (!editing) return;
    const patchPayload = {
      amount: Number(editing.amount),
      category: editing.category,
      description: editing.description.trim(),
      date: editing.date,
    };

    if (typeof editing.id === "number" || !String(editing.id).startsWith("local-")) {
      try {
        const res = await fetch(`${API}/transactions/${editing.id}`, {
          method: "PATCH",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify(patchPayload),
        });
        if (res.ok) {
          setEditing(null);
          flash("Updated");
          await loadSummaryAndTxs(month, listMode);
          return;
        }
      } catch {
        // Fallback below
      }
    }

    const updated = {
      ...editing,
      ...patchPayload,
      expense_type: classifyType(patchPayload.category),
    };
    setLocalTxs((prev) => prev.map((r) => (String(r.id) === String(editing.id) ? updated : r)));
    setApiTxs((prev) => prev.map((r) => (String(r.id) === String(editing.id) ? updated : r)));
    setEditing(null);
    flash("Updated locally");
  }

  async function deleteExpense(tx) {
    const idStr = String(tx.id);
    if (!idStr.startsWith("local-")) {
      try {
        const res = await fetch(`${API}/transactions/${tx.id}`, { method: "DELETE" });
        if (res.ok) {
          if (editing && String(editing.id) === idStr) setEditing(null);
          flash("Deleted");
          await loadSummaryAndTxs(month, listMode);
          return;
        }
      } catch {
        // Fallback below
      }
    }

    setLocalTxs((prev) => prev.filter((r) => String(r.id) !== idStr));
    setApiTxs((prev) => prev.filter((r) => String(r.id) !== idStr));
    if (editing && String(editing.id) === idStr) setEditing(null);
    flash("Deleted locally");
  }

  async function saveIncome(e) {
    e.preventDefault();
    const val = Number(incomeDraft) || 0;
    setIncomes((p) => ({ ...p, [month]: val }));
    try {
      const res = await fetch(`${API}/budget/${month}`, {
        method: "PUT",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ salary: val, monthly_cap: COMBINED_CAP_TARGET }),
      });
      if (!res.ok) {
        const errText = await res.text();
        const msg = `Salary sync failed (${res.status}): ${errText.slice(0, 80)}`;
        setBudgetSyncError(msg);
        flash(msg);
        return;
      }
      incomeDraftDirtyRef.current = false;
      await Promise.all([
        syncBudget(month, { silent: true, forceDraft: true }),
        loadSummaryAndTxs(month, listMode),
      ]);
      flash("Salary saved & synced");
    } catch (err) {
      const msg = `Salary network error: ${err?.message || "check API URL"}`;
      setBudgetSyncError(msg);
      flash("Salary saved locally");
    }
  }

  async function addExtraInflow(e) {
    e.preventDefault();
    const amt = Number(extraForm.amount);
    if (!amt || amt <= 0) return;
    const txOriginDate = clampDateToScope(extraForm.originDate, yearNum, monthNum, "month");
    const payload = {
      month,
      type: extraForm.type,
      amount: amt,
      note: extraForm.note.trim() || extraForm.type,
      origin_date: txOriginDate,
    };
    setExtraForm((p) => ({ ...p, amount: "", note: "" }));

    try {
      const res = await fetch(`${API}/budget/inflows`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(payload),
      });
      if (res.ok) {
        await Promise.all([
          syncBudget(month, { silent: true }),
          loadSummaryAndTxs(month, listMode),
        ]);
        flash("Inflow added & synced");
        return;
      }
    } catch {
      // Fallback below
    }

    setExtras((p) => ({
      ...p,
      [month]: [
        { id: `local-${Date.now()}`, ...payload, originDate: payload.origin_date },
        ...(p[month] || []),
      ],
    }));
    flash("Inflow saved locally");
  }

  async function removeExtraInflow(id) {
    const idStr = String(id);
    if (!idStr.startsWith("local-")) {
      try {
        const res = await fetch(`${API}/budget/inflows/${id}`, { method: "DELETE" });
        if (res.ok) {
          await Promise.all([
            syncBudget(month, { silent: true }),
            loadSummaryAndTxs(month, listMode),
          ]);
          flash("Inflow removed & synced");
          return;
        }
      } catch {
        // Ignore offline error
      }
    }
    setExtras((p) => ({
      ...p,
      [month]: (p[month] || []).filter((x) => String(x.id) !== idStr),
    }));
    flash("Inflow removed");
  }

  async function addSavingsEntry(e) {
    e.preventDefault();
    const val = Number(savForm.amount);
    if (!val || val <= 0) return;

    const payload = {
      type: savForm.type,
      amount: Number(val.toFixed(2)),
      note: savForm.note.trim() || (savForm.type === "in" ? "Deposit" : "Withdrawal"),
      date: savForm.date,
    };

    try {
      const res = await fetch(`${API}/savings`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(payload),
      });

      if (!res.ok) {
        const errText = await res.text();
        const msg = `Savings sync failed (${res.status}): ${errText.slice(0, 80)}`;
        setSavingsSyncError(msg);
        flash(msg);
        return;
      }

      const created = await res.json();
      const createdEntry = {
        id: created?.id ?? `srv-${Date.now()}`,
        type: created?.type === "out" ? "out" : payload.type,
        amount: Number(created?.amount ?? payload.amount),
        note: created?.note || payload.note,
        date: String(created?.date || payload.date).slice(0, 10),
      };

      const ts = new Date().toLocaleTimeString("en-IN", { hour: "2-digit", minute: "2-digit" });
      setSavingsActivity((prev) => [
        {
          id: `local-add-${createdEntry.id}-${Date.now()}`,
          action: "added",
          type: createdEntry.type,
          amount: createdEntry.amount,
          note: createdEntry.note,
          date: createdEntry.date,
          time: ts,
          source: "this-device",
        },
        ...prev.slice(0, 24),
      ]);

      setSavForm((p) => ({ ...p, amount: "", note: "" }));
      setSavingsSyncError("");
      await Promise.all([
        syncSavings({ silent: true, sourceLabel: "post-verify" }),
        loadSummaryAndTxs(month, listMode),
      ]);
      flash("Savings synced");
    } catch (err) {
      const msg = `Savings network error: ${err?.message || "check API URL"}`;
      setSavingsSyncError(msg);
      flash(msg);
    }
  }

  async function removeSavingsEntry(id) {
    const idStr = String(id);
    const target = savings.find((x) => String(x.id) === idStr);

    if (!idStr.startsWith("local-")) {
      try {
        const res = await fetch(`${API}/savings/${id}`, { method: "DELETE" });
        if (!res.ok) {
          const errText = await res.text();
          const msg = `Delete failed (${res.status}): ${errText.slice(0, 80)}`;
          setSavingsSyncError(msg);
          flash(msg);
          return;
        }
      } catch (err) {
        const msg = `Delete network error: ${err?.message || "check API URL"}`;
        setSavingsSyncError(msg);
        flash(msg);
        return;
      }
    }

    if (target) {
      const ts = new Date().toLocaleTimeString("en-IN", { hour: "2-digit", minute: "2-digit" });
      setSavingsActivity((prev) => [
        {
          id: `local-del-${idStr}-${Date.now()}`,
          action: "deleted",
          type: target.type,
          amount: target.amount,
          note: target.note,
          date: target.date,
          time: ts,
          source: "this-device",
        },
        ...prev.slice(0, 24),
      ]);
    }

    setSavings((p) => p.filter((x) => String(x.id) !== idStr));
    setSavingsSyncError("");
    if (!idStr.startsWith("local-")) {
      await Promise.all([
        syncSavings({ silent: true, sourceLabel: "delete-verify" }),
        loadSummaryAndTxs(month, listMode),
      ]);
    }
    flash("Savings deleted & synced");
  }

  const f = data?.forecast;
  const monthTxList = useMemo(
    () =>
      scope === "year"
        ? combinedAllTxs.filter((t) => (t.date || "").startsWith(String(yearNum)))
        : combinedAllTxs.filter((t) => (t.date || "").startsWith(month)),
    [combinedAllTxs, scope, yearNum, month]
  );

  const varSpent = useMemo(
    () =>
      monthTxList
        .filter((t) => (t.expense_type || classifyType(t.category)) === "variable")
        .reduce((a, b) => a + Number(b.amount || 0), 0),
    [monthTxList]
  );

  const rentSpent = useMemo(
    () =>
      monthTxList
        .filter((t) => normCat(t.category) === "rent")
        .reduce((a, b) => a + Number(b.amount || 0), 0),
    [monthTxList]
  );

  const stocksSpent = useMemo(
    () =>
      monthTxList
        .filter((t) => normCat(t.category) === "stocks")
        .reduce((a, b) => a + Number(b.amount || 0), 0),
    [monthTxList]
  );

  const insuranceSpent = useMemo(
    () =>
      monthTxList
        .filter((t) => normCat(t.category) === "health insurance")
        .reduce((a, b) => a + Number(b.amount || 0), 0),
    [monthTxList]
  );

  const totalCashOut = useMemo(
    () => monthTxList.reduce((a, b) => a + Number(b.amount || 0), 0),
    [monthTxList]
  );

  const varCapTarget = Math.max(0, COMBINED_CAP_TARGET - rentSpent);
  const varCapSoft = Math.max(0, COMBINED_CAP_SOFT_MAX - rentSpent);
  const varCapHard = Math.max(0, COMBINED_CAP_HARD_MAX - rentSpent);

  const spendPct = Math.min((varSpent / Math.max(varCapHard, 1)) * 100, 100);
  const projRaw = f?.projected_variable || varSpent;
  const projPct = Math.min((projRaw / Math.max(varCapHard, 1)) * 100, 100);

  const monthExtras = extras[month] || [];
  const extrasTotal = monthExtras.reduce((a, b) => a + b.amount, 0);
  const salary = Number(incomes[month] || 0);
  const availableBudget = salary + extrasTotal;

  const computedSavingsBalance = savings.reduce(
    (a, s) => (s.type === "in" ? a + s.amount : a - s.amount),
    0
  );
  const savingsBalance =
    data?.account_balance?.savings_balance ?? data?.savings_balance ?? computedSavingsBalance;
  const totalOut = totalCashOut;
  const leftToSpend = availableBudget - totalOut;
  const overviewMonthLeft =
    data?.account_balance?.month_left ?? data?.month_left ?? leftToSpend;
  const totalAccountBalance =
    data?.account_balance?.total_account_balance ??
    data?.total_account_balance ??
    overviewMonthLeft + savingsBalance;
  const projectedBalance = leftToSpend + savingsBalance;

  const calCells = useMemo(
    () => buildCalCells(yearNum, scope === "month" ? monthNum : calMonth),
    [yearNum, monthNum, calMonth, scope]
  );
  const extraCalCells = useMemo(
    () => buildCalCells(yearNum, monthNum),
    [yearNum, monthNum]
  );
  const savCal = useMemo(() => {
    const [sy, sm] = (savForm.date || todayISO()).split("-").map(Number);
    return {
      y: sy || yearNum,
      m: sm || monthNum,
      cells: buildCalCells(sy || yearNum, sm || monthNum),
    };
  }, [savForm.date, yearNum, monthNum]);

  const months = data?.monthly_series || [];
  const topSpends = analyticsData?.top_variable_spends ?? analyticsData?.pareto_top ?? [];

  const currWeekStartISO = toISO(
    startOfWeekSun(
      month === currentYM
        ? todayStr
        : combinedAllTxs
            .filter((r) => r.date?.startsWith(month))
            .map((r) => r.date)
            .sort()
            .pop() || `${month}-01`
    )
  );
  const prevWeekStartISO = (() => {
    const d = new Date(`${currWeekStartISO}T00:00:00`);
    d.setDate(d.getDate() - 7);
    return toISO(d);
  })();

  const sankeyTargetMonth = sankeyMonth || prevMonthStr(month);
  const sankeyTxs = useMemo(
    () => combinedAllTxs.filter((t) => (t.date || "").startsWith(sankeyTargetMonth)),
    [combinedAllTxs, sankeyTargetMonth]
  );
  const sankeyIncome = Number(incomes[sankeyTargetMonth] || 0);
  const sankeyExtras = (extras[sankeyTargetMonth] || []).reduce((a, b) => a + b.amount, 0);
  const sankeySavingsNet = savings
    .filter((s) => s.date.startsWith(sankeyTargetMonth))
    .reduce((a, s) => (s.type === "in" ? a + s.amount : a - s.amount), 0);
  const sankeyOut = sankeyTxs.reduce((a, t) => a + Number(t.amount || 0), 0);
  const sankeyRemaining = sankeyIncome + sankeyExtras - sankeyOut - Math.max(sankeySavingsNet, 0);

  return (
    <main className="wrap">
      <header className="head">
        <h1 className="title">Money Pulse</h1>
        <div className="head-right">
          {yearNum > 2026 && (
            <button type="button" className="arrow-btn" onClick={() => stepYear(-1)}>
              ←
            </button>
          )}
          <button
            type="button"
            className={`year-btn ${scope === "year" ? "active" : ""}`}
            onClick={selectYear}
            title="Switch to full-year logging"
          >
            {yearNum}
          </button>
          <button type="button" className="arrow-btn" onClick={() => stepYear(1)} title="Next year">
            →
          </button>

          <div className="month-strip">
            {MONTHS.map((label, idx) => {
              const m = idx + 1;
              const isActive = scope === "month" && m === monthNum;
              return (
                <button
                  type="button"
                  key={label}
                  className={`month-chip ${isActive ? "active" : ""}`}
                  onClick={() => selectMonth(m)}
                >
                  {label}
                </button>
              );
            })}
          </div>

          <button
            type="button"
            className="btn"
            onClick={() => setTheme(theme === "dark" ? "light" : "dark")}
          >
            {theme === "dark" ? "Light" : "Dark"}
          </button>
        </div>
      </header>

      <nav className="tabs">
        <button
          type="button"
          className={`tab-btn ${page === "overview" ? "active" : ""}`}
          onClick={() => setPage("overview")}
        >
          Overview
        </button>
        <button
          type="button"
          className={`tab-btn ${page === "analytics" ? "active" : ""}`}
          onClick={() => setPage("analytics")}
        >
          Analytics
        </button>
        <button
          type="button"
          className={`tab-btn ${page === "entries" ? "active" : ""}`}
          onClick={() => setPage("entries")}
        >
          Log &amp; Entries ({mergedTxs.length})
        </button>
        <button
          type="button"
          className={`tab-btn ${page === "budget" ? "active" : ""}`}
          onClick={() => {
            setPage("budget");
            syncBudget(month, { silent: true });
          }}
        >
          Budget {availableBudget > 0 ? `· ${fmt(leftToSpend)} left` : ""}
        </button>
        <button
          type="button"
          className={`tab-btn ${page === "savings" ? "active" : ""}`}
          onClick={() => {
            setPage("savings");
            syncSavings({ silent: true, sourceLabel: "tab" });
          }}
        >
          Savings · {fmt(savingsBalance)}
        </button>
        <button
          type="button"
          className="tab-btn"
          onClick={() => setSankeyMonth(sankeyMonth ? null : prevMonthStr(month))}
        >
          {sankeyMonth ? "Hide Sankey" : `Sankey · ${prevMonthStr(month)}`}
        </button>
        {toast && (
          <span
            style={{ marginLeft: "auto", fontSize: 12, color: "var(--gold)", alignSelf: "center" }}
          >
            {toast}
          </span>
        )}
      </nav>

      {sankeyMonth && (
        <section className="sankey-banner">
          <div className="section-top" style={{ marginBottom: 6 }}>
            <h2>Category Sankey · {sankeyTargetMonth}</h2>
            <button type="button" className="mini-action" onClick={() => setSankeyMonth(null)}>
              Close
            </button>
          </div>
          <CategorySankeyDiagram
            income={sankeyIncome}
            extras={sankeyExtras}
            txs={sankeyTxs}
            savings={Math.max(sankeySavingsNet, 0)}
            remaining={sankeyRemaining}
          />
        </section>
      )}

      {page === "overview" && (
        <>
          <section className="hero">
            <div className="hero-kicker">
              Variable spend ·{" "}
              {scope === "year" ? `${yearNum} (all months)` : `${MONTHS[monthNum - 1]} ${yearNum}`}
            </div>
            <div className="hero-num">{fmt(varSpent)}</div>
            <div className="hero-meta">
              <span>
                Var cap (30k − rent) <strong className="gold">{fmt(varCapTarget)}</strong>
              </span>
              <span>
                Watch / Hard{" "}
                <strong>
                  {fmt(varCapSoft)} / {fmt(varCapHard)}
                </strong>
              </span>
              <span>
                Rent <strong className="gold">{fmt(rentSpent)}</strong>
              </span>
              <span>
                Stocks <strong className="gold">{fmt(stocksSpent)}</strong>
              </span>
              {insuranceSpent > 0 && (
                <span>
                  Health Ins <strong className="gold">{fmt(insuranceSpent)}</strong>
                </span>
              )}
            </div>
            <div className="rail">
              <div className="rail-fill" style={{ width: `${spendPct}%` }} />
              <div className="rail-proj" style={{ left: `${projPct}%` }} />
            </div>

            <div className="stat-grid" style={{ marginTop: 16 }}>
              <div className="card">
                <div className="stat-label">Total Account Balance</div>
                <div className={`stat-val ${totalAccountBalance < 0 ? "over" : "gold"}`}>
                  {fmt(totalAccountBalance)}
                </div>
              </div>
              <div className="card">
                <div className="stat-label">Money Left (Salary − Spent)</div>
                <div className={`stat-val ${overviewMonthLeft < 0 ? "over" : ""}`}>
                  {fmt(overviewMonthLeft)}
                </div>
              </div>
              <div className="card">
                <div className="stat-label">Savings (Savings!B1)</div>
                <div className="stat-val gold">{fmt(savingsBalance)}</div>
              </div>
            </div>
          </section>

          <section className="section">
            <div className="section-top">
              <h2>Monthly cash-out</h2>
              <span style={{ fontSize: 12, color: "var(--muted)" }}>Hover points for breakdown</span>
            </div>
            <MonthlyLineChart
              series={months}
              activeMonth={scope === "month" ? month : null}
              onSelectMonth={selectMonth}
            />
          </section>

          <section className="section" style={{ borderBottom: "none" }}>
            <div className="section-top">
              <h2>Day-of-week variable · This vs Last week</h2>
              <span style={{ fontSize: 12, color: "var(--muted)" }}>
                Hover bars for amount &amp; date
              </span>
            </div>
            <WeeklyDowBarChart
              rows={weeklyDowRows}
              currentWeekStart={currWeekStartISO}
              prevWeekStart={prevWeekStartISO}
            />
          </section>
        </>
      )}

      {page === "analytics" && (
        <section className="section" style={{ borderBottom: "none" }}>
          <div className="section-top">
            <h2>
              Analytics · {MONTHS[monthNum - 1]} {yearNum}
            </h2>
            <span style={{ fontSize: 12, color: "var(--muted)" }}>From /analytics/overview</span>
          </div>

          {analyticsError && (
            <div className="card" style={{ borderColor: "rgba(244, 63, 94, 0.45)", marginTop: 12 }}>
              <div style={{ fontSize: 13, color: "var(--danger, #f43f5e)" }}>
                Analytics unavailable: {analyticsError}
              </div>
            </div>
          )}

          {analyticsLoading && !analyticsData && (
            <div style={{ fontSize: 13, color: "var(--muted)", padding: "18px 0" }}>
              Loading analytics…
            </div>
          )}

          {analyticsData && (
            <div style={{ display: "grid", gap: 16, marginTop: 12 }}>
              <div className="stat-grid" style={{ marginTop: 0 }}>
                <div className="card">
                  <div className="stat-label">Median Variable Ticket</div>
                  <div className="stat-val gold">{fmt(analyticsData.median_variable_ticket)}</div>
                </div>
                <div className="card">
                  <div className="stat-label">Best Zero-Spend Streak</div>
                  <div className="stat-val">
                    {analyticsData.zero_spend_streak_best_days ?? 0} days
                  </div>
                </div>
                <div className="card">
                  <div className="stat-label">Spike Alerts (≥2× median)</div>
                  <div className="stat-val">{(analyticsData.anomalies || []).length}</div>
                </div>
                <div className="card">
                  <div className="stat-label">Channels</div>
                  <div style={{ fontSize: 13, marginTop: 8, fontWeight: 600 }}>
                    {(analyticsData.sources || [])
                      .map((s) => `${s.source}: ${s.count}`)
                      .join(" · ") || "—"}
                  </div>
                </div>
              </div>

              <div className="card">
                <div className="stat-label" style={{ marginBottom: 10 }}>
                  Month-over-Month Category Deltas
                </div>
                {(analyticsData.category_deltas || []).length === 0 ? (
                  <div style={{ fontSize: 12, color: "var(--muted)" }}>No category deltas yet.</div>
                ) : (
                  <table>
                    <thead>
                      <tr>
                        <th style={{ textAlign: "left" }}>Category</th>
                        <th style={{ textAlign: "left" }}>This Month</th>
                        <th style={{ textAlign: "left" }}>Last Month</th>
                        <th style={{ textAlign: "right" }}>Change</th>
                      </tr>
                    </thead>
                    <tbody>
                      {(analyticsData.category_deltas || []).map((row) => {
                        const delta = Number(row.delta || 0);
                        return (
                          <tr key={row.category}>
                            <td>{row.category}</td>
                            <td className="muted">{fmt(row.current)}</td>
                            <td className="muted">{fmt(row.previous)}</td>
                            <td className={`amt ${delta > 0 ? "over" : "gold"}`}>
                              {delta >= 0 ? "+" : "−"}
                              {fmt(Math.abs(delta))}
                              {row.pct_change !== null && row.pct_change !== undefined
                                ? ` (${row.pct_change}%)`
                                : ""}
                            </td>
                          </tr>
                        );
                      })}
                    </tbody>
                  </table>
                )}
              </div>

              <div className="card">
                <div className="stat-label" style={{ marginBottom: 10 }}>
                  Top Variable Spends
                </div>
                {topSpends.length === 0 ? (
                  <div style={{ fontSize: 12, color: "var(--muted)" }}>No top spend entries yet.</div>
                ) : (
                  <table>
                    <tbody>
                      {topSpends.slice(0, 8).map((p, idx) => (
                        <tr key={`${p.description}-${idx}`}>
                          <td>
                            {p.description} <span className="cat">({p.category})</span>
                          </td>
                          <td className="amt">
                            {fmt(p.amount)} <span className="muted">· {p.cum_pct}%</span>
                          </td>
                        </tr>
                      ))}
                    </tbody>
                  </table>
                )}
              </div>

              {(analyticsData.anomalies || []).length > 0 && (
                <div className="card">
                  <div className="stat-label" style={{ marginBottom: 10 }}>
                    Spike Anomalies (≥2× Category Median)
                  </div>
                  <table>
                    <tbody>
                      {(analyticsData.anomalies || []).map((a) => (
                        <tr key={a.id || `${a.date}-${a.description}`}>
                          <td className="muted">{a.date}</td>
                          <td>
                            {a.description} <span className="cat">({a.category})</span>
                          </td>
                          <td className="amt over">
                            {fmt(a.amount)}{" "}
                            <span className="muted">
                              · med {fmt(a.category_median ?? a.median)}
                            </span>
                          </td>
                        </tr>
                      ))}
                    </tbody>
                  </table>
                </div>
              )}
            </div>
          )}
        </section>
      )}

      {page === "entries" && (
        <>
          <div className="log-wrap">
            <form className="inline-log" onSubmit={submitExpense}>
              <input
                type="text"
                inputMode="decimal"
                className="field"
                placeholder="₹ Amount"
                value={form.amount}
                onChange={(e) => setForm((p) => ({ ...p, amount: cleanAmount(e.target.value) }))}
                required
              />

              <div className="picker" ref={catRef}>
                <button
                  type="button"
                  className={`date-btn ${catOpen ? "open" : ""}`}
                  style={{ display: "flex", justifyContent: "space-between", alignItems: "center" }}
                  onClick={() => setCatOpen((v) => !v)}
                >
                  <span>{form.category}</span>
                  <span style={{ color: "var(--muted)", fontSize: 11 }}>▾</span>
                </button>
                {catOpen && (
                  <div className="popover left">
                    <div className="cat-list">
                      {CATEGORIES.map((c) => (
                        <button
                          type="button"
                          key={c}
                          className={`cat-item ${form.category === c ? "active" : ""}`}
                          onClick={() => {
                            setForm((p) => ({ ...p, category: c }));
                            setCatOpen(false);
                          }}
                        >
                          <span>{c}</span>
                          <span
                            className="cat-type"
                            style={isGoldCategory(c) ? { color: "var(--gold)" } : undefined}
                          >
                            {isGoldCategory(c) ? "gold" : "var"}
                          </span>
                        </button>
                      ))}
                    </div>
                  </div>
                )}
              </div>

              <input
                className="field"
                placeholder="Note"
                value={form.description}
                onChange={(e) => setForm((p) => ({ ...p, description: e.target.value }))}
              />

              <div className="picker" ref={calRef}>
                <button
                  type="button"
                  className={`date-btn ${calOpen ? "open" : ""}`}
                  onClick={() => {
                    setCalMonth(monthNum);
                    setCalOpen((v) => !v);
                  }}
                >
                  {formatShortDate(form.date)}
                </button>
                {calOpen && (
                  <div className="popover">
                    <div className="pop-head">
                      {scope === "year" ? (
                        <button
                          type="button"
                          className="btn"
                          onClick={() => setCalMonth((m) => (m === 1 ? 12 : m - 1))}
                        >
                          ‹
                        </button>
                      ) : (
                        <span />
                      )}
                      <span>
                        {MONTHS[(scope === "month" ? monthNum : calMonth) - 1]} {yearNum}
                      </span>
                      {scope === "year" ? (
                        <button
                          type="button"
                          className="btn"
                          onClick={() => setCalMonth((m) => (m === 12 ? 1 : m + 1))}
                        >
                          ›
                        </button>
                      ) : (
                        <span />
                      )}
                    </div>
                    <div className="cal-grid">
                      {DOW.map((d) => (
                        <div key={d} className="cal-dow">
                          {d}
                        </div>
                      ))}
                      {calCells.map((cell, i) =>
                        cell ? (
                          <button
                            type="button"
                            key={cell.iso}
                            className={`cal-cell ${cell.iso === form.date ? "active" : ""}`}
                            onClick={() => {
                              setForm((p) => ({ ...p, date: cell.iso }));
                              setCalOpen(false);
                            }}
                          >
                            {cell.day}
                          </button>
                        ) : (
                          <span key={`e-${i}`} />
                        )
                      )}
                    </div>
                  </div>
                )}
              </div>

              <button type="submit" className="btn gold">
                Log
              </button>
            </form>

            <div className="last-note">
              {lastLogged ? (
                <>
                  Last logged: <strong>{fmt(lastLogged.amount)}</strong> · {lastLogged.description} ·{" "}
                  <span>{lastLogged.date}</span>
                </>
              ) : (
                `Ready to log in ${scope === "year" ? yearNum : `${MONTHS[monthNum - 1]} ${yearNum}`}.`
              )}
            </div>
          </div>

          <section className="section" style={{ borderBottom: "none" }}>
            <div className="section-top">
              <h2>Entries ({mergedTxs.length})</h2>
              <div style={{ display: "flex", gap: 6 }}>
                <button
                  type="button"
                  className={`btn ${listMode === "ledger" ? "active" : ""}`}
                  onClick={() => setListMode("ledger")}
                >
                  List
                </button>
                <button
                  type="button"
                  className={`btn ${listMode === "review" ? "active" : ""}`}
                  onClick={() => setListMode("review")}
                >
                  Review
                </button>
              </div>
            </div>
            <table>
              <tbody>
                {mergedTxs.map((t) => {
                  const gold = isGoldCategory(t.category);
                  return (
                    <tr key={t.id}>
                      <td className="muted">{t.date}</td>
                      <td>{t.description}</td>
                      <td className="cat" style={gold ? { color: "var(--gold)" } : undefined}>
                        {t.category}
                      </td>
                      <td className={`amt ${gold ? "gold" : ""}`}>{fmt(t.amount)}</td>
                      <td style={{ width: 92, textAlign: "right", whiteSpace: "nowrap" }}>
                        <button
                          type="button"
                          className="mini-action"
                          onClick={() => setEditing({ ...t, amount: String(t.amount) })}
                        >
                          Edit
                        </button>
                        <button
                          type="button"
                          className="mini-action danger"
                          onClick={() => deleteExpense(t)}
                        >
                          Delete
                        </button>
                      </td>
                    </tr>
                  );
                })}
              </tbody>
            </table>
          </section>
        </>
      )}

      {page === "budget" && (
        <section className="section" style={{ borderBottom: "none" }}>
          <div className="section-top" style={{ marginBottom: 12 }}>
            <h2>
              Budget · {MONTHS[monthNum - 1]} {yearNum}
            </h2>
            <div style={{ display: "flex", alignItems: "center", gap: 10 }}>
              <span style={{ fontSize: 12, color: "var(--muted)" }}>
                {lastBudgetSyncAt ? `Last synced ${lastBudgetSyncAt}` : "Not synced yet"}
              </span>
              <button
                type="button"
                className="btn"
                disabled={budgetSyncing}
                onClick={() => syncBudget(month, { silent: false, forceDraft: true })}
              >
                {budgetSyncing ? "Syncing…" : "Sync now"}
              </button>
            </div>
          </div>

          {budgetSyncError && (
            <div className="card" style={{ borderColor: "rgba(244, 63, 94, 0.45)", marginBottom: 12 }}>
              <div style={{ fontSize: 12, color: "var(--danger, #f43f5e)" }}>{budgetSyncError}</div>
            </div>
          )}

          <div className="card">
            <div className="stat-label">
              Salary · {MONTHS[monthNum - 1]} {yearNum}
            </div>
            <form onSubmit={saveIncome} style={{ display: "flex", gap: 10, marginTop: 12 }}>
              <input
                type="text"
                inputMode="decimal"
                className="field"
                style={{ maxWidth: 260 }}
                placeholder="₹ Salary"
                value={incomeDraft}
                onChange={(e) => {
                  incomeDraftDirtyRef.current = true;
                  setIncomeDraft(cleanAmount(e.target.value));
                }}
              />
              <button type="submit" className="btn gold">
                Save
              </button>
            </form>
          </div>

          <div className="card" style={{ marginTop: 14 }}>
            <div className="stat-label">Additional Inflows (Refunds, Interest, Cashback)</div>
            <form className="extra-grid-v2" onSubmit={addExtraInflow}>
              <select
                className="field"
                value={extraForm.type}
                onChange={(e) => setExtraForm((p) => ({ ...p, type: e.target.value }))}
              >
                {EXTRA_TYPES.map((t) => (
                  <option key={t}>{t}</option>
                ))}
              </select>
              <input
                type="text"
                inputMode="decimal"
                className="field"
                placeholder="₹ Amount"
                value={extraForm.amount}
                onChange={(e) =>
                  setExtraForm((p) => ({ ...p, amount: cleanAmount(e.target.value) }))
                }
                required
              />
              <input
                className="field"
                placeholder="Note"
                value={extraForm.note}
                onChange={(e) => setExtraForm((p) => ({ ...p, note: e.target.value }))}
              />
              <div className="picker" ref={extraCalRef}>
                <button
                  type="button"
                  className={`date-btn ${extraCalOpen ? "open" : ""}`}
                  onClick={() => {
                    setExtraForm((p) => ({
                      ...p,
                      originDate: clampDateToScope(p.originDate, yearNum, monthNum, "month"),
                    }));
                    setExtraCalOpen((v) => !v);
                  }}
                >
                  {formatShortDate(extraForm.originDate)}
                </button>
                {extraCalOpen && (
                  <div className="popover">
                    <div className="pop-head">
                      <span />
                      <span>
                        {MONTHS[monthNum - 1]} {yearNum}
                      </span>
                      <span />
                    </div>
                    <div className="cal-grid">
                      {DOW.map((d) => (
                        <div key={d} className="cal-dow">
                          {d}
                        </div>
                      ))}
                      {extraCalCells.map((cell, i) =>
                        cell ? (
                          <button
                            type="button"
                            key={cell.iso}
                            className={`cal-cell ${cell.iso === extraForm.originDate ? "active" : ""}`}
                            onClick={() => {
                              setExtraForm((p) => ({ ...p, originDate: cell.iso }));
                              setExtraCalOpen(false);
                            }}
                          >
                            {cell.day}
                          </button>
                        ) : (
                          <span key={`ec-${i}`} />
                        )
                      )}
                    </div>
                  </div>
                )}
              </div>
              <button type="submit" className="btn gold">
                + Add
              </button>
            </form>
            <div className="origin-note">
              {monthExtras[0] ? (
                <>
                  Last inflow: <strong>{fmt(monthExtras[0].amount)}</strong> · {monthExtras[0].note} ·{" "}
                  {monthExtras[0].originDate}
                </>
              ) : (
                "Pick source date for refunds or interest."
              )}
            </div>
            {monthExtras.length > 0 && (
              <table style={{ marginTop: 14 }}>
                <tbody>
                  {monthExtras.map((x) => (
                    <tr key={x.id}>
                      <td className="muted">{x.originDate || "—"}</td>
                      <td>{x.note}</td>
                      <td className="cat">{x.type}</td>
                      <td className="amt gold">+{fmt(x.amount)}</td>
                      <td style={{ width: 38, textAlign: "right" }}>
                        <button
                          type="button"
                          className="mini-action"
                          onClick={() => removeExtraInflow(x.id)}
                        >
                          ×
                        </button>
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            )}
          </div>

          <div className="stat-grid">
            <div className="card">
              <div className="stat-label">Available</div>
              <div className="stat-val">{fmt(availableBudget)}</div>
            </div>
            <div className="card">
              <div className="stat-label">Total Out</div>
              <div className="stat-val">{fmt(totalOut)}</div>
            </div>
            <div className="card">
              <div className="stat-label">Left</div>
              <div className={`stat-val ${leftToSpend < 0 ? "over" : "gold"}`}>
                {fmt(leftToSpend)}
              </div>
            </div>
            <div className="card">
              <div className="stat-label">Projected Balance (Left + Savings)</div>
              <div className={`stat-val ${projectedBalance < 0 ? "over" : "gold"}`}>
                {fmt(projectedBalance)}
              </div>
            </div>
          </div>
        </section>
      )}

      {page === "savings" && (
        <section className="section" style={{ borderBottom: "none" }}>
          <div className="section-top" style={{ marginBottom: 12 }}>
            <h2>Savings · Cross-device sync</h2>
            <div style={{ display: "flex", alignItems: "center", gap: 10 }}>
              <span style={{ fontSize: 12, color: "var(--muted)" }}>
                {lastSavingsSyncAt ? `Last synced ${lastSavingsSyncAt}` : "Not synced yet"}
              </span>
              <button
                type="button"
                className="btn"
                disabled={savingsSyncing}
                onClick={() => syncSavings({ silent: false, sourceLabel: "manual" })}
              >
                {savingsSyncing ? "Syncing…" : "Sync now"}
              </button>
            </div>
          </div>

          {savingsSyncError && (
            <div className="card" style={{ borderColor: "rgba(244, 63, 94, 0.45)", marginBottom: 12 }}>
              <div style={{ fontSize: 12, color: "var(--danger, #f43f5e)" }}>{savingsSyncError}</div>
            </div>
          )}

          <div className="stat-grid" style={{ marginTop: 0 }}>
            <div className="card">
              <div className="stat-label">Savings Balance</div>
              <div className="stat-val gold">{fmt(savingsBalance)}</div>
            </div>
            <div className="card">
              <div className="stat-label">Deposited</div>
              <div className="stat-val">
                {fmt(savings.filter((s) => s.type === "in").reduce((a, b) => a + b.amount, 0))}
              </div>
            </div>
            <div className="card">
              <div className="stat-label">Spent from Savings</div>
              <div className="stat-val">
                {fmt(savings.filter((s) => s.type === "out").reduce((a, b) => a + b.amount, 0))}
              </div>
            </div>
          </div>

          <form className="card savings-form" onSubmit={addSavingsEntry}>
            <div style={{ display: "flex", gap: 4 }}>
              <button
                type="button"
                className={`btn ${savForm.type === "in" ? "active" : ""}`}
                style={{ flex: 1 }}
                onClick={() => setSavForm((p) => ({ ...p, type: "in" }))}
              >
                + In
              </button>
              <button
                type="button"
                className={`btn ${savForm.type === "out" ? "active" : ""}`}
                style={{ flex: 1 }}
                onClick={() => setSavForm((p) => ({ ...p, type: "out" }))}
              >
                − Out
              </button>
            </div>
            <input
              type="text"
              inputMode="decimal"
              className="field"
              placeholder="₹ Amount"
              value={savForm.amount}
              onChange={(e) => setSavForm((p) => ({ ...p, amount: cleanAmount(e.target.value) }))}
              required
            />
            <input
              className="field"
              placeholder="Note"
              value={savForm.note}
              onChange={(e) => setSavForm((p) => ({ ...p, note: e.target.value }))}
            />
            <div className="picker" ref={savCalRef}>
              <button
                type="button"
                className={`date-btn ${savCalOpen ? "open" : ""}`}
                onClick={() => setSavCalOpen((v) => !v)}
              >
                {formatShortDate(savForm.date)}
              </button>
              {savCalOpen && (
                <div className="popover">
                  <div className="pop-head">
                    <button
                      type="button"
                      className="btn"
                      onClick={() => {
                        const d = new Date(`${savForm.date}T00:00:00`);
                        d.setMonth(d.getMonth() - 1);
                        setSavForm((p) => ({ ...p, date: toISO(d) }));
                      }}
                    >
                      ‹
                    </button>
                    <span>
                      {MONTHS[savCal.m - 1]} {savCal.y}
                    </span>
                    <button
                      type="button"
                      className="btn"
                      onClick={() => {
                        const d = new Date(`${savForm.date}T00:00:00`);
                        d.setMonth(d.getMonth() + 1);
                        setSavForm((p) => ({ ...p, date: toISO(d) }));
                      }}
                    >
                      ›
                    </button>
                  </div>
                  <div className="cal-grid">
                    {DOW.map((d) => (
                      <div key={d} className="cal-dow">
                        {d}
                      </div>
                    ))}
                    {savCal.cells.map((cell, i) =>
                      cell ? (
                        <button
                          type="button"
                          key={cell.iso}
                          className={`cal-cell ${cell.iso === savForm.date ? "active" : ""}`}
                          onClick={() => {
                            setSavForm((p) => ({ ...p, date: cell.iso }));
                            setSavCalOpen(false);
                          }}
                        >
                          {cell.day}
                        </button>
                      ) : (
                        <span key={`sc-${i}`} />
                      )
                    )}
                  </div>
                </div>
              )}
            </div>
            <button type="submit" className="btn gold">
              Record
            </button>
          </form>

          <table style={{ marginTop: 18 }}>
            <tbody>
              {savings.map((s) => (
                <tr key={s.id}>
                  <td className="muted">{s.date}</td>
                  <td>{s.note}</td>
                  <td className={`amt ${s.type === "in" ? "gold" : "over"}`}>
                    {s.type === "in" ? "+" : "−"}
                    {fmt(s.amount)}
                  </td>
                  <td style={{ width: 40, textAlign: "right" }}>
                    <button
                      type="button"
                      className="mini-action"
                      onClick={() => removeSavingsEntry(s.id)}
                    >
                      ×
                    </button>
                  </td>
                </tr>
              ))}
            </tbody>
          </table>

          <div className="card" style={{ marginTop: 18 }}>
            <div className="section-top" style={{ marginBottom: 8 }}>
              <span className="stat-label">
                Cross-Device Savings Activity (Additions &amp; Deletions)
              </span>
              {savingsActivity.length > 0 && (
                <button
                  type="button"
                  className="mini-action"
                  onClick={() => setSavingsActivity([])}
                >
                  Clear
                </button>
              )}
            </div>
            {savingsActivity.length === 0 ? (
              <div style={{ fontSize: 12, color: "var(--muted)" }}>
                Additions and deletions detected across devices will appear here.
              </div>
            ) : (
              <table>
                <tbody>
                  {savingsActivity.slice(0, 12).map((ev) => (
                    <tr key={ev.id}>
                      <td className="muted">{ev.time}</td>
                      <td>
                        <strong
                          style={{
                            color: ev.action === "deleted" ? "var(--danger, #f43f5e)" : "var(--gold)",
                          }}
                        >
                          {ev.action === "deleted" ? "Deleted" : "Added"}
                        </strong>{" "}
                        · {ev.note} <span className="muted">({ev.date})</span>
                      </td>
                      <td className={`amt ${ev.type === "in" ? "gold" : "over"}`}>
                        {ev.type === "in" ? "+" : "−"}
                        {fmt(ev.amount)}
                      </td>
                      <td className="muted" style={{ textAlign: "right", fontSize: 11 }}>
                        {ev.source}
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            )}
          </div>
        </section>
      )}

      {editing && (
        <div className="backdrop" onClick={() => setEditing(null)}>
          <form className="sheet" onClick={(e) => e.stopPropagation()} onSubmit={saveEdit}>
            <div className="section-top">
              <span className="stat-label">Edit Expense</span>
              <button type="button" className="btn" onClick={() => setEditing(null)}>
                Close
              </button>
            </div>
            <div style={{ display: "grid", gap: 10 }}>
              <input
                type="text"
                inputMode="decimal"
                className="field"
                value={editing.amount}
                onChange={(e) => setEditing((p) => ({ ...p, amount: cleanAmount(e.target.value) }))}
                required
              />
              <select
                className="field"
                value={editing.category}
                onChange={(e) => setEditing((p) => ({ ...p, category: e.target.value }))}
              >
                {CATEGORIES.map((c) => (
                  <option key={c}>{c}</option>
                ))}
              </select>
              <input
                className="field"
                value={editing.description}
                onChange={(e) => setEditing((p) => ({ ...p, description: e.target.value }))}
                required
              />
              <input
                type="date"
                className="field"
                value={editing.date}
                onChange={(e) => setEditing((p) => ({ ...p, date: e.target.value }))}
                required
              />
            </div>
            <div style={{ display: "flex", gap: 8, marginTop: 14 }}>
              <button
                type="button"
                className="btn"
                style={{ color: "var(--danger)", borderColor: "rgba(244, 63, 94, 0.45)" }}
                onClick={() => deleteExpense(editing)}
              >
                Delete
              </button>
              <button type="submit" className="btn gold" style={{ flex: 1, padding: 11 }}>
                Save
              </button>
            </div>
          </form>
        </div>
      )}
    </main>
  );
}